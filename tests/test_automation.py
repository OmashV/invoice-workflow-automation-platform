import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import automation_routes, extraction_service
from app.automation_context import AUTOMATION_ACTOR, EXECUTION_HEADER
from app.automation_service import ACTION_FAILED, RECOVERED, RECOVERED_CODE
from app.config import Settings
from app.document_errors import DocumentError
from app.extraction_schemas import ExtractionPayload
from app.models import ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt
from app.workflow_lock import try_extraction_lease
from scripts.demo_automation import demo_fixtures
from tests.test_business_validation import new_candidate, post_validation, validation_engine
from tests.test_document_ingestion import URL, assert_error, client, storage_root, test_engine, upload
from tests.test_invoice_extraction import TEXT, sample_pdf
from tests.test_postgres_schema import document_values
from tests.test_review_workflow import workflow_engine

WORK = "/api/v1/automation/work"
STATUS = "/api/v1/automation/documents"
HEADERS = {EXECUTION_HEADER: "n8n-test-1"}


@pytest.fixture
def automation_engine(workflow_engine, monkeypatch):
    monkeypatch.setattr(automation_routes, "get_engine", lambda: workflow_engine)
    monkeypatch.setenv("AUTOMATION_RETRY_DELAY_SECONDS", "0")
    return workflow_engine


def post_work(client, ids=None, *, headers=HEADERS):
    response = client.post(WORK, headers=headers, json={} if ids is None else {"document_ids": list(map(str, ids))})
    assert response.status_code == 200, response.text
    return response.json()


def create_document(engine, status, error_codes=(), *, age=120):
    time = datetime.now(timezone.utc) - timedelta(seconds=age)
    with Session(engine) as session, session.begin():
        doc = Document(**document_values(), status=status, created_at=time, updated_at=time)
        session.add(doc)
        session.flush()
        for index, code in enumerate(error_codes):
            timestamp = time + timedelta(seconds=index)
            session.add(ExtractionAttempt(document_id=doc.id, method="unavailable", started_at=timestamp, created_at=timestamp,
                                          completed_at=timestamp if code else None,
                                          execution_metadata={"error_code": code} if code else {}))
        return doc.id


def register(client, content, filename="work.pdf") -> str:
    response = upload(client, content, filename)
    assert response.status_code == 201, response.text
    return response.json()["document_id"]


def test_workflow_has_real_triggers_and_no_final_decision_node():
    path = Path(__file__).resolve().parents[1] / "workflows/invoice_automation.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    nodes = {node["name"]: node for node in workflow["nodes"]}
    assert nodes["Every Minute"]["parameters"]["rule"]["interval"] == [{"field": "minutes", "minutesInterval": 1}]
    assert nodes["Invoice Automation Webhook"]["parameters"]["path"] == "invoice-automation"
    assert nodes["Invoice Automation Webhook"]["parameters"]["httpMethod"] == "POST"
    assert nodes["Run Manually"]["type"].endswith(".manualTrigger")
    assert nodes["Process Documents Sequentially"]["parameters"]["batchSize"] == 1
    http = [node["parameters"]["url"] for node in nodes.values() if node["type"].endswith(".httpRequest")]
    assert all("http://api:8000/" in url and "/decision" not in url for url in http)
    assert any("/submit-for-approval" in url for url in http)
    assert not any(node["type"].endswith(".code") for node in nodes.values())
    assert workflow["active"] is False
    assert [fixture.sha256 for fixture in demo_fixtures()] == [fixture.sha256 for fixture in demo_fixtures()]


def test_bounded_selection_uses_live_status_and_omits_terminal_documents(client, automation_engine, monkeypatch):
    received = create_document(automation_engine, DocumentStatus.RECEIVED, age=1000)
    extracted, _ = new_candidate(automation_engine, invoice_number="EXTRACTED-1")
    validated, _ = new_candidate(automation_engine, invoice_number="VALIDATED-1")
    post_validation(client, validated)
    excluded = [create_document(automation_engine, status) for status in (
        DocumentStatus.NEEDS_REVIEW, DocumentStatus.PENDING_APPROVAL, DocumentStatus.APPROVED,
        DocumentStatus.REJECTED, DocumentStatus.DUPLICATE, DocumentStatus.PROCESSING,
    )]
    monkeypatch.setenv("AUTOMATION_BATCH_SIZE", "2")
    batch = post_work(client)["items"]
    assert len(batch) == 2 and batch[0]["document_id"] == str(received)
    only_valid = post_work(client, [validated, *excluded])["items"]
    assert [(row["document_id"], row["action"]) for row in only_valid] == [(str(validated), "submit")]
    assert post_work(client, [extracted])["items"][0]["action"] == "validate"
    assert post_work(client, []) == {"items": [], "recovered": 0}
    assert_error(client.post(WORK, json={}), 422, "INVALID_REQUEST")


