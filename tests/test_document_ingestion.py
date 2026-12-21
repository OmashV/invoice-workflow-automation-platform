import json
import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfWriter
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError

from app import document_audit, document_ingestion, document_repository, document_routes
from app.db import get_engine
from app.document_storage import DocumentStorage
from app.main import app
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice
from scripts.generate_fixtures import generate_fixtures
from scripts.upload_fixtures import upload_fixtures
from scripts.verify_storage import verify_storage
from tests.test_postgres_schema import TEST_DB, alembic_config

URL = "/api/v1/documents"


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    directory = tmp_path_factory.mktemp("ingestion-fixtures")
    generate_fixtures(directory)
    return directory


@pytest.fixture
def digital_pdf(fixtures):
    return (fixtures / "documents/invoice-001.pdf").read_bytes()


@pytest.fixture
def test_engine(monkeypatch):
    expected_db = os.getenv("INVOICE_TEST_DATABASE")
    if expected_db is None:
        pytest.skip(f"Set INVOICE_TEST_DATABASE={TEST_DB} to run PostgreSQL integration tests")
    if expected_db != TEST_DB:
        pytest.fail(f"INVOICE_TEST_DATABASE must be {TEST_DB!r}")
    monkeypatch.setenv("POSTGRES_DB", expected_db)
    get_engine.cache_clear()
    engine = get_engine()
    schema = f"test_ingestion_{uuid4().hex}"
    try:
        with engine.begin() as connection:
            actual_db = connection.scalar(text("SELECT current_database()"))
            if actual_db != TEST_DB:
                pytest.fail(f"Refusing database writes in {actual_db!r}. Expected {TEST_DB!r}.")
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
            connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
            command.upgrade(alembic_config(connection), "head")
        # Committed transactions on separate connections all use this test's schema.
        isolated = engine.execution_options(schema_translate_map={None: schema})
        monkeypatch.setattr(document_ingestion, "get_engine", lambda: isolated)
        monkeypatch.setattr(document_routes, "get_engine", lambda: isolated)
        try:
            yield isolated
        finally:
            with engine.begin() as connection:
                assert connection.scalar(text("SELECT current_database()")) == TEST_DB
                connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
    finally:
        engine.dispose()
        get_engine.cache_clear()


@pytest.fixture
def storage_root(tmp_path, monkeypatch):
    root = tmp_path / "storage"
    root.mkdir()
    monkeypatch.setenv("DOCUMENT_STORAGE_ROOT", str(root))
    # Give standalone rejection tests valid settings without using a database connection.
    for name in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        if name not in os.environ:
            monkeypatch.setenv(name, "test-settings-placeholder")
    return root


@pytest.fixture
def client(storage_root):
    with TestClient(app) as api:
        yield api


def upload(client, body, name="invoice.pdf", mime="application/octet-stream"):
    return client.post(URL, files={"file": (name, body, mime)})


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert response.json()["error"]["message"]


def audit_rows(engine):
    with engine.connect() as connection:
        return connection.execute(select(AuditEvent.event_type, AuditEvent.event_metadata)).all()


def document_count(engine):
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(Document))


@pytest.mark.parametrize(("number", "extension", "mime"), [
    (1, "pdf", "application/pdf"), (25, "pdf", "application/pdf"), (35, "png", "image/png"),
    (38, "jpeg", "image/jpeg"), (40, "pdf", "application/pdf"),
])
def test_upload_and_download_supported_fixtures(client, test_engine, fixtures, storage_root, number, extension, mime):
    name = f"invoice-{number:03d}.{extension}"
    data = (fixtures / "documents" / name).read_bytes()
    response = upload(client, data, name, "text/plain")
    assert response.status_code == 201, response.text
    metadata = response.json()
    assert metadata.keys() == {
        "document_id", "original_filename", "sha256", "file_size", "content_type", "status", "is_duplicate", "received_at",
    }
    assert metadata["original_filename"] == name
    assert metadata["status"] == "RECEIVED" and metadata["is_duplicate"] is False
    assert metadata["file_size"] == len(data) and metadata["sha256"] == sha256(data).hexdigest()
    assert metadata["content_type"] == mime
    document_id = metadata["document_id"]
    file = client.get(f"{URL}/{document_id}/file")
    assert file.status_code == 200
    assert file.content == data
    assert file.headers["content-type"] == mime
    assert file.headers["content-disposition"] == f'attachment; filename="{name}"'
    assert audit_rows(test_engine) == [("DOCUMENT_RECEIVED", {"original_filename": name})]
    assert not list((storage_root / ".staging").iterdir())


