import argparse
import json
from dataclasses import dataclass
from hashlib import sha256
from random import Random
from time import monotonic, sleep

import httpx

from app.automation_context import AUTOMATION_ACTOR
from app.automation_service import AutomationStatus
from app.models import DocumentStatus
from app.review_schemas import ApprovalHistory
from scripts.generate_fixtures import make_invoice
from scripts.invoice_layouts import LAYOUTS, render_digital
from scripts.process_documents import select_document_ids
from scripts.vendor_master import load_vendors


@dataclass(frozen=True)
class DemoFixture:
    filename: str
    content: bytes
    final_status: DocumentStatus

    @property
    def sha256(self) -> str:
        return sha256(self.content).hexdigest()


def demo_fixtures() -> list[DemoFixture]:
    vendor = load_vendors()[0]
    examples = []
    for index, (label, invalid, final_status) in enumerate((
        ("VALID", None, DocumentStatus.PENDING_APPROVAL),
        ("TOTAL-MISMATCH", "INCORRECT_PRINTED_TOTAL", DocumentStatus.NEEDS_REVIEW),
    ), start=1):
        invoice = make_invoice(index + 60, vendor, invalid, Random(7030 + index))
        number = f"DAY07-N8N-DEMO-{label}-001"
        invoice["expected_invoice_fields"].update(invoice_number=number, normalized_invoice_number=number.casefold())
        invoice["template_id"] = next(iter(LAYOUTS))
        examples.append(DemoFixture(f"{number.lower()}.pdf", render_digital(invoice), final_status))
    return examples


def approval_snapshot(client: httpx.Client, documents_url: str) -> dict[str, ApprovalHistory]:
    snapshot = {}
    for status in (DocumentStatus.APPROVED, DocumentStatus.REJECTED):
        for document_id in select_document_ids(client, documents_url, status.value):
            response = client.get(f"{documents_url}/{document_id}/approvals")
            response.raise_for_status()
            snapshot[document_id] = ApprovalHistory.model_validate(response.json())
    return snapshot


def observe_statuses(client: httpx.Client, api_url: str, documents: dict[str, DemoFixture],
                     timeout: float) -> tuple[dict[str, AutomationStatus], dict[str, list[str]]]:
    deadline = monotonic() + timeout
    observed = {document_id: [] for document_id in documents}
    latest = {}
    while monotonic() < deadline:
        for document_id in documents:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            try:
                response = client.get(f"{api_url}/api/v1/automation/documents/{document_id}", timeout=min(5, remaining))
                if response.status_code in (502, 503, 504):
                    continue
                response.raise_for_status()
            except httpx.TransportError:
                continue
            status = AutomationStatus.model_validate(response.json())
            latest[document_id] = status
            if not observed[document_id] or observed[document_id][-1] != status.status.value:
                observed[document_id].append(status.status.value)
            if status.status in (DocumentStatus.APPROVED, DocumentStatus.REJECTED, DocumentStatus.DUPLICATE):
                raise ValueError(f"Demo document {document_id} is already {status.status.value}. Its terminal state was preserved.")
        if all(document_id in latest and latest[document_id].status == fixture.final_status
               for document_id, fixture in documents.items()):
            break
        sleep(min(1, max(0, deadline - monotonic())))
    return latest, observed


def run_demo(client: httpx.Client, api_url: str, n8n_url: str, timeout: float) -> dict:
    api_url = api_url.rstrip("/")
    documents_url = f"{api_url}/api/v1/documents"
    before = approval_snapshot(client, documents_url)
    documents = {}
    uploaded_statuses = {}
    for fixture in demo_fixtures():
        response = client.post(documents_url, files={"file": (fixture.filename, fixture.content, "application/pdf")})
        response.raise_for_status()
        row = response.json()
        if row["sha256"] != fixture.sha256:
            raise ValueError("Uploaded demo file hash did not match")
        documents[row["document_id"]] = fixture
        uploaded_statuses[row["document_id"]] = row["status"]
    response = client.post(f"{n8n_url.rstrip('/')}/webhook/invoice-automation", json={"document_ids": list(documents)})
    response.raise_for_status()
    receipt = response.json()
    if receipt.get("accepted") is not True or not receipt.get("execution_id"):
        raise ValueError("The published n8n webhook did not return an execution receipt")
    latest, observed = observe_statuses(client, api_url, documents, timeout)

    preserved = True
    for document_id, previous in before.items():
        response = client.get(f"{documents_url}/{document_id}/approvals")
        response.raise_for_status()
        if ApprovalHistory.model_validate(response.json()) != previous:
            preserved = False
    rows = []
    for document_id, fixture in documents.items():
        status = latest.get(document_id)
        events = [event.model_dump(mode="json") for event in reversed(status.events)] if status else []
        final = status.status.value if status else None
        required = {"EXTRACTION_COMPLETED", "VALIDATION_COMPLETED"}
        if fixture.final_status == DocumentStatus.PENDING_APPROVAL:
            required.add("APPROVAL_REQUESTED")
        rows.append({"document_id": document_id, "fixture": fixture.filename, "initial_status": uploaded_statuses[document_id],
                     "observed_statuses": observed[document_id], "expected_status": fixture.final_status.value,
                     "final_status": final, "automation_events": events,
                     "passed": final == fixture.final_status and required <= {event["event_type"] for event in events}})
    passed = preserved and all(row["passed"] for row in rows)
    return {"outcome": "verified" if passed else "incomplete", "webhook_execution_id": str(receipt["execution_id"]),
            "automation_actor": AUTOMATION_ACTOR, "previous_approval_decisions": len(before),
            "previous_approval_decisions_preserved": preserved, "documents": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload two deterministic synthetic invoices and verify published n8n processing.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--n8n-url", required=True)
    parser.add_argument("--confirm-synthetic-demo", required=True, action="store_true")
    parser.add_argument("--timeout", type=float, default=240, help="Maximum seconds to poll the two invoices")
    args = parser.parse_args()
    if not 0 < args.timeout <= 900:
        parser.error("--timeout must be greater than 0 and at most 900 seconds")
    try:
        with httpx.Client(timeout=httpx.Timeout(20, connect=5), trust_env=False) as client:
            report = run_demo(client, args.api_url, args.n8n_url, args.timeout)
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"Demo stopped on HTTP {error.response.status_code}. Check the API and published n8n webhook.\n")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Demo stopped ({type(error).__name__}). Check API responses and execution history.\n")
    print(json.dumps(report, indent=2))
    if report["outcome"] != "verified":
        parser.exit(1, "The automation demo did not reach the expected states. Inspect the recorded n8n execution.\n")


if __name__ == "__main__":
    main()
