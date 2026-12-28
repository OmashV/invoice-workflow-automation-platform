import argparse
import json
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR
from app.automation_service import AUDITED_STAGES
from app.config import Settings
from app.db import get_engine
from app.document_storage import DocumentStorage
from app.invoice_normalization import normalize_name
from app.models import ApprovalDecision, AuditEvent, Base, Document, DocumentStatus, ExtractionAttempt, ValidationIssue
from app.validation_rules import REVIEW_SEVERITIES
from app.validation_service import COMPLETED_EVENT, DUPLICATE_CODE
from app.workflow_audit import INVOICE_APPROVED, INVOICE_REJECTED
from scripts.notification_inbox import read_inbox
from scripts.verify_analytics import compare, independent_report
from scripts.verify_notifications import verify as verify_notifications
from scripts.verify_review_workflow import verify as verify_review
from scripts.verify_storage import verify_storage

PASSED, FAILED, NOT_VERIFIED = "passed", "failed", "not_verified"
FILTERS = dict.fromkeys(("date_from", "date_to", "vendor_id", "status"))
DB_CHECKS = ("migrations", "document_storage", "exact_duplicates", "extraction", "business_validation",
             "review_and_approval", "automation", "notification_delivery", "analytics")
CHECK_ERRORS = (httpx.HTTPError, httpx.InvalidURL, SQLAlchemyError, OSError, RuntimeError, ValueError,
                KeyError, TypeError, AttributeError, CommandError)


def check(status: str, **details) -> dict:
    return {"status": status, **details}


def checked(operation) -> dict:
    try:
        return operation()
    except CHECK_ERRORS as error:
        return check(FAILED, error=type(error).__name__)


def migration_check(connection) -> dict:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    heads = sorted(ScriptDirectory.from_config(config).get_heads())
    context = MigrationContext.configure(connection, opts={"compare_server_default": True})
    current = sorted(context.get_current_heads())
    differences = len(compare_metadata(context, Base.metadata)) if current == heads else None
    return check(PASSED if current == heads and differences == 0 else FAILED,
                 current=current, expected=heads, schema_differences=differences)


def exact_duplicate_check(connection) -> dict:
    uniques = inspect(connection).get_unique_constraints("documents")
    constraint = any(item["name"] == "uq_documents_sha256" and item["column_names"] == ["sha256"] for item in uniques)
    duplicate_hashes = select(Document.sha256).group_by(Document.sha256).having(func.count() > 1).subquery()
    repeated = connection.scalar(select(func.count()).select_from(duplicate_hashes))
    event_counts = connection.execute(select(AuditEvent.document_id, AuditEvent.event_type, func.count()).where(
        AuditEvent.event_type.in_(("DOCUMENT_RECEIVED", "DOCUMENT_DUPLICATE_UPLOAD")),
    ).group_by(AuditEvent.document_id, AuditEvent.event_type))
    received, duplicate_uploads = {}, {}
    for document_id, event, count in event_counts:
        (received if event == "DOCUMENT_RECEIVED" else duplicate_uploads)[document_id] = count
    intake_mismatches = sum(received.get(doc_id) != 1 for doc_id in connection.scalars(select(Document.id)))
    return check(PASSED if constraint and not repeated and not intake_mismatches else FAILED,
                 unique_hash_constraint=constraint, duplicate_hash_groups=repeated, mismatched_receipts=intake_mismatches,
                 duplicate_upload_events=sum(duplicate_uploads.values()), originals_reused=len(duplicate_uploads))


def workflow_checks(connection, settings: Settings, expected_db: str) -> dict:
    with Session(connection) as session:
        review = verify_review(session, DocumentStorage(settings.document_storage_root), expected_db)
        failures = review["integrity_failures"]
        extraction_keys = {"missing_audited_extraction_attempt", "candidate_in_unextracted_status", "missing_original_extraction",
                           "correction_audit_chain", "candidate_differs_from_extraction_or_audit", "invalid_extraction_or_correction_payload"}
        extraction_failures = {key: len(ids) for key, ids in failures.items() if key in extraction_keys}
        review_failures = {key: len(ids) for key, ids in failures.items() if key not in extraction_keys}
        open_attempts = Counter(session.scalars(select(ExtractionAttempt.document_id).where(ExtractionAttempt.completed_at.is_(None))))
        processing = set(session.scalars(select(Document.id).where(Document.status == DocumentStatus.PROCESSING)))
        claim_mismatches = len(set(open_attempts) ^ processing) + sum(count > 1 for count in open_attempts.values())
        extraction_status = FAILED if extraction_failures or claim_mismatches else (
            PASSED if review["extraction_attempts_checked"] else NOT_VERIFIED
        )
        review_evidence = any(review["status_counts"].get(status) for status in (
            "NEEDS_REVIEW", "PENDING_APPROVAL", "APPROVED", "REJECTED", "DUPLICATE",
        ))
        return {
            "extraction": check(extraction_status, attempts=review["extraction_attempts_checked"],
                                open_attempts=sum(open_attempts.values()), claim_mismatches=claim_mismatches,
                                failures=extraction_failures),
            "review_and_approval": check(FAILED if review_failures else PASSED if review_evidence else NOT_VERIFIED,
                                         statuses=review["status_counts"], decisions=review["approval_decision_counts"],
                                         failures=review_failures),
        }