def test_duplicate_preserves_identity_filename_status_and_bytes(client, test_engine, storage_root, digital_pdf):
    original = upload(client, digital_pdf).json()
    with test_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == UUID(original["document_id"])).values(
            status=DocumentStatus.PROCESSING,
        ))
    response = upload(client, digital_pdf, "copy.PDF")
    assert response.status_code == 200
    assert response.json() == dict(original, status="PROCESSING", is_duplicate=True)
    assert document_count(test_engine) == 1
    assert len(list(storage_root.rglob("*.pdf"))) == 1
    assert set(event for event, _ in audit_rows(test_engine)) == {"DOCUMENT_RECEIVED", "DOCUMENT_DUPLICATE_UPLOAD"}
    assert ("DOCUMENT_DUPLICATE_UPLOAD", {"original_filename": "copy.PDF"}) in audit_rows(test_engine)


def test_concurrent_identical_uploads(client, test_engine, storage_root, digital_pdf, monkeypatch):
    original_insert = document_repository.insert_document
    ready = Barrier(2, timeout=10)

    def concurrent_insert(*args, **kwargs):
        ready.wait()
        return original_insert(*args, **kwargs)

    monkeypatch.setattr(document_repository, "insert_document", concurrent_insert)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda name: upload(client, digital_pdf, name), ["first.pdf", "second.pdf"]))
    assert sorted(response.status_code for response in responses) == [200, 201], [res.text for res in responses]
    assert len({response.json()["document_id"] for response in responses}) == 1
    assert document_count(test_engine) == 1
    assert len(list(storage_root.rglob("*.pdf"))) == 1
    assert sorted(event for event, _ in audit_rows(test_engine)) == ["DOCUMENT_DUPLICATE_UPLOAD", "DOCUMENT_RECEIVED"]


@pytest.mark.parametrize(("data", "filename", "status", "code"), [
    (b"hello", "invoice.txt", 415, "UNSUPPORTED_FORMAT"),
    (b"hello", "invoice.pdf", 415, "UNSUPPORTED_FORMAT"),
    (b"", "invoice.pdf", 400, "EMPTY_FILE"),
    (b"%PDF-1.4\n", "invoice.pdf", 422, "INVALID_PDF"),
    (b"\x89PNG\r\n\x1a\n", "invoice.png", 422, "INVALID_IMAGE"),
    (b"\xff\xd8\xff\xe0", "invoice.jpg", 422, "INVALID_IMAGE"),
    (b"%PDF-1.4\n", "invoice.png", 415, "FILE_TYPE_MISMATCH"),
    (b"%PDF-1.4\n", "../invoice.pdf", 400, "INVALID_FILENAME"),
    (b"%PDF-1.4\n", "folder\\invoice.pdf", 400, "INVALID_FILENAME"),
])
def test_reject_invalid_uploads(client, storage_root, data, filename, status, code):
    assert_error(upload(client, data, filename), status, code)
    assert not [path for path in storage_root.rglob("*") if path.is_file()]


def test_multipart_form_requires_one_complete_file(client):
    fields = [("file", ("invoice.pdf", b"%PDF-1.4\n"))] * 2
    assert_error(client.post(URL, files=fields), 400, "INVALID_MULTIPART")
    assert_error(client.post(URL, json={"file": "data"}), 415, "MULTIPART_REQUIRED")
    response = client.post(URL, content=b'--chunk\r\nContent-Disposition: form-data; name="file"; filename="file.pdf"\r\n\r\n%PDF-1.4\n',
                           headers={"Content-Type": "multipart/form-data; boundary=chunk"})
    assert_error(response, 400, "INVALID_MULTIPART")


