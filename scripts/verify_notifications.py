import argparse
import json
from collections import Counter, defaultdict

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import get_engine
from app.models import AuditEvent, Notification, NotificationState
from app.notification_service import ACTOR, DELIVERED, DELIVERY_FAILED, EVENT_TYPES, MAIL, message_id
from scripts.demo_notifications import DEMO_TYPES
from scripts.notification_inbox import matches_message, read_inbox
from scripts.verify_review_workflow import check_database


def verify(session: Session, expected_db: str, inbox: dict[str, list[dict]], max_attempts: int,
           *, require_demo_types: bool = True) -> dict:
    check_database(session, expected_db)
    now = session.scalar(select(func.clock_timestamp()))
    rows = session.execute(select(Notification, AuditEvent).outerjoin(AuditEvent, AuditEvent.id == Notification.source_event_id))
    history = defaultdict(list)
    for event in session.scalars(select(AuditEvent).where(AuditEvent.event_type.in_((DELIVERED, DELIVERY_FAILED)))):
        history[event.event_metadata.get("notification_id")].append(event)
    states, sent_types = Counter(), Counter()
    failures = defaultdict(list)
    sources, expected_messages, known_notifications = set(), set(), set()
    for row, source in rows:
        identifier = str(row.id)
        expected_messages.add(message_id(row.id))
        known_notifications.add(identifier)
        states[row.state.value] += 1
        if row.source_event_id in sources:
            failures["duplicate_notification_identity"].append(identifier)
        sources.add(row.source_event_id)
        if source is None or source.document_id != row.document_id or EVENT_TYPES.get(source.event_type) != row.notification_type:
            failures["invalid_source_event"].append(identifier)
        recipient, subject = MAIL[row.notification_type]
        if row.recipient != recipient:
            failures["invalid_recipient"].append(identifier)
        deliveries = [event for event in history[identifier] if event.event_type == DELIVERED]
        failed_deliveries = [event for event in history[identifier] if event.event_type == DELIVERY_FAILED]
        if any(event.document_id != row.document_id or event.actor != ACTOR
               or event.event_metadata.get("notification_type") != row.notification_type for event in history[identifier]):
            failures["invalid_delivery_audit"].append(identifier)
        messages = inbox.get(message_id(row.id), [])
        if len(messages) > 1:
            failures["duplicate_mailpit_message"].append(identifier)

        if row.state == NotificationState.SENT:
            sent_types[row.notification_type.value] += 1
            if (len(deliveries) != 1 or row.sent_at is None or row.last_attempt_at is None
                    or row.attempt_count < 1 or row.sent_at < row.last_attempt_at
                    or deliveries[0].event_metadata.get("attempt_count") != row.attempt_count
                    or len(failed_deliveries) < row.attempt_count - 1):
                failures["incomplete_delivery_record"].append(identifier)
            if len(messages) != 1 or not matches_message(messages[0], recipient, subject):
                failures["missing_or_invalid_mailpit_message"].append(identifier)
        elif deliveries or messages:
            failures["delivery_outbox_mismatch"].append(identifier)

        if row.state == NotificationState.PENDING and (row.attempt_count != 0 or row.next_attempt_at is None):
            failures["invalid_pending_state"].append(identifier)
        if row.state == NotificationState.SENDING and (
            row.claim_token is None or row.lease_expires_at is None or row.lease_expires_at <= now or row.last_attempt_at is None
        ):
            failures["invalid_or_expired_claim"].append(identifier)
        if row.state == NotificationState.RETRY and (
            row.next_attempt_at is None or not row.last_error_code or not failed_deliveries or not 0 < row.attempt_count < max_attempts
        ):
            failures["invalid_retry_state"].append(identifier)
        if row.state == NotificationState.FAILED and (
            row.next_attempt_at is not None or not row.last_error_code or not failed_deliveries or row.attempt_count < 1
        ):
            failures["invalid_failed_state"].append(identifier)

    if unknown := set(inbox) - expected_messages:
        failures["untracked_mailpit_messages"].extend(sorted(unknown))
    if orphan_events := set(history) - known_notifications:
        failures["untracked_delivery_audit"].extend(sorted(str(item) for item in orphan_events))
    if require_demo_types and (missing := DEMO_TYPES - set(sent_types)):
        failures["missing_sent_demo_types"].extend(sorted(missing))
    return {"passed": not failures, "database": expected_db, "notification_counts": dict(states),
            "sent_by_type": dict(sent_types), "mailpit_notification_messages": sum(map(len, inbox.values())),
            "integrity_failures": dict(failures)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only check of the PostgreSQL notification outbox and Mailpit inbox.")
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--mailpit-url", required=True)
    args = parser.parse_args()
    try:
        with httpx.Client(timeout=httpx.Timeout(20, connect=5), trust_env=False) as client:
            inbox = read_inbox(client, args.mailpit_url)
        with get_engine().connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as connection, Session(connection) as session:
            result = verify(session, args.expected_db, inbox, Settings().notification_max_attempts)
    except (SQLAlchemyError, httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Notification verification failed ({message}).\n")
    print(json.dumps(result, indent=2))
    if not result["passed"]:
        parser.exit(1, "Notification integrity failures were found.\n")


if __name__ == "__main__":
    main()
