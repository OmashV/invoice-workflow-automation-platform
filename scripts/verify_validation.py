import argparse
import json
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import get_engine
from app.extraction_schemas import ExtractionPayload, InvoiceHeader, LineItem
from app.extraction_service import candidate_amount
from app.invoice_normalization import normalize_invoice_number
from app.models import (
    ApprovalDecision, AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, InvoiceLineItem, ValidationIssue,
)
from app.validation_rules import REVIEW_SEVERITIES
from app.validation_schemas import IssueDetails
from app.validation_service import COMPLETED_EVENT, DUPLICATE_CODE
from scripts.evaluate_extraction import read_snapshots, unique_records, write_csv
from scripts.fixture_data import EXACT, EXACT_CODE

MANIFEST_CODES = {
    "MISSING_INVOICE_NUMBER": "MISSING_INVOICE_NUMBER",
    "UNKNOWN_VENDOR": "VENDOR_NOT_FOUND",
    "INCORRECT_PRINTED_TOTAL": "TOTAL_MISMATCH",
    "DUE_DATE_BEFORE_INVOICE_DATE": "INVALID_DUE_DATE",
    "BUSINESS_DUPLICATE": DUPLICATE_CODE,
}
CSV_FIELDS = [*IssueDetails.model_fields, "fixture_id", "case_category", "status", "finding_kind"]


