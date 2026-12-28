import json
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import notification_routes, notification_service, portal_routes
from app.config import Settings
from app.models import AuditEvent, DocumentStatus, ExtractionAttempt, Notification, NotificationState, NotificationType
from scripts.verify_notifications import verify
from tests.test_business_validation import new_candidate, post_validation, validation_engine
from tests.test_document_ingestion import TEST_DB, URL, assert_error, client, storage_root, test_engine, upload
from tests.test_invoice_extraction import sample_pdf
from tests.test_review_workflow import decide, submit, workflow_engine

NOTIFICATIONS = "/api/v1/notifications"


@pytest.fixture
def notification_engine(workflow_engine, monkeypatch):
    monkeypatch.setattr(notification_routes, "get_engine", lambda: workflow_engine)
    monkeypatch.setattr(portal_routes, "get_engine", lambda: workflow_engine)
    monkeypatch.setenv("NOTIFICATION_RETRY_DELAY_SECONDS", "0")
    return workflow_engine


def run_action(client, action, **params):
    response = client.post(f"{NOTIFICATIONS}/{action}", params=params, headers={"X-Automation-Execution-Id": "day08-test"})
    assert response.status_code == 200, response.text
    return response.json()


def generate_review(client, engine, invoice_number="REVIEW-1"):
    doc_id, _ = new_candidate(engine, invoice_number=invoice_number, total_amount=Decimal("12.00"))
    assert post_validation(client, doc_id)["status"] == "NEEDS_REVIEW"
    return doc_id


@pytest.mark.parametrize("reject_data", [False, True])
def test_smtp_quit_disconnect_preserves_the_data_result(monkeypatch, reject_data):
    class Mailpit:
        closed = False

        def send_message(self, message, *, from_addr, to_addrs):
            assert message["Message-ID"] == f"<{notification_service.message_id(claim.id)}>"
            if reject_data:
                raise smtplib.SMTPDataError(451, b"try again")

        def quit(self):
            raise smtplib.SMTPServerDisconnected("closed after DATA")

        def close(self):
            self.closed = True

    mailpit = Mailpit()
    claim = notification_service.DeliveryClaim(uuid4(), uuid4(), uuid4(), NotificationType.REVIEW_REQUIRED,
                                                "review@example.invalid")
    monkeypatch.setattr(notification_service.smtplib, "SMTP", lambda *args, **kwargs: mailpit)
    if reject_data:
        with pytest.raises(smtplib.SMTPDataError):
            notification_service.send_mail(claim, 1)
    else:
        notification_service.send_mail(claim, 1)
    assert mailpit.closed


def test_notification_workflow_is_separate_and_calls_bounded_local_apis():
    directory = Path(__file__).resolve().parents[1] / "workflows"
    workflow = json.loads((directory / "invoice_notifications.json").read_text(encoding="utf-8"))
    nodes = {node["name"]: node for node in workflow["nodes"]}
    assert workflow["active"] is False
    assert nodes["Invoice Notifications Webhook"]["parameters"]["path"] == "invoice-notifications"
    assert nodes["Every Minute"]["type"].endswith(".scheduleTrigger")
    assert nodes["Run Manually"]["type"].endswith(".manualTrigger")
    urls = {node["parameters"]["url"] for node in nodes.values() if node["type"].endswith(".httpRequest")}
    assert urls == {"http://api:8000/api/v1/notifications/materialize?limit=100", "http://api:8000/api/v1/notifications/dispatch?limit=25"}
    assert (directory / "invoice_automation.json").exists()


