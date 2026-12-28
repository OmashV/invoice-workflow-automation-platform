from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum
from uuid import UUID

from app.config import Settings
from app.invoice_normalization import normalize_name
from app.models import ExtractionAttempt, Invoice, InvoiceLineItem, Vendor


class Severity(StrEnum):
    ERROR = "ERROR"
    WARNING = "WARNING"


REVIEW_SEVERITIES = frozenset(Severity)
HEADER_REQUIRED = (
    ("invoice_number", "MISSING_INVOICE_NUMBER", "Invoice number"),
    ("extracted_vendor_name", "MISSING_VENDOR", "Vendor name"),
    ("invoice_date", "MISSING_INVOICE_DATE", "Invoice date"),
    ("due_date", "MISSING_DUE_DATE", "Due date"),
    ("currency", "MISSING_CURRENCY", "Currency"),
    ("subtotal", "MISSING_SUBTOTAL", "Subtotal"),
    ("tax_amount", "MISSING_TAX_AMOUNT", "Tax amount"),
    ("total_amount", "MISSING_TOTAL", "Total amount"),
)
LINE_REQUIRED = ("description", "quantity", "unit_price", "net_line_amount")


@dataclass(frozen=True)
class Finding:
    code: str
    field: str | None
    message: str
    severity: Severity = Severity.ERROR
    related_document_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class VendorMatch:
    vendor: Vendor | None = None
    finding: Finding | None = None


def missing(value: object) -> bool:
    return value is None or isinstance(value, str) and not value.strip()


def match_vendor(name: str | None, catalog: dict[str, list[Vendor]]) -> VendorMatch:
    if name is None or not (key := normalize_name(name)):
        return VendorMatch()  # The required-field rule reports this case.
    matches = catalog.get(key, [])
    active = [vendor for vendor in matches if vendor.active]
    field = "extracted_vendor_name"
    if len(active) == 1:
        return VendorMatch(vendor=active[0])
    if active:
        return VendorMatch(finding=Finding("AMBIGUOUS_VENDOR", field, "Multiple active vendors match the extracted name."))
    if matches:
        return VendorMatch(finding=Finding("INACTIVE_VENDOR", field, "Only inactive vendors match the extracted name."))
    return VendorMatch(finding=Finding("VENDOR_NOT_FOUND", field, "No vendor in the master matches the extracted name."))


def calendar_and_currency(invoice: Invoice, settings: Settings) -> list[Finding]:
    findings = []
    if invoice.due_date and invoice.invoice_date and invoice.due_date < invoice.invoice_date:
        findings.append(Finding("INVALID_DUE_DATE", "due_date", "The due date precedes the invoice date."))
    if not missing(invoice.currency) and invoice.currency.upper() != settings.validation_currency:
        findings.append(Finding(
            "UNSUPPORTED_CURRENCY", "currency", f"Only {settings.validation_currency} invoices are supported.",
        ))
    return findings


def check_amount(findings: list[Finding], code: str, field: str, actual: Decimal | None,
                 expected: Decimal | None, source: str, tolerance: Decimal) -> None:
    if actual is not None and expected is not None and abs(actual - expected) > tolerance:
        findings.append(Finding(code, field, f"Extracted amount {actual} differs from {source} ({expected})."))


def check_nonnegative(findings: list[Finding], field: str, amount: Decimal | None) -> None:
    if amount is not None and amount < 0:
        findings.append(Finding("NEGATIVE_AMOUNT", field, "The extracted amount is negative."))


