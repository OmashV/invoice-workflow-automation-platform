import argparse
import csv
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import mean, median
from unicodedata import normalize

from sqlalchemy import Connection, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_engine
from app.extraction_schemas import PARSER_VERSION, InvoiceHeader, LineItem
from app.models import Document, ExtractionAttempt

HEADER_FIELDS = tuple(InvoiceHeader.model_fields)
ITEM_FIELDS = tuple(field for field in LineItem.model_fields if field != "line_number")
AMOUNTS = {"subtotal", "tax_amount", "total_amount", "quantity", "unit_price", "net_line_amount", "line_tax_amount"}
DEFINITIONS = {
    "technical_success": "Successful persisted extractions divided by all expected unique files in the group.",
    "expected_present_accuracy": "Correct expected-present values divided by all expected-present values, including unavailable documents and failed extractions.",
    "missing_field_rate": "Expected-present values with no actual value divided by all expected-present values.",
    "expected_absent_accuracy": "Null predictions on successful extractions divided by all intentionally absent fields. No result never counts as correct.",
    "line_count_accuracy": "Successful extractions with equal line counts divided by all expected unique files.",
    "line_matching": "Compare the same row position and require equality of description, quantity, unit price, net amount and line tax. An incorrect paired row counts as one false positive and one false negative.",
    "normalization": "Unicode NFKC, collapsed whitespace and case folding for text, ISO dates, uppercase-equivalent currency codes, and exact Decimal equality for amounts. No tolerance, arithmetic correction or OCR substitution.",
    "processing_time": "Minimum, mean, median and maximum milliseconds across completed selected attempts, including recorded failures. Timing is extraction work through parsing and excludes database persistence.",
}


@dataclass(frozen=True)
class Snapshot:
    outcome: str
    payload: dict | None = None
    duration_ms: int | None = None
    error_code: str | None = None


def unique_records(records: list[dict]) -> list[dict]:
    originals = {}
    copies = []
    for row in records:
        digest = row["sha256"]
        if row["case_category"] == "exact_duplicate":
            copies.append(row)
        elif digest in originals:
            raise ValueError("Manifest has multiple originals for one hash")
        else:
            originals[digest] = row
    for copy in copies:
        original = originals.get(copy["sha256"])
        if not original or copy["dataset_split"] != original["dataset_split"] or copy["source_fixture_id"] != original["fixture_id"]:
            raise ValueError("An exact duplicate has no matching original in the same split")
    if not originals:
        raise ValueError("Manifest contains no unique fixtures")
    return list(originals.values())


def read_snapshots(connection: Connection, expected_db: str, digests: list[str]) -> dict[str, Snapshot]:
    database = connection.scalar(text("SELECT current_database()"))
    if database != expected_db:
        raise ValueError(f"Expected database {expected_db!r}, connected to {database!r}")
    rows = connection.execute(select(
        Document.sha256, ExtractionAttempt.id, ExtractionAttempt.structured_output,
        ExtractionAttempt.execution_metadata, ExtractionAttempt.completed_at,
    ).outerjoin(ExtractionAttempt, ExtractionAttempt.document_id == Document.id).where(
        Document.sha256.in_(digests),
    ).order_by(ExtractionAttempt.created_at, ExtractionAttempt.id))
    snapshots = {}
    for row in rows:
        if row.sha256 in snapshots and snapshots[row.sha256].outcome == "extracted":
            continue  # Use the first successful persisted payload, regardless of later candidate edits.
        metadata = row.execution_metadata or {}
        payload = row.structured_output
        if row.id is None:
            outcome = "not_attempted"
        elif row.completed_at is None:
            outcome = "processing"
        elif not metadata.get("error_code") and payload and "header" in payload and "parser_version" in payload:
            outcome = "extracted"
        else:
            outcome = "failed"
        snapshots[row.sha256] = Snapshot(outcome, payload, metadata.get("duration_ms"), metadata.get("error_code"))
    return snapshots