def test_retry_eligibility_budget_cooldown_and_manual_override(client, automation_engine, monkeypatch):
    monkeypatch.setenv("AUTOMATION_RETRY_DELAY_SECONDS", "60")
    potential = create_document(automation_engine, DocumentStatus.FAILED, ["OCR_TIMEOUT", "EXTRACTION_PERSISTENCE_ERROR"])
    permanent = create_document(automation_engine, DocumentStatus.FAILED, ["SOURCE_UNAVAILABLE"])
    spent = create_document(automation_engine, DocumentStatus.FAILED, ["OCR_TIMEOUT"] * 3)
    recent = create_document(automation_engine, DocumentStatus.FAILED, ["OCR_ERROR"], age=5)
    batch = post_work(client)["items"]
    assert [(row["document_id"], row["action"]) for row in batch] == [(str(potential), "retry_extraction")]
    for doc_id in (permanent, spent, recent):
        assert_error(client.post(f"{URL}/{doc_id}/extract?retry=true", headers=HEADERS), 409, "AUTOMATION_RETRY_NOT_ELIGIBLE")
    assert_error(client.post(f"{URL}/{potential}/extract?retry=true", headers=HEADERS), 503, "SOURCE_UNAVAILABLE")
    assert post_work(client)["items"] == []
    with Session(automation_engine) as session:
        retries = list(session.scalars(select(AuditEvent).where(AuditEvent.event_type == "EXTRACTION_RETRIED")))
        assert len(retries) == 1 and retries[0].actor == AUTOMATION_ACTOR
        assert retries[0].event_metadata["previous_error_code"] == "EXTRACTION_PERSISTENCE_ERROR"
        assert retries[0].event_metadata["automation_execution_id"] == HEADERS[EXECUTION_HEADER]
    # A human can still explicitly retry an extraction excluded by the automation policy.
    assert_error(client.post(f"{URL}/{permanent}/extract?retry=true"), 503, "SOURCE_UNAVAILABLE")


def test_workflow_records_permanent_and_transient_failures_per_current_revision(client, automation_engine):
    doc_id, _ = new_candidate(automation_engine)
    item = post_work(client)["items"][0]
    path = f"{STATUS}/{doc_id}/failed-action"
    report = {"expected_status": item["status"], "revision": item["revision"], "http_status": 503, "error_code": "DATABASE_UNAVAILABLE"}
    for number in range(3):
        headers = {EXECUTION_HEADER: f"run-{number}"}
        assert client.post(path, headers=headers, json=report).json()["recorded"] is True
        assert client.post(path, headers=headers, json=report).json()["recorded"] is False
    assert post_work(client)["items"] == []
    post_validation(client, doc_id)
    item = post_work(client)["items"][0]
    assert item["action"] == "submit"
    stale = client.post(path, headers=HEADERS, json=report)
    assert stale.json() == {"recorded": False}
    report = {"expected_status": "VALIDATED", "revision": item["revision"], "http_status": 409,
              "error_code": "APPROVAL_VALIDATION_FAILED"}
    assert client.post(path, headers=HEADERS, json=report).json() == {"recorded": True}
    assert post_work(client)["items"] == []
    post_validation(client, doc_id, revalidate=True)
    assert post_work(client)["items"][0]["action"] == "submit"


def test_extraction_recovery_is_atomic_and_fences_a_previous_attempt(client, automation_engine):
    stale = create_document(automation_engine, DocumentStatus.PROCESSING, [None], age=7200)
    fresh = create_document(automation_engine, DocumentStatus.PROCESSING, [None], age=5)
    with Session(automation_engine) as session:
        doc = session.get(Document, stale)
        old = extraction_service.latest_attempt(session, stale)
        claim = extraction_service.Claim(stale, old.id, doc.mime_type, doc.storage_key, doc.file_size_bytes, doc.sha256, "old-run")
    gate = Barrier(2, timeout=10)

    def recover(number):
        gate.wait()
        return post_work(client, headers={EXECUTION_HEADER: f"recovery-{number}"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(page["recovered"] for page in executor.map(recover, range(2))) == 1
    assert client.get(f"{STATUS}/{fresh}").json()["status"] == "PROCESSING"
    assert client.get(f"{STATUS}/{stale}").json()["action"] == "retry_extraction"
    with automation_engine.begin() as lease:
        assert try_extraction_lease(lease, stale)
        replacement = extraction_service.claim_document(stale, True, Settings(), "replacement")
        assert replacement.attempt_id != claim.attempt_id
        with pytest.raises(DocumentError, match="The document extraction state changed") as error:
            extraction_service.finish_attempt(claim, ExtractionPayload(), "old worker output", 100, None)
        assert error.value.code == "EXTRACTION_CLAIM_LOST"
    with Session(automation_engine) as session:
        retired = session.get(ExtractionAttempt, claim.attempt_id)
        assert retired.completed_at is not None and retired.raw_text is None
        assert retired.execution_metadata["error_code"] == RECOVERED_CODE
        assert session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.event_type == RECOVERED)) == 1


