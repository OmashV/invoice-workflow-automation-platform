import argparse
import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from scripts.fixture_data import (
    BUSINESS, BUSINESS_CODE, CATEGORY_COUNTS, DIGITAL, EXACT, EXACT_CODE, EXTENSION_COUNTS, IMAGE,
    INVALID, INVALID_CODES, SCANNED, dataset_summary, line_amounts,
)
from scripts.invoice_layouts import DEMO_LABEL, LAYOUTS, invoice_details, total_rows
from scripts.vendor_master import load_vendors, normalize_name

EXPECTED_TYPES = {
    DIGITAL: {"digital_pdf"}, SCANNED: {"scanned_pdf"}, IMAGE: {"png", "jpeg"},
    EXACT: {"digital_pdf"}, BUSINESS: {"digital_pdf"}, INVALID: {"digital_pdf"},
}
EXPECTED_EXTENSIONS = {"digital_pdf": ".pdf", "scanned_pdf": ".pdf", "png": ".png", "jpeg": ".jpeg"}
DOCUMENT_PATH = re.compile(r"documents/[a-zA-Z0-9_-]+\.(?:pdf|png|jpeg)")
MONEY = re.compile(r"-?\d+\.\d{2}")
DECIMAL = re.compile(r"-?\d+(?:\.\d+)?")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def decimal_field(value: str, label: str, *, money: bool = False) -> Decimal:
    pattern = MONEY if money else DECIMAL
    require(isinstance(value, str) and pattern.fullmatch(value) is not None, f"{label} is not a decimal string")
    return Decimal(value)


def check_invoice(row: dict, vendors: dict[str, str]) -> list[str]:
    label = row["fixture_id"]
    fields = row["expected_invoice_fields"]
    number = fields["invoice_number"]
    normalized = fields["normalized_invoice_number"]
    vendor_code = fields["vendor_code"]
    name = fields["extracted_vendor_name"]
    require(normalized == (number.casefold() if number else None), f"{label}: inconsistent invoice number")
    require(fields["currency"] == "LKR", f"{label}: unexpected currency")
    require(bool(name), f"{label}: missing vendor name")
    issues = []
    if not number:
        issues.append("MISSING_INVOICE_NUMBER")
    if vendor_code is None:
        known_names = {normalize_name(vendor_name) for vendor_name in vendors.values()}
        require(normalize_name(name) not in known_names, f"{label}: unknown vendor is in the vendor master")
        issues.append("UNKNOWN_VENDOR")
    else:
        require(vendors.get(vendor_code) == name, f"{label}: incorrect vendor name or code")

    rate = decimal_field(fields["tax_rate"], f"{label} tax rate")
    require(0 <= rate <= 1, f"{label}: tax rate out of range")
    subtotal = tax = Decimal("0.00")
    items = row["expected_line_items"]
    require(isinstance(items, list) and bool(items), f"{label}: missing line items")
    for number_on_invoice, item in enumerate(items, start=1):
        line_label = f"{label} line {number_on_invoice}"
        require(item["line_number"] == number_on_invoice and bool(item["description"]), f"{line_label}: invalid line")
        quantity = decimal_field(item["quantity"], f"{line_label} quantity")
        unit_price = decimal_field(item["unit_price"], f"{line_label} unit price", money=True)
        net, line_tax = line_amounts(quantity, unit_price, rate)
        require(net == decimal_field(item["net_line_amount"], f"{line_label} net", money=True), f"{line_label}: net mismatch")
        require(line_tax == decimal_field(item["line_tax_amount"], f"{line_label} tax", money=True), f"{line_label}: tax mismatch")
        subtotal += net
        tax += line_tax

    require(subtotal == decimal_field(fields["subtotal"], f"{label} subtotal", money=True), f"{label}: subtotal mismatch")
    require(tax == decimal_field(fields["tax_amount"], f"{label} tax", money=True), f"{label}: tax mismatch")
    total = decimal_field(row["correct_total_amount"], f"{label} correct total", money=True)
    require(total == subtotal + tax, f"{label}: computed total mismatch")
    if decimal_field(fields["total_amount"], f"{label} printed total", money=True) != total:
        issues.append("INCORRECT_PRINTED_TOTAL")
    if date.fromisoformat(fields["due_date"]) < date.fromisoformat(fields["invoice_date"]):
        issues.append("DUE_DATE_BEFORE_INVOICE_DATE")
    return issues