def line_findings(item: InvoiceLineItem, tolerance: Decimal) -> list[Finding]:
    prefix = f"line_items.{item.line_number}."
    findings = [
        Finding("MISSING_LINE_ITEM_FIELD", prefix + field, f"Line {item.line_number} is missing {field.replace('_', ' ')}.")
        for field in LINE_REQUIRED if missing(getattr(item, field))
    ]
    for field in ("unit_price", "net_line_amount", "line_tax_amount"):
        check_nonnegative(findings, prefix + field, getattr(item, field))
    quantity = item.quantity
    if quantity is not None and quantity <= 0:
        findings.append(Finding("INVALID_QUANTITY", prefix + "quantity", "Line quantity must be greater than zero."))
    if quantity is not None and item.unit_price is not None:
        # The product of two NUMERIC(18, ...) values can need up to 36 significant digits.
        with localcontext() as context:
            context.prec = 40
            expected = (quantity * item.unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            check_amount(findings, "LINE_AMOUNT_MISMATCH", prefix + "net_line_amount", item.net_line_amount,
                         expected, "rounded quantity × unit price", tolerance)
    return findings


def complete_sum(amounts: list[Decimal | None]) -> Decimal | None:
    if not amounts or any(amount is None for amount in amounts):
        return None
    return sum((amount for amount in amounts if amount is not None), Decimal(0))


def monetary_findings(invoice: Invoice, items: list[InvoiceLineItem], tolerance: Decimal) -> list[Finding]:
    findings = []
    for field in ("subtotal", "tax_amount", "total_amount"):
        check_nonnegative(findings, field, getattr(invoice, field))
    for item in items:
        findings.extend(line_findings(item, tolerance))
    check_amount(findings, "SUBTOTAL_MISMATCH", "subtotal", invoice.subtotal,
                 complete_sum([item.net_line_amount for item in items]), "the sum of line amounts", tolerance)
    check_amount(findings, "TAX_MISMATCH", "tax_amount", invoice.tax_amount,
                 complete_sum([item.line_tax_amount for item in items]), "the sum of line tax amounts", tolerance)
    if invoice.subtotal is not None and invoice.tax_amount is not None:
        check_amount(findings, "TOTAL_MISMATCH", "total_amount", invoice.total_amount,
                     invoice.subtotal + invoice.tax_amount, "subtotal plus tax", tolerance)
    return findings


def extraction_quality(attempt: ExtractionAttempt | None, threshold: Decimal) -> list[Finding]:
    if attempt is None:
        return []
    findings = []
    if attempt.confidence is not None and attempt.confidence < threshold:
        findings.append(Finding(
            "LOW_OCR_CONFIDENCE", "ocr_confidence",
            f"Mean OCR confidence {attempt.confidence:.2%} is below the review threshold of {threshold:.2%}.",
            Severity.WARNING,
        ))
    payload = attempt.structured_output or {}
    conflicts = sorted({warning.split(":", 1)[1] for warning in payload.get("warnings", [])
                        if warning.startswith("AMBIGUOUS_FIELD:")})
    for field in conflicts:
        findings.append(Finding("AMBIGUOUS_EXTRACTION", field, "Extraction found conflicting values for this field.",
                                Severity.WARNING))
    for page in payload.get("pages", []):
        if page.get("usable") is False:
            number = page["page_number"]
            findings.append(Finding("AMBIGUOUS_EXTRACTION", f"pages.{number}",
                                    f"Page {number} produced no usable text. Check this page for missing data.",
                                    Severity.WARNING))
    return findings


def evaluate(invoice: Invoice, items: list[InvoiceLineItem], vendor: VendorMatch,
             attempt: ExtractionAttempt | None, settings: Settings) -> list[Finding]:
    findings = [Finding(code, field, f"{label} is missing.")
                for field, code, label in HEADER_REQUIRED if missing(getattr(invoice, field))]
    if not items:
        findings.append(Finding("MISSING_LINE_ITEMS", "line_items", "No invoice line items were extracted."))
    if vendor.finding:
        findings.append(vendor.finding)
    findings.extend(calendar_and_currency(invoice, settings))
    findings.extend(monetary_findings(invoice, items, settings.validation_monetary_tolerance))
    findings.extend(extraction_quality(attempt, settings.validation_ocr_confidence_threshold))
    return findings