def test_live_old_worker_keeps_lease_and_second_execution_cannot_extract(client, automation_engine, monkeypatch):
    doc_id = register(client, sample_pdf())
    entered, release = Event(), Event()
    extract = extraction_service.extract_pages

    def pause(*args):
        entered.set()
        if not release.wait(12):
            raise RuntimeError("Test timed out")
        return extract(*args)

    monkeypatch.setattr(extraction_service, "extract_pages", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(client.post, f"{URL}/{doc_id}/extract", headers=HEADERS)
        try:
            assert entered.wait(10)
            old = datetime.now(timezone.utc) - timedelta(hours=2)
            with automation_engine.begin() as connection:
                connection.execute(update(Document).where(Document.id == UUID(doc_id)).values(updated_at=old))
                connection.execute(update(ExtractionAttempt).where(ExtractionAttempt.document_id == UUID(doc_id)).values(started_at=old))
            assert post_work(client)["recovered"] == 0
            assert_error(client.post(f"{URL}/{doc_id}/extract", headers={EXECUTION_HEADER: "overlap"}), 409, "EXTRACTION_IN_PROGRESS")
        finally:
            release.set()
        assert pending.result(timeout=10).json() == {"document_id": doc_id, "status": "EXTRACTED"}
    with Session(automation_engine) as session:
        assert session.scalar(select(func.count()).select_from(ExtractionAttempt)) == 1


def test_automated_stages_audit_actor_and_never_make_a_decision(client, automation_engine):
    valid = register(client, sample_pdf(TEXT.replace("99.99", "22.05")), "valid.pdf")
    invalid = register(client, sample_pdf(TEXT.replace("CS-478", "CS-INVALID")), "invalid.pdf")
    for doc_id in (valid, invalid):
        extraction = client.post(f"{URL}/{doc_id}/extract", headers=HEADERS)
        assert extraction.json() == {"document_id": doc_id, "status": "EXTRACTED"}
        validation = client.post(f"{URL}/{doc_id}/validate", headers=HEADERS)
        assert validation.json() == {"document_id": doc_id, "status": "VALIDATED" if doc_id == valid else "NEEDS_REVIEW"}
    assert post_work(client)["items"][0]["document_id"] == valid
    payload = {"submitter": "overridden by execution context"}
    gate = Barrier(2, timeout=10)

    def submit(number):
        gate.wait()
        return client.post(f"{URL}/{valid}/submit-for-approval", headers={EXECUTION_HEADER: f"submission-{number}"}, json=payload)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(submit, range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert next(response for response in responses if response.status_code == 200).json() == {
        "document_id": valid, "status": "PENDING_APPROVAL",
    }
    assert post_work(client)["items"] == []
    for who, headers in (("simulated human", HEADERS), (AUTOMATION_ACTOR.upper(), {})):
        for decision in ("APPROVED", "REJECTED"):
            assert_error(client.post(f"{URL}/{valid}/decision", headers=headers, json={
                "approver": who, "decision": decision, "comment": "Do not act automatically",
            }), 409, "AUTOMATION_DECISION_FORBIDDEN")
    events = client.get(f"{STATUS}/{invalid}").json()["events"]
    assert {event["event_type"] for event in events} == {
        "EXTRACTION_STARTED", "EXTRACTION_COMPLETED", "VALIDATION_COMPLETED", "VALIDATION_REQUIRES_REVIEW",
    }
    assert all(event["execution_id"] == HEADERS[EXECUTION_HEADER] for event in events)
    with Session(automation_engine) as session:
        assert session.scalar(select(ApprovalRequest.submitter)) == AUTOMATION_ACTOR
        assert session.scalar(select(func.count()).select_from(ApprovalDecision)) == 0
        assert session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.event_type == ACTION_FAILED)) == 0