def check_document(path: Path, row: dict) -> int:
    document_type = row["document_type"]
    if document_type in {"png", "jpeg"}:
        with Image.open(path) as image:
            require(image.format == document_type.upper(), f"{path.name}: incorrect image format")
            image.verify()
        with Image.open(path) as image:
            image.load()
        return 1

    pdf = PdfReader(path, strict=True)
    require(bool(pdf.pages), f"{path.name}: PDF has no pages")
    if document_type == "scanned_pdf":
        for page in pdf.pages:
            require(not page.extract_text().strip() and bool(page.images), f"{path.name}: expected an image-only PDF")
    else:
        fields = row["expected_invoice_fields"]
        layout = LAYOUTS[row["template_id"]]
        details = invoice_details(fields, layout)
        for page in pdf.pages:
            lines = [line.strip() for line in page.extract_text().splitlines()]
            require(DEMO_LABEL in lines, f"{path.name}: missing extractable text or synthetic label")
            require(fields["extracted_vendor_name"] in lines, f"{path.name}: printed vendor mismatch")
            require(all(detail in lines for detail in details), f"{path.name}: printed invoice details mismatch")
            number_lines = [line for line in lines if line.startswith("Invoice number:")]
            require(number_lines == details[:1], f"{path.name}: unexpected invoice number text")
        require(all(line in lines for line in total_rows(fields, layout)), f"{path.name}: printed totals mismatch")
    return len(pdf.pages)


def invoice_identity(row: dict) -> tuple[str | None, str | None]:
    fields = row["expected_invoice_fields"]
    return fields["vendor_code"], fields["normalized_invoice_number"]


def check_relationship(root: Path, row: dict, by_id: dict) -> str:
    label = row["fixture_id"]
    source = by_id.get(row["source_fixture_id"])
    require(source is not None and source["case_category"] == DIGITAL, f"{label}: invalid duplicate source")
    require(row["dataset_split"] == source["dataset_split"], f"{label}: duplicate group crosses splits")
    require(invoice_identity(row) == invoice_identity(source), f"{label}: duplicate invoice identity differs")
    if row["case_category"] == BUSINESS:
        require(row["sha256"] != source["sha256"], f"{label}: business duplicate has the same hash")
        return BUSINESS_CODE

    require(row["sha256"] == source["sha256"], f"{label}: exact duplicate hash differs")
    require(row["template_id"] == source["template_id"], f"{label}: exact duplicate layout differs")
    for key in ("expected_invoice_fields", "expected_line_items", "correct_total_amount"):
        require(row[key] == source[key], f"{label}: exact duplicate ground truth differs")
    duplicate_bytes = (root / row["relative_filename"]).read_bytes()
    source_bytes = (root / source["relative_filename"]).read_bytes()
    require(duplicate_bytes == source_bytes, f"{label}: exact duplicate bytes differ")
    return EXACT_CODE


