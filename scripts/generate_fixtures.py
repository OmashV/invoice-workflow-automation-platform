import argparse
import json
import random
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageEnhance, ImageFilter

from scripts.fixture_data import (
    BUSINESS, BUSINESS_CODE, DIGITAL, EXACT, EXACT_CODE, IMAGE, INVALID, INVALID_CODES, SCANNED,
    dataset_summary, line_amounts,
)
from scripts.invoice_layouts import LAYOUTS, embed_scan, render_digital
from scripts.vendor_master import load_vendors

SEED = 20261220
INVOICE_START_DATE = date(2025, 2, 3)
TAX_RATES = tuple(map(Decimal, ("0.00", "0.05", "0.08", "0.125")))
ITEM_NAMES = (
    "Archive labels", "Display mounts", "Drawing sheets", "Fabric swatches", "Folded sleeves",
    "Grid notebooks", "Packing inserts", "Paperboard trays", "Sample cards", "Workshop rolls",
)


def make_line_items(count: int, tax_rate: Decimal, rng: random.Random) -> list[dict]:
    items = []
    for number in range(1, count + 1):
        quantity = Decimal(rng.randint(2, 80)) / 4
        unit_price = Decimal(rng.randint(1_875, 154_999)).scaleb(-2)
        net, tax = line_amounts(quantity, unit_price, tax_rate)
        items.append({
            "line_number": number,
            "description": f"{rng.choice(ITEM_NAMES)} / Lot {100 + number}",
            "quantity": str(quantity),
            "unit_price": str(unit_price),
            "net_line_amount": str(net),
            "line_tax_amount": str(tax),
        })
    return items


def make_invoice(index: int, vendor: dict, issue: str | None, rng: random.Random) -> dict:
    tax_rate = TAX_RATES[(index - 1) % len(TAX_RATES)]
    item_count = {1: 21, 6: 24}.get(index)
    if item_count is None:
        item_count = rng.randint(1, 8)
    line_items = make_line_items(item_count, tax_rate, rng)
    subtotal = sum(Decimal(item["net_line_amount"]) for item in line_items)
    tax = sum(Decimal(item["line_tax_amount"]) for item in line_items)
    total = subtotal + tax
    invoice_date = INVOICE_START_DATE + timedelta(days=rng.randint(0, 250))
    due_date = invoice_date + timedelta(days=rng.choice([7, 14, 21, 30, 45]))
    number = f"{vendor['vendor_code'].removeprefix('SYN-')}-{rng.choice(('PL', 'QW', 'RK'))}-{5000 + index}"
    if issue == "MISSING_INVOICE_NUMBER":
        number = None
    elif issue == "UNKNOWN_VENDOR":
        vendor = {"vendor_code": None, "canonical_name": "Moon Sprocket General Supply"}
    elif issue == "INCORRECT_PRINTED_TOTAL":
        total += Decimal("17.35")
    elif issue == "DUE_DATE_BEFORE_INVOICE_DATE":
        due_date = invoice_date - timedelta(days=3)
    return {
        "expected_invoice_fields": {
            "invoice_number": number,
            "normalized_invoice_number": number.casefold() if number is not None else None,
            "vendor_code": vendor["vendor_code"],
            "extracted_vendor_name": vendor["canonical_name"],
            "invoice_date": invoice_date.isoformat(),
            "due_date": due_date.isoformat(),
            "currency": "LKR",
            "tax_rate": str(tax_rate),
            "subtotal": str(subtotal),
            "tax_amount": str(tax),
            "total_amount": str(total),
        },
        "correct_total_amount": str(subtotal + tax),
        "expected_line_items": line_items,
        "expected_validation_issue_codes": [issue] if issue else [],
        "expected_validation_outcome": "invalid" if issue else "valid",
        "source_fixture_id": None,
    }


def with_file(record: dict, index: int, category: str, document_type: str) -> dict:
    extension = {"digital_pdf": "pdf", "scanned_pdf": "pdf", "png": "png", "jpeg": "jpeg"}[document_type]
    return dict(
        record,
        fixture_id=f"fixture-{index:03d}",
        relative_filename=f"documents/invoice-{index:03d}.{extension}",
        case_category=category,
        document_type=document_type,
    )