def normalized(field: str, value):
    if value is None:
        return None
    try:
        if field in AMOUNTS:
            number = Decimal(str(value))
            return number if number.is_finite() else ("invalid", str(value))
        if field in {"invoice_date", "due_date"}:
            return date.fromisoformat(str(value))
    except (InvalidOperation, ValueError):
        return ("invalid", str(value))
    clean = " ".join(normalize("NFKC", str(value)).casefold().split())
    return clean or None


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def compare_document(row: dict, snapshot: Snapshot) -> tuple[dict, list[dict], list[dict]]:
    payload = snapshot.payload or {}
    success = snapshot.outcome == "extracted"
    expected = row["expected_invoice_fields"]
    actual = payload.get("header", {}) if success else {}
    fields = []
    for field in HEADER_FIELDS:
        expected_value = normalized(field, expected.get(field))
        actual_value = normalized(field, actual.get(field))
        fields.append({"field": field, "expected_present": expected_value is not None,
                       "actual_present": actual_value is not None, "match": success and actual_value == expected_value})

    expected_items = row["expected_line_items"]
    actual_items = payload.get("line_items", []) if success else []
    item_results = []
    for index in range(max(len(expected_items), len(actual_items))):
        expected_item = expected_items[index] if index < len(expected_items) else None
        actual_item = actual_items[index] if index < len(actual_items) else None
        different = [field for field in ITEM_FIELDS if expected_item is None or actual_item is None or
                     normalized(field, expected_item.get(field)) != normalized(field, actual_item.get(field))]
        item_results.append({
            "fixture_id": row["fixture_id"], "sha256": row["sha256"], "split": row["dataset_split"],
            "position": index + 1, "expected_line": expected_item is not None, "extracted_line": actual_item is not None,
            "match": not different, "mismatching_fields": "|".join(different),
        })

    result = {
        "fixture_id": row["fixture_id"], "sha256": row["sha256"], "split": row["dataset_split"],
        "document_type": "image" if row["document_type"] in {"png", "jpeg"} else row["document_type"],
        "case_category": row["case_category"], "outcome": snapshot.outcome, "error_code": snapshot.error_code,
        "parser_version": payload.get("parser_version"), "method": payload.get("extraction_method"),
        "duration_ms": snapshot.duration_ms, "expected_lines": len(expected_items), "extracted_lines": len(actual_items),
        "matched_lines": sum(item["match"] for item in item_results),
        "line_count_match": success and len(expected_items) == len(actual_items),
        "mismatching_fields": "|".join(field["field"] for field in fields if not field["match"]),
    }
    return result, fields, item_results