def verify_fixtures(root: Path) -> dict:
    rows = [json.loads(line) for line in (root / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()]
    require(len(rows) == 50, "Expected exactly 50 manifest records")
    by_id = {row["fixture_id"]: row for row in rows}
    require(len(by_id) == 50 and all(by_id), "Fixture IDs must be nonempty and unique")
    paths = {row["relative_filename"] for row in rows}
    require(len(paths) == 50, "Expected exactly 50 unique manifest paths")
    require(all(DOCUMENT_PATH.fullmatch(path) for path in paths), "Invalid relative document path")
    documents = root / "documents"
    require(documents.is_dir() and not documents.is_symlink(), "Missing or linked documents directory")
    actual_paths = {path.relative_to(root).as_posix() for path in documents.rglob("*") if path.is_file()}
    require(paths == actual_paths, "Document files do not match the 50 manifest paths")
    require(Counter(row["case_category"] for row in rows) == CATEGORY_COUNTS, "Incorrect category counts")
    require(Counter(Path(path).suffix for path in paths) == EXTENSION_COUNTS, "Incorrect extension counts")

    vendors = {vendor["vendor_code"]: vendor["canonical_name"] for vendor in load_vendors()}
    invalid_issues = []
    evaluation_cases = set()
    digital_layouts = set()
    original_identities = set()
    multi_page_count = 0
    for row in rows:
        label = row["fixture_id"]
        path = root / row["relative_filename"]
        category = row["case_category"]
        document_type = row["document_type"]
        require(document_type in EXPECTED_TYPES[category], f"{label}: document type and category differ")
        require(path.suffix == EXPECTED_EXTENSIONS[document_type], f"{label}: wrong file extension")
        require(not path.is_symlink() and sha256(path.read_bytes()).hexdigest() == row["sha256"], f"{label}: file hash mismatch")
        require(row["template_id"] in LAYOUTS, f"{label}: unknown layout")
        split = row["dataset_split"]
        require(split in {"development", "evaluation"}, f"{label}: unknown split")
        if split == "evaluation":
            evaluation_cases.add(category)

        pages = check_document(path, row)
        if category == DIGITAL:
            digital_layouts.add(row["template_id"])
            multi_page_count += pages > 1

        issues = check_invoice(row, vendors)
        if category in {EXACT, BUSINESS}:
            require(not issues, f"{label}: duplicate has unrelated validation errors")
            issues.append(check_relationship(root, row, by_id))
            outcome = "duplicate"
        else:
            require(row["source_fixture_id"] is None, f"{label}: original invoice declares a source")
            identity = invoice_identity(row)
            if all(identity):
                require(identity not in original_identities, f"{label}: unmarked duplicate invoice identity")
                original_identities.add(identity)
            if category == INVALID:
                require(len(issues) == 1, f"{label}: expected exactly one invalid condition")
                invalid_issues.extend(issues)
                outcome = "invalid"
            else:
                require(not issues, f"{label}: valid case has validation errors")
                outcome = "valid"
        require(issues == row["expected_validation_issue_codes"], f"{label}: validation issue codes differ")
        require(outcome == row["expected_validation_outcome"], f"{label}: validation outcome differs")

    require(len({row["sha256"] for row in rows}) == 46, "Expected exactly 46 distinct SHA-256 hashes")
    require(Counter(invalid_issues) == Counter(INVALID_CODES), "Incorrect invalid-case distribution")
    require({DIGITAL, SCANNED} <= evaluation_cases, "Evaluation needs both digital and scanned valid invoices")
    require(len({row["dataset_split"] for row in rows}) == 2, "Expected both dataset splits")
    require(multi_page_count >= 2 and len(digital_layouts) >= 4, "Missing multi-page digital invoices or layouts")
    summary = dataset_summary(rows)
    saved_summary = json.loads((root / "dataset_summary.json").read_text(encoding="utf-8"))
    require(summary == saved_summary, "Dataset summary differs from the verified manifest")
    return summary


def compare_fixtures(root: Path, other: Path) -> None:
    require(root.resolve() != other.resolve(), "Provide two distinct fixture directories to compare")
    verify_fixtures(root)
    verify_fixtures(other)
    for filename in ("ground_truth.jsonl", "dataset_summary.json"):
        require((root / filename).read_bytes() == (other / filename).read_bytes(), f"{filename} differs between runs")


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the synthetic invoices and ground truth.")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--compare-dir", type=Path, help="Verify and compare a second generated directory")
    args = parser.parse_args()
    try:
        if args.compare_dir is not None:
            compare_fixtures(args.input_dir, args.compare_dir)
            print("Verified matching document hashes, manifests and summaries in both directories.")
        else:
            summary = verify_fixtures(args.input_dir)
            print(f"Verified {summary['file_count']} invoices and {summary['unique_sha256_count']} distinct hashes.")
    except (ArithmeticError, KeyError, OSError, PdfReadError, TypeError, ValueError) as error:
        parser.exit(1, f"Fixture verification failed: {error}\n")


if __name__ == "__main__":
    main()
