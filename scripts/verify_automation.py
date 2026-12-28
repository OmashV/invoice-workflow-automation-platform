import argparse
import json
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR
from app.config import Settings
from app.db import get_engine
from app.document_storage import DocumentStorage
from app.invoice_normalization import normalize_name
from app.models import ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt, ValidationIssue
from scripts.demo_automation import DemoFixture, demo_fixtures
from scripts.generate_fixtures import generate_fixtures
from scripts.verify_review_workflow import capture_baseline, check_database, verify as verify_review


def benchmark_hashes(input_dir: Path | None) -> set[str]:
    if input_dir is not None:
        lines = (input_dir / "ground_truth.jsonl").read_text(encoding="utf-8").splitlines()
        return {json.loads(line)["sha256"] for line in lines}
    with TemporaryDirectory(prefix="invoice-day07-benchmark-") as path:
        generate_fixtures(Path(path))
        return benchmark_hashes(Path(path))


def verify(session: Session, storage: DocumentStorage, expected_db: str, originals: set[str], examples: list[DemoFixture],
           baseline: dict | None = None) -> dict:
    review = verify_review(session, storage, expected_db, baseline)
    failures = defaultdict(list, review["integrity_failures"])
    hashes = originals | {example.sha256 for example in examples}
    documents = {doc.sha256: doc for doc in session.scalars(select(Document).where(Document.sha256.in_(hashes)))}
    attempts, events = defaultdict(list), defaultdict(set)
    for attempt in session.scalars(select(ExtractionAttempt).join(Document).where(Document.sha256.in_(hashes))):
        attempts[attempt.document_id].append(attempt)
    for event in session.scalars(select(AuditEvent).where(AuditEvent.actor == AUTOMATION_ACTOR)):
        if event.event_type in {"INVOICE_APPROVED", "INVOICE_REJECTED"}:
            failures["automatic_decisions"].append(str(event.document_id))
        if event.event_metadata.get("automation_execution_id"):
            events[event.document_id].add(event.event_type)
    for event in session.scalars(select(AuditEvent).where(AuditEvent.event_type.in_(("INVOICE_APPROVED", "INVOICE_REJECTED")),
                                                          AuditEvent.actor != AUTOMATION_ACTOR)):
        if event.event_metadata.get("automation_execution_id"):
            failures["automatic_decisions"].append(str(event.document_id))
    for decision in session.scalars(select(ApprovalDecision)):
        if normalize_name(decision.actor) == AUTOMATION_ACTOR:
            failures["automatic_decisions"].append(str(decision.document_id))

    def successful(doc: Document) -> list[ExtractionAttempt]:
        return [attempt for attempt in attempts[doc.id] if attempt.completed_at is not None
                and isinstance(attempt.structured_output, dict) and not attempt.execution_metadata.get("error_code")]

    for digest in sorted(originals):
        doc = documents.get(digest)
        if doc is None:
            failures["missing_original_documents"].append(digest)
        elif len(attempts[doc.id]) != 1 or len(successful(doc)) != 1:
            failures["original_extraction_history_changed"].append(str(doc.id))

    results = []
    for example in examples:
        doc = documents.get(example.sha256)
        if doc is None:
            failures["missing_demo_documents"].append(example.filename)
            continue
        if doc.status != example.final_status:
            failures["incorrect_demo_routing"].append(str(doc.id))
        if len(successful(doc)) != 1:
            failures["demo_successful_attempt_count"].append(str(doc.id))
        required = {"EXTRACTION_STARTED", "EXTRACTION_COMPLETED", "VALIDATION_COMPLETED"}
        if example.final_status == DocumentStatus.PENDING_APPROVAL:
            required.add("APPROVAL_REQUESTED")
            request = session.get(ApprovalRequest, doc.id)
            if request is None or request.submitter != AUTOMATION_ACTOR:
                failures["missing_automated_submission"].append(str(doc.id))
        else:
            required.add("VALIDATION_REQUIRES_REVIEW")
            total_issue = session.scalar(select(ValidationIssue.id).where(
                ValidationIssue.document_id == doc.id, ValidationIssue.issue_code == "TOTAL_MISMATCH",
                ValidationIssue.resolved_at.is_(None),
            ).limit(1))
            if total_issue is None or session.get(ApprovalRequest, doc.id) is not None:
                failures["incorrect_demo_review_issues"].append(str(doc.id))
        missing = required - events[doc.id]
        if missing:
            failures["missing_automation_events"].append({"document_id": str(doc.id), "events": sorted(missing)})
        results.append({"document_id": str(doc.id), "filename": example.filename, "status": doc.status.value,
                        "extraction_attempts": len(attempts[doc.id]), "successful_attempts": len(successful(doc))})

    return {"passed": not failures, "database": expected_db, "status_counts": review["status_counts"],
            "approval_decision_counts": review["approval_decision_counts"], "original_documents_expected": len(originals),
            "original_documents_found": len(originals & documents.keys()), "baseline_compared": baseline is not None,
            "demo_documents": results, "integrity_failures": dict(failures)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Day 07 synthetic automation in a read-only database snapshot.")
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--input-dir", type=Path, help="Use the original benchmark manifest instead of regenerating it")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--baseline", type=Path, help="Compare extraction history and storage references with this snapshot")
    options.add_argument("--capture-baseline", type=Path, help="Capture the benchmark before triggering the automation demo")
    args = parser.parse_args()
    try:
        originals = benchmark_hashes(args.input_dir)
        if len(originals) != 46:
            raise ValueError("The original benchmark manifest must contain 46 distinct document hashes")
        baseline = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline else None
        with get_engine().connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection, Session(connection) as session:
            check_database(session, args.expected_db)
            if args.capture_baseline:
                documents = list(session.scalars(select(Document).where(Document.sha256.in_(originals))))
                if len(documents) != len(originals):
                    raise ValueError("The entire benchmark must be present before capturing a baseline")
                baseline = capture_baseline(session, args.expected_db, documents)
                with args.capture_baseline.open("x", encoding="utf-8") as output:
                    output.write(json.dumps(baseline, indent=2) + "\n")
                print(f"Wrote {args.capture_baseline}")
                return
            report = verify(session, DocumentStorage(Settings().document_storage_root), args.expected_db,
                            originals, demo_fixtures(), baseline)
    except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Automation verification failed ({message}).\n")
    print(json.dumps(report, indent=2))
    if not report["passed"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