def summarize_group(members: list[tuple[dict, list[dict], list[dict]]], split: str, kind: str) -> tuple[dict, list[dict]]:
    documents = [member[0] for member in members]
    field_results = [item for member in members for item in member[1]]
    groups = []
    for name in HEADER_FIELDS:
        present = [row for row in field_results if row["field"] == name and row["expected_present"]]
        absent = [row for row in field_results if row["field"] == name and not row["expected_present"]]
        matches = sum(row["match"] for row in present)
        missing = sum(not row["actual_present"] for row in present)
        correctly_absent = sum(row["match"] for row in absent)
        groups.append({
            "split": split, "document_type": kind, "field": name, "expected_present": len(present),
            "correct_present": matches, "missing_predictions": missing,
            "expected_present_accuracy": ratio(matches, len(present)), "missing_field_rate": ratio(missing, len(present)),
            "expected_absent": len(absent), "correctly_absent": correctly_absent,
            "expected_absent_accuracy": ratio(correctly_absent, len(absent)),
        })
    time = [row["duration_ms"] for row in documents if row["duration_ms"] is not None]
    count = len(documents)
    extracted = sum(row["outcome"] == "extracted" for row in documents)
    expected_lines = sum(row["expected_lines"] for row in documents)
    actual_lines = sum(row["extracted_lines"] for row in documents)
    matched_lines = sum(row["matched_lines"] for row in documents)
    expected_present = sum(row["expected_present"] for row in groups)
    expected_absent = sum(row["expected_absent"] for row in groups)
    stats = {
        "split": split, "document_type": kind, "expected_documents": count, "extracted": extracted,
        "missing_documents": sum(row["outcome"] == "missing_document" for row in documents),
        "unsuccessful_extractions": sum(row["outcome"] not in {"extracted", "missing_document"} for row in documents),
        "technical_success_rate": ratio(extracted, count),
        "expected_present_accuracy": ratio(sum(row["correct_present"] for row in groups), expected_present),
        "missing_field_rate": ratio(sum(row["missing_predictions"] for row in groups), expected_present),
        "expected_absent_accuracy": ratio(sum(row["correctly_absent"] for row in groups), expected_absent),
        "line_count_accuracy": ratio(sum(row["line_count_match"] for row in documents), count),
        "line_precision": ratio(matched_lines, actual_lines), "line_recall": ratio(matched_lines, expected_lines),
        "processing_ms": {"count": len(time), "min": min(time), "median": median(time), "mean": mean(time), "max": max(time)} if time else {"count": 0},
    }
    return stats, groups


def evaluate(records: list[dict], snapshots: dict[str, Snapshot]) -> tuple[dict, list[dict], list[dict], list[dict]]:
    originals = unique_records(records)
    results = [compare_document(row, snapshots.get(row["sha256"], Snapshot("missing_document"))) for row in originals]
    summary_groups, field_rows = [], []
    for split in ("all", "development", "evaluation"):
        for kind in ("all", "digital_pdf", "scanned_pdf", "image"):
            members = [member for member in results if (split == "all" or member[0]["split"] == split)
                       and (kind == "all" or member[0]["document_type"] == kind)]
            stats, fields = summarize_group(members, split, kind)
            summary_groups.append(stats)
            field_rows.extend(fields)
    documents = [member[0] for member in results]
    lines = [line for member in results for line in member[2]]
    return {
        "evaluator_parser_version": PARSER_VERSION,
        "observed_parser_versions": sorted({row["parser_version"] for row in documents if row["parser_version"]}),
        "manifest_records": len(records), "unique_expected_documents": len(originals),
        "excluded_exact_duplicates": len(records) - len(originals),
        "split_counts": {split: sum(row["split"] == split for row in documents) for split in ("development", "evaluation")},
        "definitions": DEFINITIONS, "groups": summary_groups,
    }, field_rows, documents, lines


def write_csv(path: Path, rows: list[dict], *, fields: list[str] | None = None) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]) if rows else (fields or []))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate persisted extraction payloads against synthetic ground truth.")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        records = [json.loads(line) for line in (args.input_dir / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()]
        originals = unique_records(records)
        with get_engine().connect().execution_options(postgresql_readonly=True) as connection:
            snapshots = read_snapshots(connection, args.expected_db, [row["sha256"] for row in originals])
        summary, fields, documents, lines = evaluate(records, snapshots)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "evaluation_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        write_csv(args.output_dir / "field_accuracy.csv", fields)
        write_csv(args.output_dir / "document_results.csv", documents)
        write_csv(args.output_dir / "line_item_results.csv", lines, fields=[
            "fixture_id", "sha256", "split", "position", "expected_line", "extracted_line", "match", "mismatching_fields",
        ])
    except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError) as error:
        message = str(error) if isinstance(error, ValueError) else f"{type(error).__name__} while reading data or writing reports"
        parser.exit(1, f"Evaluation failed: {message}\n")
    totals = summary["groups"][0]
    print(json.dumps(totals, indent=2))
    if totals["missing_documents"]:
        parser.exit(1, "Reports written. Some expected documents are missing from the database.\n")


if __name__ == "__main__":
    main()
