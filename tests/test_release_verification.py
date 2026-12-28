from types import SimpleNamespace
from decimal import Decimal

import httpx
from sqlalchemy import func, select, update

from app.models import Document, DocumentStatus
from scripts import verify_release
from tests.test_business_validation import new_candidate, post_validation, validation_engine
from tests.test_document_ingestion import TEST_DB, client, storage_root, test_engine


def test_release_refuses_an_unexpected_database_but_reports_other_service_checks(test_engine, monkeypatch):
    def respond(request):
        if request.url.path in ("/_stcore/health", "/readyz"):
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(verify_release, "get_engine", lambda: test_engine)
    options = SimpleNamespace(expected_db="other_database", api_url="http://api", n8n_url="http://n8n",
                              mailpit_url="http://mailpit", streamlit_url="http://streamlit")
    result = verify_release.verify_release(options, transport=httpx.MockTransport(respond))
    assert result["passed"] is False
    assert result["checks"]["database"] == {"status": "failed", "database": TEST_DB, "read_only": True}
    assert result["checks"]["api_readiness"]["status"] == "passed"
    assert all(result["checks"][name]["status"] == "not_verified" for name in verify_release.DB_CHECKS)
    with test_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(Document)) == 0


def test_release_validates_persisted_findings_against_routing(client, validation_engine):
    document_id, _ = new_candidate(validation_engine, total_amount=Decimal("99.99"))
    assert post_validation(client, document_id)["status"] == "NEEDS_REVIEW"
    with validation_engine.connect() as connection:
        result = verify_release.validation_check(connection)
        assert result["status"] == "passed" and result["documents_validated"] == 1
    with validation_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == document_id).values(status=DocumentStatus.VALIDATED))
        result = verify_release.validation_check(connection)
        assert result["status"] == "failed"
        assert result["failures"]["ready_without_clean_validation"] == 1
