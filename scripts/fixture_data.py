from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import PurePosixPath

DIGITAL = "valid_digital_pdf"
SCANNED = "valid_scanned_pdf"
IMAGE = "valid_image"
EXACT = "exact_duplicate"
BUSINESS = "business_duplicate"
INVALID = "invalid_digital_pdf"

CATEGORY_COUNTS = {DIGITAL: 24, SCANNED: 10, IMAGE: 5, EXACT: 4, BUSINESS: 3, INVALID: 4}
EXTENSION_COUNTS = {".pdf": 45, ".png": 3, ".jpeg": 2}
INVALID_CODES = (
    "MISSING_INVOICE_NUMBER", "UNKNOWN_VENDOR", "INCORRECT_PRINTED_TOTAL", "DUE_DATE_BEFORE_INVOICE_DATE",
)
EXACT_CODE = "EXACT_FILE_DUPLICATE"
BUSINESS_CODE = "BUSINESS_DUPLICATE"


def cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def line_amounts(quantity: Decimal, unit_price: Decimal, tax_rate: Decimal) -> tuple[Decimal, Decimal]:
    net = cents(quantity * unit_price)
    return net, cents(net * tax_rate)


def dataset_summary(records: list[dict]) -> dict:
    return {
        "file_count": len(records),
        "unique_sha256_count": len({row["sha256"] for row in records}),
        "by_category": dict(Counter(row["case_category"] for row in records)),
        "by_extension": dict(Counter(PurePosixPath(row["relative_filename"]).suffix for row in records)),
        "by_vendor": dict(Counter(row["expected_invoice_fields"]["extracted_vendor_name"] for row in records)),
        "by_layout": dict(Counter(row["template_id"] for row in records)),
        "by_split": dict(Counter(row["dataset_split"] for row in records)),
        "by_expected_validation_outcome": dict(Counter(
            row["expected_validation_outcome"] for row in records
        )),
    }
