import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import func, insert, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_engine
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, InvoiceLineItem, ValidationIssue, Vendor
from scripts.seed_vendors import seed_vendors
from scripts.vendor_master import load_vendors, normalize_name

TEST_DB = "invoice_workflow_test"
REVISION = "20261228_0005"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
EXPECTED_FOREIGN_KEYS = {
    "vendors": set(),
    "documents": {("duplicate_of_document_id", "documents")},
    "extraction_attempts": {("document_id", "documents")},
    "invoices": {("document_id", "documents"), ("vendor_id", "vendors")},
    "invoice_line_items": {("invoice_id", "invoices")},
    "validation_issues": {("document_id", "documents")},
    "approval_decisions": {("document_id", "documents")},
    "approval_requests": {("document_id", "documents"), ("vendor_id", "vendors")},
    "audit_events": {("document_id", "documents")},
    "notifications": {("document_id", "documents"), ("source_event_id", "audit_events")},
}


def alembic_config(connection):
    config = Config(str(ALEMBIC_INI))
    config.attributes["connection"] = connection
    return config


@pytest.fixture(scope="module")
def migrated_connection():
    expected_db = os.getenv("INVOICE_TEST_DATABASE")
    if expected_db is None:
        pytest.skip(f"Set INVOICE_TEST_DATABASE={TEST_DB} to run PostgreSQL integration tests")
    if expected_db != TEST_DB:
        pytest.fail(f"INVOICE_TEST_DATABASE must be {TEST_DB!r}")

    with pytest.MonkeyPatch.context() as env:
        env.setenv("POSTGRES_DB", expected_db)
        get_engine.cache_clear()
        engine = get_engine()
        try:
            with engine.connect() as connection, connection.begin() as outer_transaction:
                actual_db = connection.scalar(text("SELECT current_database()"))
                if actual_db != TEST_DB:
                    pytest.fail(f"Refusing database writes in {actual_db!r}. Expected {TEST_DB!r}.")

                # Each run gets a schema inside this transaction, even if the test DB already has tables.
                schema = f"test_{uuid4().hex}"
                connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
                connection.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                command.upgrade(alembic_config(connection), "head")
                try:
                    yield connection
                finally:
                    outer_transaction.rollback()
        finally:
            engine.dispose()
            get_engine.cache_clear()


@pytest.fixture
def connection(migrated_connection):
    with migrated_connection.begin_nested() as savepoint:
        try:
            yield migrated_connection
        finally:
            savepoint.rollback()


def document_values(sha256=None):
    return {
        "original_filename": "test-invoice.pdf",
        "mime_type": "application/pdf",
        "file_size_bytes": 1024,
        "sha256": sha256 or (uuid4().hex + uuid4().hex),
        "storage_key": f"test/{uuid4().hex}.pdf",
    }


def insert_document(connection):
    return connection.scalar(insert(Document).values(**document_values()).returning(Document.id))


def test_migration_creates_tables_and_foreign_keys(connection):
    inspector = inspect(connection)
    schema = connection.scalar(text("SELECT current_schema()"))
    assert set(inspector.get_table_names(schema=schema)) == EXPECTED_FOREIGN_KEYS.keys() | {"alembic_version"}
    assert MigrationContext.configure(connection).get_current_revision() == REVISION
    for table, expected in EXPECTED_FOREIGN_KEYS.items():
        foreign_keys = inspector.get_foreign_keys(table, schema=schema)
        assert all(key["name"] for key in foreign_keys)
        assert {(key["constrained_columns"][0], key["referred_table"]) for key in foreign_keys} == expected
        assert inspector.get_pk_constraint(table, schema=schema)["name"] == f"pk_{table}"

    lookup_index = next(
        index for index in inspector.get_indexes("invoices", schema=schema)
        if index["name"] == "ix_invoices_vendor_invoice_number"
    )
    assert lookup_index["column_names"] == ["vendor_id", "normalized_invoice_number"]
    assert not lookup_index["unique"]
    with pytest.raises(IntegrityError) as error, connection.begin_nested():
        connection.execute(insert(Invoice).values(document_id=uuid4()))
    assert error.value.orig.diag.constraint_name == "fk_invoices_document_id_documents"


def test_migration_downgrades_and_upgrades_in_test_schema(connection):
    config = alembic_config(connection)
    command.downgrade(config, "base")
    schema = connection.scalar(text("SELECT current_schema()"))
    assert not (set(inspect(connection).get_table_names(schema=schema)) & EXPECTED_FOREIGN_KEYS.keys())
    assert MigrationContext.configure(connection).get_current_revision() is None
    command.upgrade(config, "head")
    assert MigrationContext.configure(connection).get_current_revision() == REVISION


def test_review_migration_preserves_day05_rows(connection):
    config = alembic_config(connection)
    command.downgrade(config, "20261228_0003")
    doc_id = insert_document(connection)
    connection.execute(update(Document).where(Document.id == doc_id).values(status=DocumentStatus.NEEDS_REVIEW))
    issue_id = connection.scalar(insert(ValidationIssue).values(
        document_id=doc_id, issue_code="TOTAL_MISMATCH", severity="ERROR", message="Amounts differ.",
    ).returning(ValidationIssue.id))
    command.upgrade(config, "head")
    assert connection.execute(select(Document.status, Document.review_version, Document.duplicate_of_document_id).where(
        Document.id == doc_id,
    )).one() == (DocumentStatus.NEEDS_REVIEW, 0, None)
    assert connection.scalar(select(ValidationIssue.document_id).where(ValidationIssue.id == issue_id)) == doc_id


