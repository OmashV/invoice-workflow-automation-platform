import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from unicodedata import normalize

from app.extraction_schemas import ExtractionPayload, InvoiceHeader, LineItem, Provenance
from app.ocr import confidence_summary
from app.text_extraction import ExtractedPage, extraction_method

ALIASES = {
    "invoice_number": r"invoice\s*(?:number|no\.?|#|id)|inv\.?\s*(?:number|no\.?|#)|invoice(?=\s*#)",
    "extracted_vendor_name": r"(?:vendor|supplier|seller)(?:\s+name)?|issued\s+by|from",
    "invoice_date": r"invoice\s+date|date\s+of\s+issue|issue\s+date|issued\s+on|date",
    "due_date": r"(?:payment\s+)?due\s+date|pay(?:ment)?\s+by|due\s+on",
    "currency": r"(?:invoice\s+)?currency(?:\s+code)?",
    "subtotal": r"sub[ -]?total|net\s+total|total\s+(?:before|excl\.?)(?:\s+tax)?",
    "tax_amount": r"(?:tax|vat|gst)(?:\s+(?:amount|total))?(?:\s*\([^)]{0,60}\))?|total\s+tax",
    "total_amount": r"grand\s+total|invoice\s+total|(?:total\s+)?amount\s+due|balance\s+due|total",
}
LABEL_PATTERN = re.compile(
    r"(?:^|(?<=  ))(?:" + "|".join(f"(?P<{key}>{value})" for key, value in ALIASES.items())
    + r")(?=\s|:|#|$)", re.IGNORECASE,
)
DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y")
MONEY_CODES = r"LKR|USD|EUR|GBP|INR|AUD|CAD|JPY|AED|SGD|NZD|CHF|CNY|ZAR"
CURRENCY_PREFIX = re.compile(rf"^({MONEY_CODES})\s*(?=[+-]?\d)", re.IGNORECASE)
CURRENCY_SUFFIX = re.compile(rf"(?<=\d)\s*({MONEY_CODES})$", re.IGNORECASE)
DECIMAL_PATTERN = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
TABLE_DESCRIPTION = re.compile(r"\b(?:description|items?|products?|services?)\b", re.IGNORECASE)
TABLE_QUANTITY = re.compile(r"\b(?:qty\.?|quantity)\b", re.IGNORECASE)
TABLE_PRICE = re.compile(r"\b(?:unit(?:\s+price)?|price|rate)\b", re.IGNORECASE)
TABLE_NET = re.compile(r"\b(?:net|amount|total|extension)\b", re.IGNORECASE)
TABLE_TAX = re.compile(r"\b(?:tax|vat|gst)\b", re.IGNORECASE)
TABLE_END = re.compile(r"^(?:page\s+\d|all supplier and transaction details\b|thank you\b|continued\b)", re.IGNORECASE)
TITLE = re.compile(r"^(?:(?:tax|commercial|synthetic demonstration)\s+)?invoice$", re.IGNORECASE)


def normalize_space(value: str) -> str:
    return " ".join(normalize("NFKC", value).split())


def parse_date(value: str) -> date | None:
    clean = re.sub(r"\s*([./-])\s*", r"\1", normalize_space(value))
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(clean, date_format).date()
        except ValueError:
            continue
    return None


def read_amount(value: str) -> tuple[Decimal | None, str | None]:
    clean = normalize_space(value)
    prefix = CURRENCY_PREFIX.search(clean)
    suffix = CURRENCY_SUFFIX.search(clean)
    if prefix and suffix and prefix[1].upper() != suffix[1].upper():
        return None, None
    code = (prefix or suffix)[1].upper() if prefix or suffix else None
    clean = CURRENCY_SUFFIX.sub("", CURRENCY_PREFIX.sub("", clean)).strip()
    if len(clean) > 40 or not DECIMAL_PATTERN.fullmatch(clean):
        return None, code
    return Decimal(clean.replace(",", "")), code


def field_value(field: str, value: str):
    value = normalize_space(value)
    if not value or value.casefold() in {"n/a", "none", "unknown", "not available", "-"}:
        return None
    if field in {"invoice_date", "due_date"}:
        return parse_date(value)
    if field in {"subtotal", "tax_amount", "total_amount"}:
        return read_amount(value)[0]
    if field == "currency":
        return value.upper() if re.fullmatch(r"[a-zA-Z]{3}", value) else None
    if field == "invoice_number":
        value = re.sub(r"\s*([/-])\s*", r"\1", value)
        return value if len(value) <= 80 and re.fullmatch(r"\w[\w .\-/]*", value) else None
    return value if any(c.isalpha() for c in value) and len(value) <= 200 else None


def labeled_fields(line: str) -> list[tuple[str, str]]:
    candidates = list(LABEL_PATTERN.finditer(line))
    fields = []
    for index, label in enumerate(candidates):
        end = candidates[index + 1].start() if index + 1 < len(candidates) else len(line)
        field = label.lastgroup
        remainder = line[label.end():end]
        if field == "extracted_vendor_name" and not (
            remainder.lstrip().startswith(":") or (label.start() == 0 and remainder.startswith("  "))
        ):
            continue
        value = remainder.strip().lstrip(":#").strip()
        fields.append((field, value))
    return fields