def planted_findings(records: list[dict]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    expected, peers = defaultdict(set), defaultdict(set)
    ids = {row["fixture_id"] for row in records}
    for row in records:
        fixture = row["fixture_id"]
        for code in row["expected_validation_issue_codes"]:
            if code == EXACT_CODE and row["case_category"] == EXACT:
                continue  # Exact file duplicates are handled at ingestion.
            if code == EXACT_CODE or code not in MANIFEST_CODES:
                raise ValueError(f"Unknown manifest validation label {code!r} on {fixture}")
            expected[fixture].add(MANIFEST_CODES[code])
            if code == "BUSINESS_DUPLICATE":
                source = row["source_fixture_id"]
                if source not in ids or source == fixture:
                    raise ValueError(f"Invalid business duplicate source for {fixture}")
                peers[fixture].add(source)
                peers[source].add(fixture)
                expected[source].add(DUPLICATE_CODE)
    return expected, peers


def extraction_digests(session: Session, digests: list[str]) -> dict[str, str]:
    attempts = defaultdict(list)
    table = ExtractionAttempt.__table__
    rows = session.execute(select(Document.sha256, *table.c).select_from(Document).join(
        table, table.c.document_id == Document.id,
    ).where(Document.sha256.in_(digests)).order_by(table.c.created_at, table.c.id)).mappings()
    for row in rows:
        attempts[row["sha256"]].append({field: row[field] for field in table.c.keys()})
    return {digest: sha256(json.dumps(rows, sort_keys=True, default=str).encode("utf-8")).hexdigest()
            for digest, rows in attempts.items()}


def original_candidate_values(payload: ExtractionPayload) -> tuple[dict, list[dict]]:
    header = payload.header.model_dump()
    for field in ("subtotal", "tax_amount", "total_amount"):
        header[field] = candidate_amount(header[field], 2, field, [])
    expected_lines = []
    for line in payload.line_items:
        values = line.model_dump()
        for field, scale in (("quantity", 4), ("unit_price", 2), ("net_line_amount", 2), ("line_tax_amount", 2)):
            values[field] = candidate_amount(values[field], scale, field, [])
        expected_lines.append(values)
    return header, expected_lines


def preserves_candidate(invoice: Invoice, items: list[InvoiceLineItem], payload: ExtractionPayload) -> bool:
    header, expected_lines = original_candidate_values(payload)
    return (header == InvoiceHeader.model_validate(invoice).model_dump()
            and invoice.normalized_invoice_number == normalize_invoice_number(payload.header.invoice_number)
            and expected_lines == [LineItem.model_validate(item).model_dump() for item in items])


def verify(session: Session, records: list[dict], expected_db: str, baseline: dict | None = None) -> tuple[dict, list[dict]]:
    originals = unique_records(records)
    if not originals:
        raise ValueError("The manifest does not contain invoices")
    expected, peers = planted_findings(records)
    hashes = [row["sha256"] for row in originals]
    snapshots = read_snapshots(session.connection(), expected_db, hashes)
    documents = {item.sha256: item for item in session.scalars(select(Document).where(Document.sha256.in_(hashes)))}
    ids = [item.id for item in documents.values()]
    fixture_documents = {row["fixture_id"]: documents[row["sha256"]] for row in originals if row["sha256"] in documents}
    invoices = {item.document_id: item for item in session.scalars(select(Invoice).where(Invoice.document_id.in_(ids)))}
    lines = defaultdict(list)
    for item in session.scalars(select(InvoiceLineItem).where(
        InvoiceLineItem.invoice_id.in_([invoice.id for invoice in invoices.values()]),
    ).order_by(InvoiceLineItem.line_number)):
        lines[item.invoice_id].append(item)
    issues = defaultdict(list)
    for issue in session.scalars(select(ValidationIssue).where(ValidationIssue.document_id.in_(ids)).order_by(
        ValidationIssue.created_at, ValidationIssue.id,
    )):
        issues[issue.document_id].append(issue)
    completed = set(session.scalars(select(AuditEvent.document_id).where(
        AuditEvent.document_id.in_(ids), AuditEvent.event_type == COMPLETED_EVENT,
    )))

    failures = defaultdict(list)
    statuses, active_codes, additional = Counter(), Counter(), Counter()
    additional_peers, csv_rows = [], []
    planted_detected = unchanged = 0
    for record in originals:
        fixture = record["fixture_id"]
        document = fixture_documents.get(fixture)
        if document is None:
            failures["missing_documents"].append(fixture)
            continue
        statuses[document.status.value] += 1
        if document.id not in completed or document.status not in (DocumentStatus.VALIDATED, DocumentStatus.NEEDS_REVIEW):
            failures["unprocessed_documents"].append(fixture)
        if document.status == DocumentStatus.EXTRACTED:
            failures["still_extracted"].append(fixture)

        invoice = invoices.get(document.id)
        snapshot = snapshots[record["sha256"]]
        if invoice is None or snapshot.outcome != "extracted" or not preserves_candidate(
            invoice, lines[invoice.id], ExtractionPayload.model_validate(snapshot.payload),
        ):
            failures["missing_or_changed_extraction"].append(fixture)
        else:
            unchanged += 1

        active = [issue for issue in issues[document.id] if issue.resolved_at is None]
        review_required = any(issue.severity in REVIEW_SEVERITIES for issue in active)
        if review_required != (document.status == DocumentStatus.NEEDS_REVIEW):
            failures["incorrect_review_routing"].append(fixture)
        for code in sorted(expected.get(fixture, set())):
            matching = [issue for issue in active if issue.issue_code == code and issue.severity in REVIEW_SEVERITIES]
            if code == DUPLICATE_CODE:
                expected_peer_ids = {fixture_documents[peer].id for peer in peers[fixture] if peer in fixture_documents}
                related = {peer for issue in matching for peer in issue.related_document_ids}
                if related - expected_peer_ids:
                    additional_peers.append({"fixture_id": fixture,
                                             "related_document_ids": sorted(map(str, related - expected_peer_ids))})
                detected = len(expected_peer_ids) == len(peers[fixture]) and expected_peer_ids <= related
            else:
                detected = bool(matching)
            if detected:
                planted_detected += 1
            else:
                failures["missing_planted_findings"].append({"fixture_id": fixture, "issue_code": code})
        for issue in issues[document.id]:
            kind = "planted" if issue.issue_code in expected.get(fixture, set()) else "additional"
            if issue.resolved_at is None:
                active_codes[issue.issue_code] += 1
                if kind == "additional":
                    additional[issue.issue_code] += 1
            details = IssueDetails.model_validate(issue).model_dump(mode="json")
            details["related_document_ids"] = "|".join(details["related_document_ids"])
            csv_rows.append(dict(details, fixture_id=fixture, case_category=record["case_category"],
                                 status=document.status.value, finding_kind=kind))

    duplicate_names = {Path(row["relative_filename"]).name for row in records if row["case_category"] == EXACT}
    extra_documents = session.execute(select(Document.id, Document.sha256).where(or_(
        Document.sha256.in_(hashes), Document.original_filename.in_(duplicate_names),
    )))
    seen_hashes = set()
    for doc_id, digest in extra_documents:
        if doc_id not in ids or digest in seen_hashes:
            failures["extra_exact_duplicate_documents"].append(str(doc_id))
        seen_hashes.add(digest)

    approvals = session.scalar(select(func.count()).select_from(ApprovalDecision))
    if approvals:
        failures["approval_decisions_present"].append(approvals)
    other_extracted = session.scalar(select(func.count()).select_from(Document).where(
        Document.status == DocumentStatus.EXTRACTED, Document.id.not_in(ids),
    ))
    if baseline is not None:
        before = baseline["extraction_digests"]
        after = extraction_digests(session, hashes)
        for digest in sorted(set(hashes) | before.keys()):
            if digest not in before or digest not in after or before[digest] != after[digest]:
                failures["extraction_baseline_mismatches"].append(digest)
    return {
        "passed": not failures, "database": expected_db, "manifest_records": len(records),
        "unique_expected_documents": len(originals), "documents_found": len(documents),
        "documents_with_validation_event": len(completed), "exact_file_copies_excluded": len(records) - len(originals),
        "statuses": dict(statuses), "other_extracted_documents": other_extracted,
        "expected_planted_findings": sum(map(len, expected.values())), "planted_findings_detected": planted_detected,
        "business_duplicate_variants": sum("BUSINESS_DUPLICATE" in row["expected_validation_issue_codes"] for row in originals),
        "active_issue_counts": dict(active_codes), "additional_active_issue_counts": dict(additional),
        "additional_duplicate_links": additional_peers, "candidates_matching_original_extraction": unchanged,
        "extraction_baseline_compared": baseline is not None, "approval_decisions": approvals,
        "failures": dict(failures),
    }, csv_rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Day 05 using the synthetic manifest and a read-only database snapshot.")
    parser.add_argument("--input-dir", required=True, type=Path)
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    baseline_options = parser.add_mutually_exclusive_group()
    baseline_options.add_argument("--capture-baseline", action="store_true", help="Fingerprint extraction attempts before validation")
    baseline_options.add_argument("--baseline", type=Path, help="Compare extraction attempts with a pre-validation fingerprint")
    args = parser.parse_args()
    try:
        records = [json.loads(line) for line in (args.input_dir / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()]
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
        if baseline is not None and baseline["database"] != args.expected_db:
            raise ValueError("Extraction baseline belongs to a different database")
        with get_engine().connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection, Session(connection) as session:
            if args.capture_baseline:
                hashes = [row["sha256"] for row in unique_records(records)]
                snapshots = read_snapshots(connection, args.expected_db, hashes)
                if not hashes or any(digest not in snapshots or snapshots[digest].outcome != "extracted" for digest in hashes):
                    raise ValueError("All manifest documents need a completed extraction before capturing a baseline")
                baseline = {"database": args.expected_db, "extraction_digests": extraction_digests(session, hashes)}
            else:
                summary, rows = verify(session, records, args.expected_db, baseline)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        if args.capture_baseline:
            path = args.output_dir / "extraction_baseline.json"
            path.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"Wrote {path}")
            return
        (args.output_dir / "validation_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        write_csv(args.output_dir / "validation_issues.csv", rows, fields=CSV_FIELDS)
    except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError) as error:
        message = str(error) if type(error) is ValueError else f"{type(error).__name__} while reading data or writing reports"
        parser.exit(1, f"Verification failed: {message}\n")
    print(json.dumps(summary, indent=2))
    if not summary["passed"]:
        parser.exit(1, "Reports written. One or more verification checks failed.\n")


if __name__ == "__main__":
    main()
