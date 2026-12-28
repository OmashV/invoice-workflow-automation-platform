import argparse
import csv
import json
from hashlib import file_digest, sha256
from pathlib import Path
from time import perf_counter

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_engine
from app.extraction_schemas import PARSER_VERSION
from app.invoice_parser import parse_invoice
from app.models import Document
from app.ocr import PageFailure
from app.optimized_extraction import CANDIDATE_VERSION, candidate_extraction
from app.text_extraction import extract_pages
from scripts.evaluate_extraction import (
    HEADER_FIELDS, ITEM_FIELDS, Snapshot, compare_document, evaluate, normalized, read_snapshots, unique_records, write_csv,
)
from scripts.verify_validation import extraction_digests

MIME_TYPES = {"digital_pdf": "application/pdf", "scanned_pdf": "application/pdf", "png": "image/png", "jpeg": "image/jpeg"}
METRICS = ("technical_success_rate", "expected_present_accuracy", "expected_absent_accuracy", "missing_field_rate",
           "line_count_accuracy", "line_precision", "line_recall", "line_f1", "missing_expected_fields",
           "processing_mean_ms", "processing_median_ms")


def f1(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None:
        return None
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def source_fingerprint() -> str:
    root = Path(__file__).resolve().parents[1] / "app"
    code = sha256()
    for name in ("invoice_parser.py", "ocr.py", "optimized_extraction.py", "text_extraction.py", "extraction_schemas.py"):
        code.update(name.encode())
        code.update((root / name).read_bytes())
    return code.hexdigest()


def benchmark_inputs(root: Path, originals: list[dict]) -> dict[str, Path]:
    base = root.resolve()
    paths = {}
    for row in originals:
        path = (base / row["relative_filename"]).resolve(strict=True)
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError(f"Fixture path escapes the input directory for {row['fixture_id']}")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                raise ValueError(f"Fixture SHA-256 mismatch for {row['fixture_id']}")
        paths[row["sha256"]] = path
    return paths


def run_extraction(path: Path, mime_type: str, settings: Settings, *, candidate: bool) -> Snapshot:
    started = perf_counter()
    try:
        if candidate:
            payload, pages = candidate_extraction(path, mime_type, settings)
        else:
            pages = extract_pages(path, mime_type, settings)
            payload = parse_invoice(pages)
        duration = round((perf_counter() - started) * 1000)
        if not any(page.metadata.usable for page in pages):
            codes = [page.metadata.error_code for page in pages]
            code = next((code for code in ("OCR_TIMEOUT", "OCR_ERROR") if code in codes), None)
            return Snapshot("failed", duration_ms=duration, error_code=code or next(filter(None, codes), "NO_USABLE_TEXT"))
        return Snapshot("extracted", payload.model_dump(mode="json"), duration)
    except PageFailure as error:
        code = error.code
    except (OSError, ValueError, RuntimeError) as error:
        code = type(error).__name__
    return Snapshot("failed", duration_ms=round((perf_counter() - started) * 1000), error_code=code)


def csv_matches(path: Path, actual: list[dict], *, exclude: set[str] | None = None) -> bool:
    exclude = exclude or set()
    with path.open(encoding="utf-8", newline="") as stream:
        saved = [{key: value for key, value in row.items() if key not in exclude} for row in csv.DictReader(stream)]
    return saved == [{key: "" if value is None else str(value) for key, value in row.items() if key not in exclude} for row in actual]


def verify_saved_baseline(directory: Path, evaluation: tuple) -> dict:
    summary, fields, documents, lines = evaluation
    saved = json.loads((directory / "evaluation_summary.json").read_text(encoding="utf-8"))

    def accuracy(data: dict) -> dict:
        return data | {"groups": [{key: value for key, value in group.items() if key != "processing_ms"} for group in data["groups"]]}

    return {
        "accuracy_summary_matches": accuracy(saved) == accuracy(summary),
        "document_results_match": csv_matches(directory / "document_results.csv", documents, exclude={"duration_ms"}),
        "field_results_match": csv_matches(directory / "field_accuracy.csv", fields),
        "line_results_match": csv_matches(directory / "line_item_results.csv", lines),
        "timings_match": csv_matches(directory / "document_results.csv", documents) and saved["groups"] == summary["groups"],
    }


def enriched_groups(evaluation: tuple) -> list[dict]:
    summary, fields, _, _ = evaluation
    return [group | {"line_f1": f1(group["line_precision"], group["line_recall"]),
                     "missing_expected_fields": sum(field["missing_predictions"] for field in fields if
                                                    (field["split"], field["document_type"]) == (group["split"], group["document_type"])),
                     "processing_mean_ms": group["processing_ms"].get("mean"),
                     "processing_median_ms": group["processing_ms"].get("median")} for group in summary["groups"]]


def compare_groups(baseline: list[dict], replay: list[dict], candidate: list[dict]) -> list[dict]:
    result = []
    for before, current, after in zip(baseline, replay, candidate, strict=True):
        row = {key: before[key] for key in ("split", "document_type", "expected_documents")}
        for metric in METRICS:
            sample_before, sample_current, sample_after = before[metric], current[metric], after[metric]
            row.update({f"baseline_{metric}": sample_before, f"replay_{metric}": sample_current, f"candidate_{metric}": sample_after,
                        f"delta_{metric}": sample_after - sample_before if sample_before is not None and sample_after is not None else None})
        result.append(row)
    return result


def recommendation(comparison: list[dict], baseline_fields: list[dict], candidate_fields: list[dict],
                   baseline_verified: bool, preserved: bool) -> str:
    overall = next(row for row in comparison if row["split"] == row["document_type"] == "all")
    held_out = next(row for row in comparison if row["split"] == "evaluation" and row["document_type"] == "all")
    header_regression = any(new["correct_present"] < old["correct_present"] or new["correctly_absent"] < old["correctly_absent"]
                            for old, new in zip(baseline_fields, candidate_fields, strict=True)
                            if old["document_type"] == "all" and old["split"] in ("all", "evaluation"))
    if (baseline_verified and preserved and not header_regression
            and all(row["delta_line_f1"] is not None and row["delta_line_f1"] > 0 for row in (overall, held_out))
            and all(row["delta_technical_success_rate"] is not None and row["delta_technical_success_rate"] >= 0
                    for row in (overall, held_out))):
        return "recommend_candidate_for_review"
    return "retain_baseline"


def error_reports(originals: list[dict], baseline: dict[str, Snapshot], candidate: dict[str, Snapshot]) -> tuple[list[dict], list[dict]]:
    header_errors, line_errors = [], []
    for row in originals:
        digest = row["sha256"]
        before, after = baseline.get(digest, Snapshot("missing_document")), candidate[digest]
        old = before.payload or {}
        new = after.payload or {}
        expected = row["expected_invoice_fields"]
        details = {"fixture_id": row["fixture_id"], "split": row["dataset_split"], "document_type": row["document_type"]}
        for field in HEADER_FIELDS:
            values = (expected.get(field), old.get("header", {}).get(field), new.get("header", {}).get(field))
            correct, original, improved = (normalized(field, value) for value in values)
            baseline_match = before.outcome == "extracted" and correct == original
            candidate_match = after.outcome == "extracted" and correct == improved
            if not baseline_match or not candidate_match:
                header_errors.append(dict(details, field=field, expected=values[0], baseline=values[1], candidate=values[2],
                                          baseline_match=baseline_match, candidate_match=candidate_match))
        old_errors = {line["position"]: line["mismatching_fields"] for line in compare_document(row, before)[2] if not line["match"]}
        new_errors = {line["position"]: line["mismatching_fields"] for line in compare_document(row, after)[2] if not line["match"]}
        for position in sorted(old_errors.keys() | new_errors.keys()):
            values = []
            for items in (row["expected_line_items"], old.get("line_items", []), new.get("line_items", [])):
                item = items[position - 1] if len(items) >= position else None
                values.append(json.dumps({field: item.get(field) for field in ITEM_FIELDS} if item else None, sort_keys=True))
            line_errors.append(dict(details, position=position, baseline_mismatches=old_errors.get(position, ""),
                                    candidate_mismatches=new_errors.get(position, ""), expected=values[0], baseline=values[1], candidate=values[2]))
    return header_errors, line_errors


def database_baseline(expected_db: str, digests: list[str]) -> tuple[dict, dict, int]:
    with get_engine().connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True) as connection:
        snapshots = read_snapshots(connection, expected_db, digests)
        excluded = connection.scalar(select(func.count()).select_from(Document).where(Document.sha256.not_in(digests)))
        with Session(connection) as session:
            attempts = extraction_digests(session, digests)
    return snapshots, attempts, excluded