def table_columns(line: str) -> tuple[str, ...]:
    if not all(pattern.search(line) for pattern in (TABLE_DESCRIPTION, TABLE_QUANTITY, TABLE_PRICE, TABLE_NET)):
        return ()
    columns = [
        (TABLE_QUANTITY.search(line).start(), "quantity"),
        (TABLE_PRICE.search(line).start(), "unit_price"),
        (TABLE_NET.search(line).start(), "net_line_amount"),
    ]
    tax = TABLE_TAX.search(line)
    if tax:
        field = "tax_rate" if line[tax.end():].lstrip().startswith("%") else "line_tax_amount"
        columns.append((tax.start(), field))
    return tuple(field for _, field in sorted(columns))


def parse_item(line: str, number: int, columns: tuple[str, ...]) -> tuple[LineItem | None, bool]:
    printed_number = re.match(r"^\d{1,4}[.)]?\s+(?=[A-Za-z])", line)
    if printed_number:
        line = line[printed_number.end():]
    segments = re.split(r"\s{2,}|\t+|\s*\|\s*", line)
    segments = [part.strip() for part in segments if part.strip()]
    if not segments or not any(char.isalpha() for char in segments[0]):
        return None, False
    if len(segments) <= len(columns):
        if not printed_number:
            return None, False
        return LineItem(line_number=number, description=normalize_space(segments[0])), True

    description = normalize_space(" ".join(segments[:-len(columns)]))
    amounts = dict(zip(columns, (read_amount(segment)[0] for segment in segments[-len(columns):]), strict=True))
    amounts.pop("tax_rate", None)
    if not printed_number and not any(value is not None for value in amounts.values()):
        return None, False
    return LineItem(line_number=number, description=description, **amounts), any(v is None for v in amounts.values())


def parse_invoice(pages: list[ExtractedPage]) -> ExtractionPayload:
    payload = ExtractionPayload(
        extraction_method=extraction_method(pages), pages=[page.metadata for page in pages],
        ocr_confidence=confidence_summary([score for page in pages for score in page.confidence_values]),
    )
    observed = defaultdict(list)
    unreadable = set()
    suggested_vendors = []
    printed_currencies = []
    for page in pages:
        meta = page.metadata
        if not meta.usable:
            payload.warnings.append(f"PAGE_{meta.page_number}:{meta.error_code or 'NO_USABLE_PAGE_TEXT'}")
            continue

        columns = ()
        under_title = False
        title_lines = []
        for line_number, raw_line in enumerate(page.text.splitlines(), 1):
            line = raw_line.strip()
            if not line:
                continue
            source = Provenance(page_number=meta.page_number, line_number=line_number, method=meta.method)
            heading = table_columns(line)
            if heading:
                columns, under_title = heading, False
                continue
            fields = labeled_fields(line)
            if fields:
                under_title, columns = False, ()
                for field, value in fields:
                    parsed = field_value(field, value)
                    if parsed is not None:
                        observed[field].append((parsed, source))
                    elif value:
                        unreadable.add(field)
                    if field in {"subtotal", "tax_amount", "total_amount"} and parsed is not None:
                        _, code = read_amount(value)
                        if code:
                            printed_currencies.append((code, source))
                continue
            if TABLE_END.match(line):
                columns, under_title = (), False
                continue
            if columns:
                item, partial = parse_item(line, len(payload.line_items) + 1, columns)
                if item:
                    payload.line_items.append(item)
                    payload.field_provenance[f"line_items.{item.line_number}"] = source
                    if partial:
                        payload.warnings.append(f"INCOMPLETE_LINE_ITEM:{item.line_number}")
                continue
            clean = normalize_space(line)
            if TITLE.fullmatch(clean):
                under_title = True
            elif under_title and len(clean.split()) >= 2 and all(c.isalpha() or c in " &.'-" for c in clean):
                title_lines.append((clean, source))
        suggested_vendors.extend(title_lines)

    if not observed["extracted_vendor_name"] and "extracted_vendor_name" not in unreadable:
        observed["extracted_vendor_name"] = suggested_vendors
    observed["currency"].extend(printed_currencies)
    for field in InvoiceHeader.model_fields:
        candidates = observed[field]
        unique = {value.casefold() if isinstance(value, str) else value for value, _ in candidates}
        if len(unique) == 1:
            value, source = candidates[0]
            setattr(payload.header, field, value)
            payload.field_provenance[field] = source
        elif len(unique) > 1:
            payload.warnings.append(f"AMBIGUOUS_FIELD:{field}")
        else:
            reason = "UNREADABLE_FIELD" if field in unreadable else "MISSING_FIELD"
            payload.warnings.append(f"{reason}:{field}")
    if not payload.line_items:
        payload.warnings.append("NO_LINE_ITEMS")
    return payload
