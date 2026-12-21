from uuid import UUID

import httpx

from scripts import process_documents
from scripts.evaluate_extraction import Snapshot, evaluate


def record(digest, fixture_id, split, *, category="valid_digital_pdf", source=None):
    return {
        "sha256": digest, "fixture_id": fixture_id, "dataset_split": split, "document_type": "digital_pdf",
        "case_category": category, "source_fixture_id": source,
        "expected_invoice_fields": {"invoice_number": None, "currency": "LKR", "total_amount": "80.10"},
        "correct_total_amount": "100.00",
        "expected_line_items": [{"description": " A   line ", "quantity": "1.00", "unit_price": "100.00"}],
    }


def test_evaluation_counts_missing_documents_original_totals_and_hash_duplicates():
    original = record("a", "one", "evaluation")
    copy = record("a", "copy", "evaluation", category="exact_duplicate", source="one")
    variant = record("b", "two", "development", category="business_duplicate", source="one")
    payload = {
        "header": {"currency": "lkr", "total_amount": "80.100"}, "parser_version": "test",
        "line_items": [{"description": "a line", "quantity": "1", "unit_price": "100"}],
    }
    summary, fields, rows, lines = evaluate([copy, original, variant], {"a": Snapshot("extracted", payload, 12)})
    assert summary["excluded_exact_duplicates"] == 1
    assert summary["split_counts"] == {"development": 1, "evaluation": 1}
    assert [row["outcome"] for row in rows] == ["extracted", "missing_document"]
    assert len(lines) == 2
    total = summary["groups"][0]
    assert total["technical_success_rate"] == 0.5 and total["expected_present_accuracy"] == 0.5
    assert total["missing_documents"] == 1 and total["line_recall"] == 0.5 and total["line_precision"] == 1
    invoice_number = next(item for item in fields if item["field"] == "invoice_number")
    assert invoice_number["correctly_absent"] == 1 and invoice_number["expected_absent"] == 2


def test_batch_collects_all_pages_before_any_updates(monkeypatch):
    monkeypatch.setattr(process_documents, "PAGE_SIZE", 2)
    ids = [str(UUID(int=index)) for index in range(1, 4)]
    remaining = ids.copy()
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET":
            offset = int(request.url.params["offset"])
            return httpx.Response(200, json={"items": [{"document_id": value} for value in remaining[offset:offset + 2]]})
        remaining.remove(request.url.path.split("/")[-2])
        return httpx.Response(200, json={"status": "EXTRACTED", "duration_ms": 34, "extraction_method": "ocr"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        report = process_documents.run_batch(client, "http://localhost", "RECEIVED")
    assert calls == ["GET", "GET", "POST", "POST", "POST"]
    assert report["selected"] == report["extracted"] == report["attempted"] == 3
    assert report["total_processing_ms"] == 102 and not remaining