def benchmark(input_dir: Path, baseline_dir: Path, expected_db: str, output_dir: Path, settings: Settings) -> dict:
    records = [json.loads(line) for line in (input_dir / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()]
    originals = unique_records(records)
    if len(originals) != 46:
        raise ValueError("Expected the 46 unique original Day 04 benchmark documents")
    paths = benchmark_inputs(input_dir, originals)
    digests = list(paths)
    fingerprint = source_fingerprint()
    persisted, original_attempts, excluded = database_baseline(expected_db, digests)
    before = evaluate(records, persisted)
    saved_checks = verify_saved_baseline(baseline_dir, before)
    baseline_verified = all(result for check, result in saved_checks.items() if check != "timings_match")
    replay, candidate = {}, {}
    for row in originals:
        digest = row["sha256"]
        path, mime_type = paths[digest], MIME_TYPES[row["document_type"]]
        replay[digest] = run_extraction(path, mime_type, settings, candidate=False)
        candidate[digest] = run_extraction(path, mime_type, settings, candidate=True)
    if fingerprint != source_fingerprint():
        raise ValueError("Candidate sources changed during the benchmark run")
    _, later_attempts, _ = database_baseline(expected_db, digests)
    preserved = len(original_attempts) == len(digests) and original_attempts == later_attempts
    control, after = evaluate(records, replay), evaluate(records, candidate)
    comparison = compare_groups(enriched_groups(before), enriched_groups(control), enriched_groups(after))
    header_errors, line_errors = error_reports(originals, persisted, candidate)
    summary = {"database": expected_db, "baseline_parser": PARSER_VERSION, "candidate_parser": CANDIDATE_VERSION,
               "candidate_source_sha256": fingerprint, "unique_benchmark_documents": len(originals),
               "excluded_exact_copies": len(records) - len(originals), "excluded_nonbenchmark_database_documents": excluded,
               "ocr_settings": {name: getattr(settings, name) for name in (
                   "ocr_language", "ocr_pdf_dpi", "ocr_page_timeout_seconds", "ocr_max_image_side", "ocr_max_image_pixels",
               )},
               "saved_baseline_checks": saved_checks, "baseline_accuracy_verified": baseline_verified,
               "original_extraction_attempts_preserved": preserved, "definitions": before[0]["definitions"],
               "recommendation": recommendation(comparison, before[1], after[1], baseline_verified, preserved),
               "groups": comparison}
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "benchmark_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    write_csv(output_dir / "comparison_metrics.csv", comparison)
    write_csv(output_dir / "header_accuracy.csv", [dict(row, run=kind) for kind, result in (
        ("persisted_baseline", before), ("replayed_baseline", control), ("candidate", after),
    ) for row in result[1]])
    write_csv(output_dir / "document_comparison.csv", [
        {key: old[key] for key in ("fixture_id", "sha256", "split", "document_type", "expected_lines")} | {
            f"{kind}_{key}": row[key] for kind, row in (("baseline", old), ("replay", current), ("candidate", new))
            for key in ("outcome", "error_code", "method", "duration_ms", "extracted_lines", "matched_lines", "mismatching_fields")
        } for old, current, new in zip(before[2], control[2], after[2], strict=True)
    ])
    error_fields = ["fixture_id", "split", "document_type"]
    write_csv(output_dir / "header_error_analysis.csv", header_errors,
              fields=[*error_fields, "field", "expected", "baseline", "candidate", "baseline_match", "candidate_match"])
    write_csv(output_dir / "line_error_analysis.csv", line_errors,
              fields=[*error_fields, "position", "baseline_mismatches", "candidate_mismatches", "expected", "baseline", "candidate"])
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare the frozen extraction candidate with the original Day 04 benchmark.")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--baseline-dir", type=Path, required=True)
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        summary = benchmark(args.input_dir, args.baseline_dir, args.expected_db, args.output_dir, Settings())
    except (OSError, ValueError, SQLAlchemyError, KeyError, TypeError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Benchmark failed ({message}).\n")
    print(json.dumps({"recommendation": summary["recommendation"], "saved_baseline_checks": summary["saved_baseline_checks"],
                      "original_extraction_attempts_preserved": summary["original_extraction_attempts_preserved"],
                      "overall": summary["groups"][0]}, indent=2))
    if not summary["baseline_accuracy_verified"] or not summary["original_extraction_attempts_preserved"]:
        parser.exit(1, "The benchmark reports contain an original baseline integrity failure.\n")


if __name__ == "__main__":
    main()
