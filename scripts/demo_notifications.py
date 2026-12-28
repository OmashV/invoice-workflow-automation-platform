import argparse
import json
from time import monotonic, sleep
from uuid import UUID

import httpx

from app.models import NotificationType
from app.notification_service import MAIL, message_id
from scripts.demo_automation import approval_snapshot
from scripts.notification_inbox import PAGE_SIZE, matches_message, read_inbox

DEMO_TYPES = {
    NotificationType.REVIEW_REQUIRED, NotificationType.APPROVAL_REQUESTED, NotificationType.INVOICE_APPROVED,
    NotificationType.INVOICE_REJECTED,
}


def read_notifications(client: httpx.Client, api_url: str) -> dict[str, dict]:
    url = f"{api_url.rstrip('/')}/api/v1/notifications"
    result = {}
    offset = 0
    while True:
        response = client.get(url, params={"limit": PAGE_SIZE, "offset": offset})
        response.raise_for_status()
        rows = response.json()["items"]
        result.update((row["id"], row) for row in rows)
        if len(rows) < PAGE_SIZE:
            return result
        offset += len(rows)


def trigger(client: httpx.Client, n8n_url: str) -> dict:
    response = client.post(f"{n8n_url.rstrip('/')}/webhook/invoice-notifications", json={})
    response.raise_for_status()
    summary = response.json()
    if not summary.get("execution_id") or summary.get("outcome") not in {"completed", "follow_up"}:
        raise ValueError("The published webhook did not return a notification execution summary.")
    return summary


def verified_deliveries(outbox: dict[str, dict], inbox: dict[str, list[dict]]) -> dict[str, dict]:
    verified = {}
    for notification_id, row in outbox.items():
        kind = row["notification_type"]
        if row["state"] != "SENT" or kind not in DEMO_TYPES:
            continue
        messages = inbox.get(message_id(UUID(notification_id)), [])
        recipient, subject = MAIL[kind]
        if len(messages) == 1 and row["recipient"] == recipient and matches_message(messages[0], recipient, subject):
            verified[kind] = {"notification_id": notification_id, "source_event_id": row["source_event_id"],
                              "document_id": row["document_id"], "recipient": recipient, "state": "SENT",
                              "mailpit_id": messages[0]["ID"]}
    return verified


def run_demo(client: httpx.Client, api_url: str, n8n_url: str, mailpit_url: str, timeout: float) -> dict:
    documents = f"{api_url.rstrip('/')}/api/v1/documents"
    before_decisions = approval_snapshot(client, documents)
    deadline = monotonic() + timeout
    runs = []
    samples = {}
    for _ in range(4):
        if monotonic() >= deadline:
            break
        summary = trigger(client, n8n_url)
        runs.append(summary)
        outbox = read_notifications(client, api_url)
        inbox = read_inbox(client, mailpit_url)
        samples = verified_deliveries(outbox, inbox)
        if set(samples) == DEMO_TYPES:
            break
        if summary["attempted"] == 0 and summary["materialized"] == 0:
            break
        sleep(min(0.5, max(0, deadline - monotonic())))

    repeat_verified = False
    if set(samples) == DEMO_TYPES and monotonic() < deadline:
        runs.append(trigger(client, n8n_url))
        replay_outbox = read_notifications(client, api_url)
        replay_inbox = read_inbox(client, mailpit_url)
        previously_sent = {row["id"]: row for row in outbox.values() if row["state"] == "SENT"}
        repeat_verified = len(replay_outbox) == len({row["source_event_id"] for row in replay_outbox.values()}) and all(
            replay_outbox.get(row_id) == row
            and len(replay_inbox.get(message_id(UUID(row_id)), [])) == len(inbox.get(message_id(UUID(row_id)), [])) == 1
            for row_id, row in previously_sent.items()
        )
        samples = verified_deliveries(replay_outbox, replay_inbox)
    decisions_preserved = approval_snapshot(client, documents) == before_decisions
    return {"passed": set(samples) == DEMO_TYPES and repeat_verified and decisions_preserved, "executions": runs,
            "verified_deliveries": samples, "missing_types": sorted(DEMO_TYPES - set(samples)),
            "repeat_verified": repeat_verified, "approval_decisions_preserved": decisions_preserved,
            "prior_decision_documents": len(before_decisions)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Deliver and verify local synthetic notifications through the published n8n webhook.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--n8n-url", required=True)
    parser.add_argument("--mailpit-url", required=True)
    parser.add_argument("--confirm-synthetic-demo", required=True, action="store_true")
    parser.add_argument("--timeout", type=float, default=120, help="Time budget for starting and replaying bounded webhook batches")
    args = parser.parse_args()
    if not 0 < args.timeout <= 600:
        parser.error("--timeout must be greater than 0 and at most 600 seconds")
    try:
        with httpx.Client(timeout=httpx.Timeout(60, connect=5), trust_env=False) as client:
            result = run_demo(client, args.api_url, args.n8n_url, args.mailpit_url, args.timeout)
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"Notification demo stopped on HTTP {error.response.status_code}. Check the published workflow and inbox.\n")
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"Notification demo stopped ({type(error).__name__}). Check local service responses.\n")
    print(json.dumps(result, indent=2))
    if not result["passed"]:
        parser.exit(1, "The notification demo did not verify all outcomes. Inspect the recorded executions.\n")


if __name__ == "__main__":
    main()