def test_file_byte_limit_and_streaming_request_limit(client, monkeypatch):
    monkeypatch.setenv("DOCUMENT_MAX_FILE_BYTES", "8")
    assert_error(upload(client, b"%PDF-1.4\n"), 413, "FILE_TOO_LARGE")
    body = iter([
        b'--part\r\nContent-Disposition: form-data; name="file"; filename="file.pdf"\r\n\r\n',
        b"x" * 65536,
        b"\r\n--part--\r\n",
    ])
    response = client.post(URL, content=body, headers={"Content-Type": "multipart/form-data; boundary=part"})
    assert_error(response, 413, "FILE_TOO_LARGE")


def test_configured_pdf_and_image_limits(client, monkeypatch, digital_pdf):
    monkeypatch.setenv("DOCUMENT_MAX_PDF_PAGES", "1")
    assert_error(upload(client, digital_pdf), 413, "PDF_PAGE_LIMIT")
    monkeypatch.setenv("DOCUMENT_MAX_IMAGE_PIXELS", "99")
    image = BytesIO()
    Image.new("RGB", (10, 10)).save(image, format="PNG")
    assert_error(upload(client, image.getvalue(), "invoice.png"), 413, "IMAGE_PIXEL_LIMIT")


def test_encrypted_pdf_requiring_password_is_rejected(client):
    pdf = PdfWriter()
    pdf.add_blank_page(100, 100)
    pdf.encrypt("fixture-password")
    data = BytesIO()
    pdf.write(data)
    assert_error(upload(client, data.getvalue()), 422, "ENCRYPTED_PDF")


def test_pagination_status_filter_metadata_and_not_found(client, test_engine, fixtures):
    ids = []
    for index in range(1, 4):
        response = upload(client, (fixtures / f"documents/invoice-{index:03d}.pdf").read_bytes())
        assert response.status_code == 201, response.text
        ids.append(response.json()["document_id"])
    with test_engine.begin() as connection:
        connection.execute(update(Document).where(Document.id == UUID(ids[0])).values(status=DocumentStatus.NEEDS_REVIEW))
    assert [row["document_id"] for row in client.get(URL, params={"limit": 2}).json()["items"]] == [ids[2], ids[1]]
    assert [row["document_id"] for row in client.get(URL, params={"limit": 2, "offset": 2}).json()["items"]] == ids[:1]
    assert [row["document_id"] for row in client.get(URL, params={"status": "NEEDS_REVIEW"}).json()["items"]] == ids[:1]
    details = client.get(f"{URL}/{ids[0]}").json()
    assert details["document_id"] == ids[0] and details["status"] == "NEEDS_REVIEW"
    assert {"storage_key", "is_duplicate"}.isdisjoint(details)
    assert_error(client.get(URL, params={"limit": 101}), 422, "INVALID_REQUEST")
    assert_error(client.get(f"{URL}/bad-id"), 422, "INVALID_REQUEST")
    missing = uuid4()
    assert_error(client.get(f"{URL}/{missing}"), 404, "DOCUMENT_NOT_FOUND")
    assert_error(client.get(f"{URL}/{missing}/file"), 404, "DOCUMENT_NOT_FOUND")


def test_audit_insert_failure_rolls_back_document_then_retry_adopts_file(client, test_engine, storage_root, digital_pdf, monkeypatch):
    def invalid_event(session, document, filename, *, duplicate):
        session.add(AuditEvent(document_id=document.id, event_type="TEST_FAILURE", actor=None))

    with monkeypatch.context() as patched:
        patched.setattr(document_audit, "record_upload", invalid_event)
        assert_error(upload(client, digital_pdf), 503, "DATABASE_UNAVAILABLE")
    assert document_count(test_engine) == 0
    assert not audit_rows(test_engine)
    orphan = next(storage_root.rglob("*.pdf"))
    assert orphan.read_bytes() == digital_pdf
    assert not list((storage_root / ".staging").iterdir())
    with test_engine.connect() as connection:
        assert verify_storage(connection, DocumentStorage(storage_root), TEST_DB).orphan_files == [orphan.relative_to(storage_root).as_posix()]
    assert upload(client, digital_pdf).status_code == 201
    assert document_count(test_engine) == 1 and len(audit_rows(test_engine)) == 1
    assert list(storage_root.rglob("*.pdf")) == [orphan]
    with monkeypatch.context() as patched:
        patched.setattr(document_audit, "record_upload", invalid_event)
        assert_error(upload(client, digital_pdf, "copy.pdf"), 503, "DATABASE_UNAVAILABLE")
    assert document_count(test_engine) == 1 and len(audit_rows(test_engine)) == 1
    assert orphan.read_bytes() == digital_pdf