def test_materialization_filters_unchanged_reviews_and_persists_expected_recipients(client, notification_engine, monkeypatch):
    review = generate_review(client, notification_engine)
    assert post_validation(client, review, revalidate=True)["status"] == "NEEDS_REVIEW"
    for outcome in ("APPROVED", "REJECTED"):
        doc_id, _ = new_candidate(notification_engine, invoice_number=outcome)
        assert post_validation(client, doc_id)["status"] == "VALIDATED"
        assert submit(client, doc_id).status_code == 200
        assert decide(client, doc_id, outcome).status_code == 200
    assert run_action(client, "materialize") == {"created": 5}
    assert run_action(client, "materialize") == {"created": 0}
    pending = client.get(NOTIFICATIONS, params={"state": "PENDING", "limit": 100}).json()["items"]
    assert len(pending) == len({row["source_event_id"] for row in pending}) == 5
    assert {row["recipient"] for row in pending} == {"review@example.invalid", "finance@example.invalid", "approvals@example.invalid"}
    filtered = client.get(NOTIFICATIONS, params={"notification_type": "REVIEW_REQUIRED", "document_id": str(review),
                                                "recipient": "review@example.invalid"}).json()["items"]
    assert len(filtered) == 1 and filtered[0]["retry_count"] == 0
    assert_error(client.post(f"{NOTIFICATIONS}/dispatch", params={"limit": 26}), 422, "INVALID_REQUEST")
    assert_error(client.get(NOTIFICATIONS, params={"limit": 101}), 422, "INVALID_REQUEST")

    sent = []
    monkeypatch.setattr(notification_service, "send_mail", lambda claim, timeout: sent.append(claim))
    assert run_action(client, "dispatch")["sent"] == 5
    assert run_action(client, "dispatch")["attempted"] == 0
    inbox = {notification_service.message_id(claim.id): [
        {"To": [{"Address": claim.recipient}], "Subject": notification_service.MAIL[claim.notification_type][1]},
    ] for claim in sent}
    with Session(notification_engine) as session:
        report = verify(session, TEST_DB, inbox, Settings().notification_max_attempts)
    assert report["passed"], report
    for messages in inbox.values():
        messages.append(messages[0])
    with Session(notification_engine) as session:
        assert len(verify(session, TEST_DB, inbox, 3)["integrity_failures"]["duplicate_mailpit_message"]) == 5


def test_materialization_reads_committed_events_and_only_terminal_extraction_failures(client, notification_engine):
    waiting, _ = new_candidate(notification_engine, status=DocumentStatus.FAILED, invoice_number="TRANSIENT")
    permanent, _ = new_candidate(notification_engine, status=DocumentStatus.FAILED, invoice_number="PERMANENT")
    with Session(notification_engine) as session, session.begin():
        for document_id, code in ((waiting, "OCR_TIMEOUT"), (permanent, "SOURCE_UNAVAILABLE")):
            latest = session.scalar(select(ExtractionAttempt).where(ExtractionAttempt.document_id == document_id))
            latest.execution_metadata = {"error_code": code}
            session.add(AuditEvent(document_id=document_id, event_type="EXTRACTION_FAILED", actor="local-extraction",
                                   event_metadata={"extraction_attempt_id": str(latest.id), "error_code": code}))
        session.flush()
        assert run_action(client, "materialize") == {"created": 0}
    assert run_action(client, "materialize") == {"created": 1}
    row, = client.get(NOTIFICATIONS).json()["items"]
    assert row["notification_type"] == "PROCESSING_FAILED" and row["document_id"] == str(permanent)


def test_failed_delivery_is_safe_and_retries_with_audited_attempts(client, notification_engine, monkeypatch):
    generate_review(client, notification_engine)
    run_action(client, "materialize")
    attempts = []

    def deliver(claim, timeout):
        attempts.append(claim.id)
        if len(attempts) == 1:
            raise TimeoutError("internal SMTP response contents")

    monkeypatch.setattr(notification_service, "send_mail", deliver)
    assert run_action(client, "dispatch")["retry"] == 1
    waiting, = client.get(NOTIFICATIONS, params={"state": "RETRY"}).json()["items"]
    assert waiting["last_error_code"] == "SMTP_TIMEOUT" and waiting["attempt_count"] == 1
    assert "internal SMTP" not in str(waiting)
    assert run_action(client, "dispatch")["sent"] == 1 and len(set(attempts)) == 1
    delivered, = client.get(NOTIFICATIONS, params={"state": "SENT"}).json()["items"]
    assert delivered["sent_at"] and delivered["retry_count"] == 1 and delivered["last_error_code"] is None
    with Session(notification_engine) as session:
        events = list(session.scalars(select(AuditEvent).where(AuditEvent.actor == notification_service.ACTOR)))
    assert {event.event_type for event in events} == {notification_service.DELIVERED, notification_service.DELIVERY_FAILED}
    assert all(event.event_metadata["automation_execution_id"] == "day08-test" for event in events)


