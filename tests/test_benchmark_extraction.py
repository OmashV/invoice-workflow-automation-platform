from decimal import Decimal
from time import perf_counter

import pytest
from PIL import Image

from app import ocr
from app.config import Settings
from app.extraction_schemas import PARSER_VERSION
from app.optimized_extraction import CANDIDATE_VERSION, cell_value, net_agrees
from scripts import benchmark_extraction as benchmark
from scripts.evaluate_extraction import Snapshot, evaluate
from tests.test_business_validation import new_candidate, validation_engine
from tests.test_document_ingestion import TEST_DB, test_engine
from tests.test_extraction_evaluation import record
from tests.test_invoice_extraction import sample_pdf


def test_f1_and_recommendation_require_held_out_improvement_and_header_integrity():
    assert benchmark.f1(.5, 1) == pytest.approx(2 / 3)
    assert benchmark.f1(0, 0) == 0 and benchmark.f1(None, 0) is None
    successful = {"delta_line_f1": 0.05, "delta_technical_success_rate": 0.0, "document_type": "all"}
    comparison = [successful | {"split": split} for split in ("all", "evaluation")]
    fields = [{"document_type": "all", "split": "evaluation", "correct_present": 9, "correctly_absent": 1}]
    assert benchmark.recommendation(comparison, fields, fields, True, True) == "recommend_candidate_for_review"
    assert benchmark.recommendation(comparison, fields, [fields[0] | {"correct_present": 8}], True, True) == "retain_baseline"
    assert benchmark.recommendation(comparison, fields, fields, True, False) == "retain_baseline"
    comparison[1]["delta_line_f1"] = 0
    assert benchmark.recommendation(comparison, fields, fields, True, True) == "retain_baseline"


def test_benchmark_metrics_keep_day04_exact_position_matching():
    original = record("a", "one", "evaluation")
    original["expected_line_items"] += [{"description": "Second", "quantity": "1", "unit_price": "20.00"}]
    payload = {"header": {"total_amount": "80.10", "currency": "LKR"}, "parser_version": CANDIDATE_VERSION,
               "line_items": [{"description": "Second", "quantity": "1", "unit_price": "20"},
                              {"description": "A line", "quantity": "1", "unit_price": "100"}]}
    groups = benchmark.enriched_groups(evaluate([original], {"a": Snapshot("extracted", payload, 9)}))
    assert groups[0]["line_precision"] == groups[0]["line_recall"] == groups[0]["line_f1"] == 0
    assert groups[0]["expected_present_accuracy"] == 1 and groups[0]["processing_median_ms"] == 9


def test_cell_consensus_requires_two_matching_visual_readings(monkeypatch):
    settings = Settings(postgres_db="test", postgres_user="test", postgres_password="test")
    tokens = iter(("1,200.50", "1200.50", "3.00", "8.00"))

    def read(*args, **kwargs):
        assert kwargs["numeric_only"] is True
        return [[ocr.Word(next(tokens), 0, 0, 3, 4, 90)]]

    monkeypatch.setattr(ocr, "ocr_lines", read)
    with Image.new("L", (30, 20), "white") as image:
        assert cell_value(image, (0, 0, 30, 20), settings, perf_counter() + 5) == "1,200.50"
        assert cell_value(image, (0, 0, 30, 20), settings, perf_counter() + 5) is None
    assert net_agrees({"quantity": Decimal("2.75"), "unit_price": Decimal("666.62"), "net_line_amount": Decimal("1833.21")})
    assert not net_agrees({"quantity": None, "unit_price": Decimal("666.62"), "net_line_amount": Decimal("1833.21")})


def test_native_candidate_preserves_printed_inconsistent_total_and_baseline(tmp_path):
    path = tmp_path / "invoice.pdf"
    path.write_bytes(sample_pdf())
    settings = Settings(postgres_db="test", postgres_user="test", postgres_password="test")
    old = benchmark.run_extraction(path, "application/pdf", settings, candidate=False)
    new = benchmark.run_extraction(path, "application/pdf", settings, candidate=True)
    assert old.outcome == new.outcome == "extracted"
    assert old.payload["parser_version"] == PARSER_VERSION == "1.0.0"
    assert new.payload["parser_version"] == CANDIDATE_VERSION
    assert old.payload["header"] == new.payload["header"] and new.payload["header"]["total_amount"] == "99.99"
    assert old.payload["line_items"] == new.payload["line_items"]


def test_candidate_work_keeps_original_persisted_attempts_read_only(test_engine, monkeypatch, tmp_path):
    monkeypatch.setattr(benchmark, "get_engine", lambda: test_engine)
    _, digest = new_candidate(test_engine)
    before, attempts, _ = benchmark.database_baseline(TEST_DB, [digest])
    path = tmp_path / "candidate.pdf"
    path.write_bytes(sample_pdf())
    assert benchmark.run_extraction(path, "application/pdf", Settings(), candidate=True).outcome == "extracted"
    after, after_attempts, _ = benchmark.database_baseline(TEST_DB, [digest])
    assert after == before and attempts and after_attempts == attempts