def test_document_hash_is_unique(connection):
    digest = uuid4().hex + uuid4().hex
    connection.execute(insert(Document).values(**document_values(digest)))
    with pytest.raises(IntegrityError) as error, connection.begin_nested():
        connection.execute(insert(Document).values(**document_values(digest)))
    assert error.value.orig.diag.constraint_name == "uq_documents_sha256"


def test_one_invoice_per_document(connection):
    document_id = insert_document(connection)
    connection.execute(insert(Invoice).values(document_id=document_id))
    with pytest.raises(IntegrityError) as error, connection.begin_nested():
        connection.execute(insert(Invoice).values(document_id=document_id))
    assert error.value.orig.diag.constraint_name == "uq_invoices_document_id"


def test_line_numbers_are_unique_within_each_invoice(connection):
    first = connection.scalar(insert(Invoice).values(document_id=insert_document(connection)).returning(Invoice.id))
    second = connection.scalar(insert(Invoice).values(document_id=insert_document(connection)).returning(Invoice.id))
    for invoice in (first, second):
        connection.execute(insert(InvoiceLineItem).values(invoice_id=invoice, line_number=1))
    with pytest.raises(IntegrityError) as error, connection.begin_nested():
        connection.execute(insert(InvoiceLineItem).values(invoice_id=first, line_number=1))
    assert error.value.orig.diag.constraint_name == "uq_invoice_line_items_invoice_line_number"


def test_decimal_amounts_round_trip_exactly(connection):
    with Session(connection, join_transaction_mode="create_savepoint") as session:
        invoice = Invoice(
            document_id=insert_document(connection),
            subtotal=Decimal("90071992547409.95"), tax_amount=Decimal("0.10"), total_amount=Decimal("90071992547410.05"),
        )
        session.add(invoice)
        session.flush()
        session.expire(invoice)
        assert invoice.subtotal == Decimal("90071992547409.95")
        assert invoice.tax_amount == Decimal("0.10")
        assert isinstance(invoice.total_amount, Decimal)
        assert invoice.total_amount == Decimal("90071992547410.05")


def test_incomplete_and_invalid_extracted_fields_can_be_retained(connection):
    document_id = insert_document(connection)
    invoice_id = connection.scalar(insert(Invoice).values(
        document_id=document_id,
        invoice_date=date(2025, 4, 20), due_date=date(2025, 4, 10),
        subtotal=Decimal("10.00"), total_amount=Decimal("12.35"), tax_amount=Decimal("0.00"),
    ).returning(Invoice.id))
    with Session(connection) as session:
        invoice = session.get(Invoice, invoice_id)
        assert invoice.vendor_id is None
        assert invoice.invoice_number is None
        assert invoice.currency is None
        assert invoice.due_date < invoice.invoice_date
        assert invoice.total_amount != invoice.subtotal + invoice.tax_amount
        assert session.get(Document, document_id).status is DocumentStatus.RECEIVED


def test_vendor_seed_is_idempotent_and_checks_database_first(connection):
    with pytest.raises(ValueError, match="Expected database"):
        seed_vendors(connection, "invoice_workflow")
    assert connection.scalar(select(func.count()).select_from(Vendor)) == 0
    assert seed_vendors(connection, TEST_DB) == 8
    vendor = load_vendors()[0]
    connection.execute(update(Vendor).where(Vendor.vendor_code == vendor["vendor_code"]).values(active=False))
    assert seed_vendors(connection, TEST_DB) == 0
    assert connection.scalar(select(func.count()).select_from(Vendor)) == 8
    row = connection.execute(select(Vendor.normalized_name, Vendor.active).where(
        Vendor.vendor_code == vendor["vendor_code"],
    )).one()
    assert row == (normalize_name(vendor["canonical_name"]), False)


def test_multiple_extraction_attempts_are_preserved(connection):
    document_id = insert_document(connection)
    connection.execute(insert(ExtractionAttempt).values(
        document_id=document_id, method="digital", raw_text="Example text", structured_output={"number": "12"},
        confidence=Decimal("0.9125"), execution_metadata={"duration_ms": 89},
    ))
    connection.execute(insert(ExtractionAttempt).values(document_id=document_id, method="scan"))
    rows = connection.execute(select(
        ExtractionAttempt.method, ExtractionAttempt.raw_text, ExtractionAttempt.structured_output,
        ExtractionAttempt.confidence, ExtractionAttempt.execution_metadata,
    ).where(ExtractionAttempt.document_id == document_id).order_by(ExtractionAttempt.method)).all()
    assert rows == [
        ("digital", "Example text", {"number": "12"}, Decimal("0.9125"), {"duration_ms": 89}),
        ("scan", None, None, None, {}),
    ]


def test_audit_event_references_document_and_preserves_metadata(connection):
    document_id = insert_document(connection)
    with Session(connection, join_transaction_mode="create_savepoint") as session:
        event = AuditEvent(
            document_id=document_id, event_type="EXACT_DUPLICATE_UPLOAD", actor="simulated-intake",
            event_metadata={"incoming_filename": "copy.pdf", "details": {"reason": "same bytes"}},
        )
        session.add(event)
        session.flush()
        session.expire(event)
        assert event.document_id == document_id
        assert event.actor == "simulated-intake"
        assert event.event_type == "EXACT_DUPLICATE_UPLOAD"
        assert event.event_metadata == {"incoming_filename": "copy.pdf", "details": {"reason": "same bytes"}}
        assert event.created_at.utcoffset() is not None