def validation_check(connection) -> dict:
    active = defaultdict(list)
    for row in connection.execute(select(ValidationIssue.__table__).where(ValidationIssue.resolved_at.is_(None))):
        active[row.document_id].append(row)
    latest = dict(connection.execute(select(
        AuditEvent.document_id, AuditEvent.event_metadata,
    ).where(AuditEvent.event_type == COMPLETED_EVENT).distinct(AuditEvent.document_id).order_by(
        AuditEvent.document_id, AuditEvent.created_at.desc(), AuditEvent.id.desc(),
    )).all())
    mismatches = Counter()
    documents = dict(connection.execute(select(Document.id, Document.status)).all())
    ready = {DocumentStatus.VALIDATED, DocumentStatus.PENDING_APPROVAL, DocumentStatus.APPROVED, DocumentStatus.REJECTED}
    for document_id, status in documents.items():
        findings = active[document_id]
        blocked = any(issue.severity in REVIEW_SEVERITIES for issue in findings)
        evidence = latest.get(document_id, {})
        if status in ready:
            if blocked or evidence.get("outcome") != DocumentStatus.VALIDATED:
                mismatches["ready_without_clean_validation"] += 1
        if status == DocumentStatus.NEEDS_REVIEW and (not blocked or evidence.get("outcome") != status):
            mismatches["review_without_open_finding"] += 1
        if status in {DocumentStatus.NEEDS_REVIEW, DocumentStatus.VALIDATED} and (
                evidence.get("issue_count") != len(findings)
                or evidence.get("issue_codes") != sorted({issue.issue_code for issue in findings})):
            mismatches["validation_audit_differs_from_findings"] += 1
        keys = {(issue.issue_code, issue.affected_field) for issue in findings}
        if len(keys) != len(findings) or any(
            issue.issue_code == DUPLICATE_CODE and (not issue.related_document_ids or any(
                peer not in documents or peer == document_id for peer in issue.related_document_ids
            )) for issue in findings
        ):
            mismatches["invalid_active_finding"] += 1
    return check(FAILED if mismatches else PASSED if latest else NOT_VERIFIED,
                 documents_validated=len(latest), open_findings=sum(map(len, active.values())), failures=dict(mismatches))


def automation_check(connection) -> dict:
    final_events = (INVOICE_APPROVED, INVOICE_REJECTED)
    events = connection.execute(select(AuditEvent.event_type, AuditEvent.actor, AuditEvent.event_metadata).where(
        AuditEvent.event_type.in_(AUDITED_STAGES.union(final_events)),
    ))
    executions, counts, invalid = set(), Counter(), Counter()
    for event, actor, metadata in events:
        execution_id = metadata.get("automation_execution_id")
        automated = normalize_name(actor) == AUTOMATION_ACTOR
        if event in final_events and (automated or execution_id):
            invalid["automated_final_decision_events"] += 1
        elif automated and not execution_id:
            invalid["missing_execution_attribution"] += 1
        elif automated and execution_id:
            executions.add(execution_id)
            counts[event] += 1
    decisions = connection.scalars(select(ApprovalDecision.actor))
    automatic_decisions = sum(normalize_name(actor) == AUTOMATION_ACTOR for actor in decisions)
    if automatic_decisions:
        invalid["automated_final_decisions"] = automatic_decisions
    stages_observed = any(counts[stage] for stage in ("EXTRACTION_COMPLETED", COMPLETED_EVENT, "APPROVAL_REQUESTED"))
    return check(FAILED if invalid else PASSED if stages_observed else NOT_VERIFIED, executions=len(executions),
                 stage_events=dict(counts), failures=dict(invalid))


def read_json(client: httpx.Client, base_url: str, path: str) -> dict:
    response = client.get(base_url.rstrip("/") + path)
    response.raise_for_status()
    return response.json()


def health(client: httpx.Client, base_url: str, path: str) -> dict:
    response = client.get(base_url.rstrip("/") + path)
    if response.status_code != 200:
        return check(FAILED, http_status=response.status_code)
    # API and n8n use a JSON status, while Streamlit returns plain text.
    ready = response.json().get("status") == "ok" if path != "/_stcore/health" else response.text.strip() == "ok"
    return check(PASSED if ready else FAILED, http_status=response.status_code)