def make_records(rng: random.Random) -> list[dict]:
    vendors = load_vendors()
    layouts = tuple(LAYOUTS)
    records = []
    categories = (
        [(DIGITAL, "digital_pdf", None)] * 24
        + [(SCANNED, "scanned_pdf", None)] * 10
        + [(IMAGE, "png", None)] * 3
        + [(IMAGE, "jpeg", None)] * 2
        + [(INVALID, "digital_pdf", issue) for issue in INVALID_CODES]
    )
    for index, (category, document_type, issue) in enumerate(categories, start=1):
        record = make_invoice(index, vendors[(index - 1) % len(vendors)], issue, rng)
        record["template_id"] = layouts[(index - 1) % len(layouts)]
        record["dataset_split"] = "evaluation" if index % 5 in {1, 4} else "development"
        records.append(with_file(record, index, category, document_type))

    for category, issue, source_indexes in (
        (EXACT, EXACT_CODE, (1, 3, 7, 12)),
        (BUSINESS, BUSINESS_CODE, (2, 6, 11)),
    ):
        for source_index in source_indexes:
            source = records[source_index - 1]
            duplicate = dict(
                source,
                source_fixture_id=source["fixture_id"],
                expected_validation_issue_codes=[issue],
                expected_validation_outcome="duplicate",
            )
            if category == BUSINESS:
                duplicate["template_id"] = layouts[(layouts.index(source["template_id"]) + 1) % len(layouts)]
            records.append(with_file(duplicate, len(records) + 1, category, "digital_pdf"))
    return records


def raster_pages(digital_pdf: bytes) -> list[Image.Image]:
    images = []
    with pdfium.PdfDocument(digital_pdf) as document:
        for page_number in range(len(document)):
            page = document[page_number]
            try:
                bitmap = page.render(scale=1.65)
                try:
                    images.append(bitmap.to_pil().convert("RGB"))
                finally:
                    bitmap.close()
            finally:
                page.close()
    return images


def vary_scan(image: Image.Image, rng: random.Random) -> Image.Image:
    image = image.rotate(rng.uniform(-1.1, 1.1), resample=Image.Resampling.BICUBIC, fillcolor="white")
    image = ImageEnhance.Contrast(image).enhance(rng.uniform(0.84, 1.04))
    return image.filter(ImageFilter.GaussianBlur(radius=rng.uniform(0.1, 0.7)))


def write_fixture(path: Path, record: dict, rng: random.Random) -> None:
    pdf = render_digital(record)
    document_type = record["document_type"]
    if document_type == "digital_pdf":
        path.write_bytes(pdf)
    elif document_type == "scanned_pdf":
        path.write_bytes(embed_scan([vary_scan(page, rng) for page in raster_pages(pdf)]))
    else:
        (image,) = raster_pages(pdf)
        if document_type == "png":
            image.save(path, format="PNG", compress_level=6)
        else:
            image.save(path, format="JPEG", quality=89, optimize=False, progressive=False)


def generate_fixtures(output_dir: Path) -> None:
    (output_dir / "documents").mkdir(parents=True, exist_ok=True)
    records = make_records(random.Random(SEED))
    scan_rng = random.Random(SEED + 1)
    paths = {}
    for record in records:
        path = output_dir / record["relative_filename"]
        if record["case_category"] == EXACT:
            path.write_bytes(paths[record["source_fixture_id"]].read_bytes())
        else:
            write_fixture(path, record, scan_rng)
        record["sha256"] = sha256(path.read_bytes()).hexdigest()
        paths[record["fixture_id"]] = path

    manifest = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
    summary = json.dumps(dataset_summary(records), indent=2, sort_keys=True) + "\n"
    (output_dir / "ground_truth.jsonl").write_text(manifest, encoding="utf-8", newline="\n")
    (output_dir / "dataset_summary.json").write_text(summary, encoding="utf-8", newline="\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate 50 synthetic invoice files and their ground truth.")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    generate_fixtures(args.output_dir)
    print(f"Generated 50 synthetic invoices in {args.output_dir}.")


if __name__ == "__main__":
    main()
