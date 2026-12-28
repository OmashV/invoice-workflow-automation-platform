from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.config import Settings
from app.invoice_normalization import normalize_invoice_number, normalize_name
from app.models import ExtractionAttempt, Invoice, InvoiceLineItem, Vendor
from app.validation_rules import Severity, evaluate, match_vendor


@pytest.fixture
def policy():
    return Settings(postgres_db="unused", postgres_user="unused", postgres_password="unused",
                    validation_monetary_tolerance=Decimal("0.01"), validation_ocr_confidence_threshold=Decimal("0.85"))


@pytest.fixture
def candidate():
    return Invoice(invoice_number="INV-25/01", extracted_vendor_name="Cedar Lantern Supplies",
                   invoice_date=date(2025, 1, 2), due_date=date(2025, 1, 2), currency="LKR",
                   subtotal=Decimal("0.02"), tax_amount=Decimal("0.07"), total_amount=Decimal("0.09"))


@pytest.fixture
def line():
    return InvoiceLineItem(line_number=1, description="Paper", quantity=Decimal("0.5"), unit_price=Decimal("0.03"),
                           net_line_amount=Decimal("0.02"), line_tax_amount=Decimal("0.07"))


@pytest.fixture
def catalog():
    key = normalize_name("Cedar Lantern Supplies")
    return {key: [Vendor(id=uuid4(), active=True, normalized_name=key)]}


def findings(invoice, items, catalog, policy, attempt=None):
    return {(issue.code, issue.field): issue for issue in
            evaluate(invoice, items, match_vendor(invoice.extracted_vendor_name, catalog), attempt, policy)}


def test_blank_headers_and_missing_lines(policy):
    invoice = Invoice(invoice_number=" ", extracted_vendor_name="\u00a0", currency=" ")
    assert {code for code, _ in findings(invoice, [], {}, policy)} == {
        "MISSING_INVOICE_NUMBER", "MISSING_VENDOR", "MISSING_INVOICE_DATE", "MISSING_DUE_DATE", "MISSING_CURRENCY",
        "MISSING_SUBTOTAL", "MISSING_TAX_AMOUNT", "MISSING_TOTAL", "MISSING_LINE_ITEMS",
    }


def test_complete_and_incomplete_lines(candidate, line, catalog, policy):
    assert not findings(candidate, [line], catalog, policy)
    line.description, line.quantity, line.unit_price, line.net_line_amount = " ", None, None, None
    line.line_tax_amount = None
    assert findings(candidate, [line], catalog, policy).keys() == {
        ("MISSING_LINE_ITEM_FIELD", f"line_items.1.{field}")
        for field in ("description", "quantity", "unit_price", "net_line_amount")
    }


def test_vendor_matching_uses_exact_normalized_active_name(catalog):
    key, = catalog
    active, = catalog[key]
    inactive = Vendor(id=uuid4(), active=False)
    catalog[key].append(inactive)
    assert match_vendor("  Ｃedar\tLANTERN supplies ", catalog).vendor is active
    assert match_vendor("Cedar Lantern Supply", catalog).finding.code == "VENDOR_NOT_FOUND"
    inactive.active = True
    assert match_vendor(key, catalog).finding.code == "AMBIGUOUS_VENDOR"
    active.active = inactive.active = False
    assert match_vendor(key, catalog).finding.code == "INACTIVE_VENDOR"
    assert normalize_invoice_number("InV-25/01.2") == "inv-25/01.2"
    assert normalize_invoice_number("INV2501.2") != normalize_invoice_number("INV-25/01.2")


@pytest.mark.parametrize(("net", "tolerance", "mismatch"), [
    ("0.02", "0.00", False), ("0.01", "0.00", True), ("0.01", "0.01", False), ("0.04", "0.01", True),
])
def test_round_half_up_then_apply_inclusive_tolerance(candidate, line, catalog, policy, net, tolerance, mismatch):
    line.net_line_amount = Decimal(net)
    policy.validation_monetary_tolerance = Decimal(tolerance)
    issues = findings(candidate, [line], catalog, policy)
    assert (("LINE_AMOUNT_MISMATCH", "line_items.1.net_line_amount") in issues) == mismatch
    assert (("SUBTOTAL_MISMATCH", "subtotal") in issues) == mismatch


def test_large_line_product_and_negative_values(candidate, line, catalog, policy):
    line.quantity = Decimal("99999999999999.9999")
    line.unit_price = Decimal("9999999999999999.99")
    assert ("LINE_AMOUNT_MISMATCH", "line_items.1.net_line_amount") in findings(candidate, [line], catalog, policy)
    candidate.subtotal = candidate.tax_amount = candidate.total_amount = Decimal("-1.00")
    line.quantity = Decimal("0")
    line.unit_price = line.net_line_amount = line.line_tax_amount = Decimal("-1.00")
    issues = findings(candidate, [line], catalog, policy)
    assert ("INVALID_QUANTITY", "line_items.1.quantity") in issues
    assert {field for code, field in issues if code == "NEGATIVE_AMOUNT"} == {
        "subtotal", "tax_amount", "total_amount", "line_items.1.unit_price", "line_items.1.net_line_amount",
        "line_items.1.line_tax_amount",
    }


def test_totals_use_only_complete_data_and_allow_zero_tax(candidate, line, catalog, policy):
    candidate.tax_amount = Decimal("0")
    assert ("TAX_MISMATCH", "tax_amount") in findings(candidate, [line], catalog, policy)
    missing_tax = InvoiceLineItem(line_number=2, description="More paper", quantity=Decimal(2),
                                  unit_price=Decimal("0.01"), net_line_amount=Decimal("0.02"))
    issues = findings(candidate, [line, missing_tax], catalog, policy)
    assert ("TAX_MISMATCH", "tax_amount") not in issues
    assert ("SUBTOTAL_MISMATCH", "subtotal") in issues
    assert ("TOTAL_MISMATCH", "total_amount") in issues
    candidate.tax_amount = None
    assert ("TOTAL_MISMATCH", "total_amount") not in findings(candidate, [line], catalog, policy)


def test_currency_dates_and_extraction_signals(candidate, line, catalog, policy):
    candidate.due_date = date(2025, 1, 1)
    candidate.currency = "USD"
    attempt = ExtractionAttempt(confidence=Decimal("0.84"), structured_output={
        "warnings": ["AMBIGUOUS_FIELD:invoice_number", "AMBIGUOUS_FIELD:invoice_number", "MISSING_FIELD:currency"],
        "pages": [{"page_number": 2, "usable": False}],
    })
    issues = findings(candidate, [line], catalog, policy, attempt)
    assert {key for key, issue in issues.items() if issue.severity == Severity.WARNING} == {
        ("LOW_OCR_CONFIDENCE", "ocr_confidence"), ("AMBIGUOUS_EXTRACTION", "invoice_number"),
        ("AMBIGUOUS_EXTRACTION", "pages.2"),
    }
    assert {issue.code for issue in issues.values() if issue.severity == Severity.ERROR} == {
        "INVALID_DUE_DATE", "UNSUPPORTED_CURRENCY",
    }
    attempt.confidence = Decimal("0.85")
    assert ("LOW_OCR_CONFIDENCE", "ocr_confidence") not in findings(candidate, [line], catalog, policy, attempt)