def test_storage_failure_rolls_back_and_hides_details(client, test_engine, storage_root, digital_pdf, monkeypatch, caplog):
    def fail(*args):
        raise OSError("private-path/raw-detail")

    monkeypatch.setattr(DocumentStorage, "publish", fail)
    response = upload(client, digital_pdf)
    assert_error(response, 503, "STORAGE_UNAVAILABLE")
    assert "private-path" not in response.text + caplog.text
    assert json.loads(caplog.records[-1].message)["event"] == "storage_failure"
    assert document_count(test_engine) == 0 and not audit_rows(test_engine)
    assert not list((storage_root / ".staging").iterdir())


def test_database_failure_hides_details(client, storage_root, digital_pdf, monkeypatch, caplog):
    def fail():
        raise OperationalError(None, None, RuntimeError("private-db-details"))

    monkeypatch.setattr(document_ingestion, "get_engine", fail)
    response = upload(client, digital_pdf)
    assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert "private-db-details" not in response.text + caplog.text
    assert json.loads(caplog.records[-1].message)["event"] == "database_failure"
    assert not list((storage_root / ".staging").iterdir())


@pytest.mark.parametrize("problem", ["missing", "corrupt"])
def test_storage_verifier_and_api_detect_missing_or_corrupt_files(client, test_engine, storage_root, digital_pdf, problem):
    created = upload(client, digital_pdf).json()
    store = DocumentStorage(storage_root)
    file = next(storage_root.rglob("*.pdf"))
    with test_engine.connect() as connection:
        assert verify_storage(connection, store, TEST_DB).ok
        with pytest.raises(ValueError, match="Expected database"):
            verify_storage(connection, store, "invoice_workflow")
        if problem == "missing":
            file.unlink()
        else:
            file.write_bytes(b"x" * len(digital_pdf))
        (storage_root / "orphan.bin").write_bytes(b"orphan")
        (storage_root / ".staging/leftover.tmp").write_bytes(b"staged")
        report = verify_storage(connection, store, TEST_DB)
    assert not report.ok and report.documents_checked == 1 and report.valid_documents == 0
    assert len(report.document_errors) == 1 and problem.replace("corrupt", "SHA-256") in report.document_errors[0]
    assert report.orphan_files == ["orphan.bin"] and report.staging_files == [".staging/leftover.tmp"]
    assert (storage_root / "orphan.bin").is_file() and (storage_root / ".staging/leftover.tmp").is_file()
    assert_error(upload(client, digital_pdf), 503, "STORAGE_INTEGRITY_ERROR")
    assert_error(client.get(f"{URL}/{created['document_id']}/file"), 503, "STORAGE_INTEGRITY_ERROR")
    assert len(audit_rows(test_engine)) == 1


@pytest.mark.parametrize("symlink_loop", [False, True])
def test_download_rejects_symlinks(client, test_engine, storage_root, digital_pdf, tmp_path, symlink_loop):
    created = upload(client, digital_pdf).json()
    saved = next(storage_root.rglob("*.pdf"))
    outside = tmp_path / "outside.pdf"
    saved.replace(outside)
    saved.symlink_to(saved if symlink_loop else outside)
    assert_error(client.get(f"{URL}/{created['document_id']}/file"), 503, "STORAGE_INTEGRITY_ERROR")


def test_full_fixture_batch_uses_http_for_46_documents_and_4_duplicates(client, test_engine, storage_root, fixtures):
    summary = upload_fixtures(client, fixtures, "http://testserver")
    assert (summary.attempted, summary.created, summary.duplicates, summary.failures) == (50, 46, 4, 0), summary
    assert len(audit_rows(test_engine)) == 50
    with test_engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(Invoice)) == 0
        assert connection.scalar(select(func.count()).select_from(ExtractionAttempt)) == 0
        assert verify_storage(connection, DocumentStorage(storage_root), TEST_DB).valid_documents == 46
