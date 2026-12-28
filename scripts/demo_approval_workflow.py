import argparse
import json
from hashlib import sha256
from random import Random

import httpx

from app.models import DocumentStatus
from app.review_schemas import ApprovalHistory
from scripts.fixture_data import DIGITAL
from scripts.generate_fixtures import SEED, make_records
from scripts.invoice_layouts import render_digital

SUBMITTER = "Demo Finance - Avery Example"
APPROVER = "Demo Approver - Rowan Example"
OUTCOMES = ("APPROVED", "REJECTED")
PREFIX = "Synthetic approval demonstration"
PAGE_SIZE = 100


def known_invoice_hashes() -> set[str]:
    # The demo selects original digital fixtures by their bytes, including when filenames were changed on upload.
    return {sha256(render_digital(row)).hexdigest() for row in make_records(Random(SEED))
            if row["case_category"] == DIGITAL}


def list_documents(client: httpx.Client, url: str) -> dict[str, dict]:
    documents = {}
    offset = 0
    while True:
        response = client.get(url, params={"limit": PAGE_SIZE, "offset": offset})
        response.raise_for_status()
        rows = response.json()["items"]
        documents.update((row["document_id"], row) for row in rows)
        if len(rows) < PAGE_SIZE:
            return documents
        offset += len(rows)


def read_history(client: httpx.Client, path: str) -> ApprovalHistory:
    response = client.get(f"{path}/approvals")
    response.raise_for_status()
    return ApprovalHistory.model_validate(response.json())


def demo_report(histories: list[ApprovalHistory], *, reused: bool) -> dict:
    complete = {history.submission.demo_slot for history in histories if history.submission} == set(OUTCOMES)
    rows = []
    for history in histories:
        submission = history.submission
        decision = history.decisions[0] if len(history.decisions) == 1 else None
        complete = complete and bool(
            submission and submission.submitter == SUBMITTER and decision and decision.decision == history.status
            and decision.decision == submission.demo_slot and decision.actor == APPROVER
            and (decision.comments or "").startswith(PREFIX),
        )
        rows.append({"document_id": str(history.document_id), "designated_outcome": submission.demo_slot if submission else None,
                     "status": history.status.value})
    return {"demo": PREFIX, "complete": complete, "reused": reused, "documents": rows}


def run_demo(client: httpx.Client, api_url: str) -> dict:
    url = f"{api_url.rstrip('/')}/api/v1/documents"
    documents = list_documents(client, url)
    histories = {doc_id: read_history(client, f"{url}/{doc_id}") for doc_id in documents}
    existing = [history for history in histories.values() if history.submission and history.submission.demo_slot]
    if existing:
        return demo_report(existing, reused=True)
    fixture_hashes = known_invoice_hashes()
    eligible = [doc_id for doc_id, doc in documents.items()
                if doc["sha256"] in fixture_hashes and histories[doc_id].status == DocumentStatus.VALIDATED
                and histories[doc_id].submission is None and not histories[doc_id].decisions]
    if len(eligible) < len(OUTCOMES):
        raise ValueError("At least two validated original digital synthetic fixtures are required")

    selected = list(zip(OUTCOMES, eligible))
    for outcome, doc_id in selected:
        response = client.post(f"{url}/{doc_id}/submit-for-approval", json={"submitter": SUBMITTER, "demo_slot": outcome})
        response.raise_for_status()
        history = ApprovalHistory.model_validate(response.json())
        if (str(history.document_id) != doc_id or history.status != DocumentStatus.PENDING_APPROVAL
                or history.submission is None or history.submission.demo_slot != outcome):
            raise ValueError("The API did not confirm the expected pending submission")

    for outcome, doc_id in selected:
        response = client.post(f"{url}/{doc_id}/decision", json={
            "approver": APPROVER, "decision": outcome, "comment": f"{PREFIX} - {outcome.lower()} for the demo only.",
        })
        response.raise_for_status()
    return demo_report([read_history(client, f"{url}/{doc_id}") for _, doc_id in selected], reused=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Demonstrate approval and rejection for two known synthetic invoice files.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--confirm-synthetic-demo", action="store_true", required=True)
    args = parser.parse_args()
    try:
        with httpx.Client(timeout=httpx.Timeout(30, connect=5), trust_env=False) as client:
            report = run_demo(client, args.api_url)
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"Demo stopped after HTTP {error.response.status_code}. Rerun to inspect existing demo submissions.\n")
    except (ValueError, KeyError, TypeError, httpx.HTTPError, httpx.InvalidURL):
        parser.exit(1, "Demo stopped. Check the API URL, fixture versions, and available validated synthetic invoices.\n")
    print(json.dumps(report, indent=2))
    if not report["complete"]:
        parser.exit(1, "Existing demo submissions are incomplete or differ from the expected decisions. No additional invoices were selected.\n")


if __name__ == "__main__":
    main()