def notification_check(connection, settings: Settings, options, client: httpx.Client) -> dict:
    inbox = read_inbox(client, options.mailpit_url)
    with Session(connection) as session:
        result = verify_notifications(session, options.expected_db, inbox, settings.notification_max_attempts,
                                      require_demo_types=False)
    status = FAILED if not result["passed"] else PASSED if result["sent_by_type"] else NOT_VERIFIED
    return check(status, outbox=result["notification_counts"], sent_by_type=result["sent_by_type"],
                 mailpit_messages=result["mailpit_notification_messages"],
                 failures={key: len(items) for key, items in result["integrity_failures"].items()})


def analytics_check(connection, settings: Settings, options, client: httpx.Client) -> dict:
    expected = independent_report(connection, options.expected_db, FILTERS, settings.validation_monetary_tolerance)
    differences = compare(expected, read_json(client, options.api_url, "/api/v1/analytics/summary"))
    affected_sections = {path.split(".")[1] for path in differences if "." in path}
    return check(FAILED if differences else PASSED, documents=expected["documents"]["total"],
                 reconciled_sections=0 if "report" in differences else len(expected.keys() - affected_sections),
                 mismatched_fields=differences)


def database_checks(options, client: httpx.Client, checks: dict) -> None:
    try:
        settings = Settings()
        with get_engine().connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True) as connection:
            actual = connection.scalar(text("SELECT current_database()"))
            readonly = connection.scalar(text("SHOW transaction_read_only")) == "on"
            checks["database"] = check(PASSED if actual == options.expected_db and readonly else FAILED,
                                       database=actual, read_only=readonly)
            if checks["database"]["status"] != PASSED:
                return

            def nested(operation):
                with connection.begin_nested():
                    return operation()

            def storage_check():
                report = verify_storage(connection, DocumentStorage(settings.document_storage_root), options.expected_db)
                public_counts = {key: len(value) if isinstance(value, list) else value for key, value in asdict(report).items()}
                return check(FAILED if not report.ok else PASSED if report.documents_checked else NOT_VERIFIED, **public_counts)

            operations = {
                "migrations": lambda: migration_check(connection),
                "document_storage": storage_check,
                "exact_duplicates": lambda: exact_duplicate_check(connection),
                "business_validation": lambda: validation_check(connection),
                "automation": lambda: automation_check(connection),
                "notification_delivery": lambda: notification_check(connection, settings, options, client),
                "analytics": lambda: analytics_check(connection, settings, options, client),
            }
            for name, operation in operations.items():
                checks[name] = checked(lambda: nested(operation))
            workflow = checked(lambda: nested(lambda: workflow_checks(connection, settings, options.expected_db)))
            for name in ("extraction", "review_and_approval"):
                checks[name] = workflow.get(name, workflow)
    except CHECK_ERRORS as error:
        checks["database"] = check(FAILED, error=type(error).__name__)
    finally:
        for name in DB_CHECKS:
            checks.setdefault(name, check(NOT_VERIFIED, reason="A database prerequisite failed."))


def verify_release(options, *, transport: httpx.BaseTransport | None = None) -> dict:
    checks = {}
    with httpx.Client(timeout=httpx.Timeout(20, connect=4), trust_env=False, transport=transport) as client:
        for name, base_url, path in (
            ("api_liveness", options.api_url, "/health/live"),
            ("api_readiness", options.api_url, "/health"),
            ("n8n_readiness", options.n8n_url, "/healthz/readiness"),
            ("streamlit_health", options.streamlit_url, "/_stcore/health"),
        ):
            checks[name] = checked(lambda: health(client, base_url, path))
        checks["mailpit_health"] = checked(lambda: check(PASSED, http_status=read_mailpit_health(client, options.mailpit_url)))
        database_checks(options, client, checks)
    counts = Counter(result["status"] for result in checks.values())
    return {"verified_at": datetime.now(timezone.utc).isoformat(), "expected_database": options.expected_db,
            "passed": counts[PASSED] == len(checks), "summary": {state: counts[state] for state in (PASSED, FAILED, NOT_VERIFIED)},
            "checks": checks}


def read_mailpit_health(client: httpx.Client, base_url: str) -> int:
    response = client.get(base_url.rstrip("/") + "/readyz")
    response.raise_for_status()
    return response.status_code


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify the local release using read-only database and HTTP operations.")
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--mailpit-url", required=True)
    parser.add_argument("--n8n-url", required=True)
    parser.add_argument("--streamlit-url", default="http://streamlit:8501")
    parser.add_argument("--output", type=Path, default=Path("release_verification.json"))
    options = parser.parse_args()
    report = verify_release(options)
    output = json.dumps(report, indent=2) + "\n"
    try:
        options.output.parent.mkdir(parents=True, exist_ok=True)
        options.output.write_text(output, encoding="utf-8")
    except OSError as error:
        print(output, end="")
        parser.exit(1, f"Could not write the release report ({type(error).__name__}).\n")
    print(output, end="")
    if not report["passed"]:
        parser.exit(1 if report["summary"][FAILED] else 2)


if __name__ == "__main__":
    main()