def test_retry_budget_terminates_and_expired_claim_fences_old_worker(client, notification_engine, monkeypatch):
    monkeypatch.setenv("NOTIFICATION_MAX_ATTEMPTS", "2")
    generate_review(client, notification_engine)
    run_action(client, "materialize")
    claim = notification_service.claim_due(notification_engine, Settings(), set())
    with notification_engine.begin() as connection:
        connection.execute(update(Notification).values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert notification_service.recover_expired(notification_engine, Settings(), "recovery", 5) == 1
    assert notification_service.complete_delivery(notification_engine, claim, None, Settings(), "old-worker") is None

    def unavailable(*args):
        raise OSError("private network detail")

    monkeypatch.setattr(notification_service, "send_mail", unavailable)
    assert run_action(client, "dispatch")["failed"] == 1
    assert run_action(client, "dispatch")["attempted"] == 0
    row, = client.get(NOTIFICATIONS).json()["items"]
    assert row["state"] == "FAILED" and row["attempt_count"] == 2 and row["next_attempt_at"] is None


def test_concurrent_materialization_and_dispatch_do_not_duplicate_messages(client, notification_engine, monkeypatch):
    for index in range(6):
        generate_review(client, notification_engine, f"CONCURRENT-{index}")
    gate = Barrier(2, timeout=8)

    def materializer(_):
        gate.wait()
        return run_action(client, "materialize")["created"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(materializer, range(2))) == 6
    sent = []
    monkeypatch.setattr(notification_service, "send_mail", lambda claim, timeout: sent.append(claim.id))

    def dispatcher(_):
        gate.wait()
        return run_action(client, "dispatch")["sent"]

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(dispatcher, range(2))) == 6
    assert len(sent) == len(set(sent)) == 6
    with Session(notification_engine) as session:
        assert session.scalar(select(func.count()).select_from(Notification).where(Notification.state == NotificationState.SENT)) == 6


def test_portal_reads_live_overview_search_audit_and_pdf_preview(client, notification_engine):
    doc_id = upload(client, sample_pdf(), "sample-preview.pdf").json()["document_id"]
    assert client.post(f"{URL}/{doc_id}/extract").status_code == 200
    post_validation(client, doc_id)
    assert client.get("/api/v1/overview").json() == {
        "total_documents": 1, "status_counts": {"NEEDS_REVIEW": 1}, "successful_extractions": 1,
    }
    assert client.get(URL, params={"q": "cedar", "status": "NEEDS_REVIEW"}).json()["items"][0]["document_id"] == doc_id
    assert client.get(URL, params={"q": "%"}).json()["items"] == []
    preview = client.get(f"{URL}/{doc_id}/preview", params={"page": 1})
    assert preview.status_code == 200 and preview.headers["x-document-pages"] == "1"
    with Image.open(BytesIO(preview.content)) as image:
        assert image.format == "PNG" and max(image.size) <= 1200
    assert_error(client.get(f"{URL}/{doc_id}/preview?page=99"), 404, "PREVIEW_PAGE_NOT_FOUND")
    event, = client.get("/api/v1/audit/events", params={"document_id": doc_id, "actor": "validation",
                                                       "event_type": "VALIDATION_REQUIRES_REVIEW"}).json()["items"]
    assert event["previous_status"] == "EXTRACTED" and event["new_status"] == "NEEDS_REVIEW"
    assert "metadata" not in event
