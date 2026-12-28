from uuid import uuid4

import httpx

from scripts import process_documents
from scripts.validate_documents import run_batch


def test_batch_captures_all_pages_before_validation_and_counts_results(monkeypatch):
    monkeypatch.setattr(process_documents, "PAGE_SIZE", 2)
    ids = [str(uuid4()) for _ in range(3)]
    requests = []

    def handle(request):
        if request.method == "GET":
            offset = int(request.url.params["offset"])
            requests.append(offset)
            assert request.url.params["status"] == "EXTRACTED"
            return httpx.Response(200, json={"items": [{"document_id": doc} for doc in ids[offset:offset + 2]]})
        assert requests[:2] == [0, 2]
        doc_id = request.url.path.split("/")[-2]
        requests.append(doc_id)
        if doc_id == ids[2]:
            return httpx.Response(503, json={"error": {"code": "DATABASE_UNAVAILABLE"}})
        issue = dict(id=str(uuid4()), document_id=doc_id, issue_code="TOTAL_MISMATCH", severity="ERROR",
                     affected_field="total_amount", message="Amounts differ.", created_at="2025-01-01T00:00:00Z",
                     resolved_at=None, related_document_ids=[])
        outcome = "VALIDATED" if doc_id == ids[0] else "NEEDS_REVIEW"
        return httpx.Response(200, json={"document_id": doc_id, "outcome": outcome, "status": outcome,
                                         "validated_at": "2025-01-01T00:00:00Z", "matched_vendor": None,
                                         "issues": [] if doc_id == ids[0] else [issue]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = run_batch(client, "http://testserver", "EXTRACTED")
    assert requests == [0, 2, *ids]
    assert result == {
        "selected": 3, "attempted": 3, "validated": 1, "needs_review": 1, "failed": 1,
        "issue_counts": {"TOTAL_MISMATCH": 1}, "severity_counts": {"ERROR": 1},
        "failure_reasons": {"DATABASE_UNAVAILABLE": 1},
    }
