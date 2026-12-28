from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from time import perf_counter
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.automation_context import AUTOMATION_ACTOR, execution_metadata
from app.automation_policy import can_retry_extraction
from app.config import Settings
from app.db import get_engine
from app.document_errors import DocumentError, StorageIntegrityError
from app.document_storage import DocumentStorage
from app.extraction_schemas import (
    PARSER_VERSION, CandidateInvoice, ExtractionDetails, ExtractionPayload, ExtractionResult, InvoiceHeader, LineItem,
)
from app.invoice_normalization import normalize_invoice_number
from app.invoice_parser import parse_invoice
from app.models import AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, InvoiceLineItem
from app.ocr import PageFailure
from app.optimized_extraction import CANDIDATE_VERSION, candidate_extraction
from app.text_extraction import extract_pages
from app.workflow_lock import lock_workflow, try_extraction_lease


@dataclass(frozen=True)
class Claim:
    document_id: UUID
    attempt_id: UUID
    mime_type: str
    storage_key: str
    file_size_bytes: int
    sha256: str
    execution_id: str | None


def latest_attempt(session: Session, document_id: UUID) -> ExtractionAttempt | None:
    statement = select(ExtractionAttempt).where(ExtractionAttempt.document_id == document_id).order_by(
        ExtractionAttempt.created_at.desc(), ExtractionAttempt.id.desc(),
    ).limit(1)
    return session.scalar(statement)


def invoice_for(session: Session, document_id: UUID) -> Invoice | None:
    return session.scalar(select(Invoice).where(Invoice.document_id == document_id))


def result_for(document: Document, attempt: ExtractionAttempt) -> ExtractionResult:
    metadata = attempt.execution_metadata
    payload = ExtractionPayload.model_validate(attempt.structured_output or {
        "parser_version": metadata.get("parser_version", PARSER_VERSION),
    })
    state = "processing" if attempt.completed_at is None else "failed" if metadata.get("error_code") else "completed"
    return ExtractionResult(
        **payload.model_dump(), document_id=document.id, extraction_attempt_id=attempt.id,
        status=document.status, attempt_state=state, duration_ms=metadata.get("duration_ms"),
        error_code=metadata.get("error_code"),
    )


def audit(session: Session, document_id: UUID, attempt_id: UUID, event: str, *, execution_id: str | None = None, **details) -> None:
    session.add(AuditEvent(
        document_id=document_id, actor=AUTOMATION_ACTOR if execution_id else "local-extraction", event_type=event,
        event_metadata={"extraction_attempt_id": str(attempt_id), **execution_metadata(execution_id), **details},
    ))


def claim_document(document_id: UUID, retry: bool, settings: Settings, execution_id: str | None) -> Claim | ExtractionResult:
    with Session(get_engine()) as session, session.begin():
        document = session.get(Document, document_id, with_for_update=True)
        if document is None:
            raise DocumentError(404, "DOCUMENT_NOT_FOUND", "The document was not found.")
        if document.status == DocumentStatus.RECEIVED or (retry and document.status == DocumentStatus.FAILED):
            if invoice_for(session, document_id) is not None:
                raise DocumentError(409, "EXISTING_CANDIDATE", "The document already has an invoice candidate.")
            previous = latest_attempt(session, document_id) if document.status == DocumentStatus.FAILED else None
            if document.status == DocumentStatus.FAILED and execution_id and not can_retry_extraction(session, document_id, previous, settings):
                raise DocumentError(409, "AUTOMATION_RETRY_NOT_ELIGIBLE", "The document is not eligible for an automated extraction retry.")
            document.status = DocumentStatus.PROCESSING
            attempt = ExtractionAttempt(document_id=document_id, method="unavailable",
                                        execution_metadata={"parser_version": settings.extraction_parser_version})
            session.add(attempt)
            session.flush()
            audit(session, document_id, attempt.id, "EXTRACTION_STARTED", execution_id=execution_id)
            if previous is not None:
                audit(session, document_id, attempt.id, "EXTRACTION_RETRIED", execution_id=execution_id,
                      previous_attempt_id=str(previous.id), previous_error_code=previous.execution_metadata.get("error_code"))
            return Claim(document_id, attempt.id, document.mime_type, document.storage_key,
                         document.file_size_bytes, document.sha256, execution_id)

        if document.status == DocumentStatus.EXTRACTED:
            attempt = latest_attempt(session, document_id)
            if attempt is not None and attempt.completed_at is not None and not attempt.execution_metadata.get("error_code"):
                return result_for(document, attempt)
        if document.status == DocumentStatus.PROCESSING:
            raise DocumentError(409, "EXTRACTION_IN_PROGRESS", "The document is already being processed.")
        if document.status == DocumentStatus.FAILED and not retry:
            raise DocumentError(409, "EXTRACTION_RETRY_REQUIRED", "Set retry=true to retry a failed document.")
        raise DocumentError(409, "INCOMPATIBLE_DOCUMENT_STATUS", "The document cannot be extracted in its current state.")


def candidate_amount(value: Decimal | None, scale: int, field: str, warnings: list[str]) -> Decimal | None:
    if value is None:
        return None
    if abs(value) < Decimal(10) ** (18 - scale) and value % Decimal(1).scaleb(-scale) == 0:
        return value
    warnings.append(f"OUTSIDE_CANDIDATE_PRECISION:{field}")
    return None


def add_candidate(session: Session, document_id: UUID, payload: ExtractionPayload) -> None:
    values = payload.header.model_dump()
    for field in ("subtotal", "tax_amount", "total_amount"):
        values[field] = candidate_amount(values[field], 2, field, payload.warnings)
    number = payload.header.invoice_number
    invoice = Invoice(document_id=document_id, normalized_invoice_number=normalize_invoice_number(number), **values)
    session.add(invoice)
    session.flush()
    for item in payload.line_items:
        values = item.model_dump()
        for field, scale in (("quantity", 4), ("unit_price", 2), ("net_line_amount", 2), ("line_tax_amount", 2)):
            values[field] = candidate_amount(values[field], scale, f"line_items.{item.line_number}.{field}", payload.warnings)
        session.add(InvoiceLineItem(invoice_id=invoice.id, **values))


def finish_attempt(
    claim: Claim, payload: ExtractionPayload, raw_text: str | None, duration_ms: int, error_code: str | None,
) -> ExtractionResult:
    with Session(get_engine()) as session, session.begin():
        if error_code is None:
            lock_workflow(session)
        document = session.get(Document, claim.document_id, with_for_update=True)
        attempt = latest_attempt(session, claim.document_id)
        if (
            document is None or document.status != DocumentStatus.PROCESSING or attempt is None
            or attempt.id != claim.attempt_id or attempt.completed_at is not None
        ):
            raise DocumentError(409, "EXTRACTION_CLAIM_LOST", "The document extraction state changed.")

        if error_code is None:
            add_candidate(session, document.id, payload)
        document.status = DocumentStatus.FAILED if error_code else DocumentStatus.EXTRACTED
        attempt.completed_at = datetime.now(timezone.utc)
        attempt.raw_text = raw_text
        attempt.method = payload.extraction_method
        if payload.ocr_confidence:
            attempt.confidence = (Decimal(str(payload.ocr_confidence.mean)) / 100).quantize(Decimal("0.0001"))
        attempt.execution_metadata = {"duration_ms": duration_ms, "error_code": error_code}
        attempt.structured_output = payload.model_dump(mode="json")
        audit(
            session, document.id, attempt.id, "EXTRACTION_FAILED" if error_code else "EXTRACTION_COMPLETED",
            execution_id=claim.execution_id, method=attempt.method, duration_ms=duration_ms, error_code=error_code,
        )
        return result_for(document, attempt)


def error_response(code: str) -> DocumentError:
    if code == "SOURCE_UNAVAILABLE":
        return DocumentError(503, code, "The original document is missing, unreadable, or failed integrity verification.")
    if code == "OCR_TIMEOUT":
        return DocumentError(422, code, "OCR exceeded the configured page timeout without producing usable text.")
    return DocumentError(422, code, "Extraction could not produce usable document text.")


def process_document(document_id: UUID, *, retry: bool, settings: Settings, execution_id: str | None = None) -> ExtractionResult:
    # Keep the lease for the whole OCR run while the actual claim commits on a separate connection.
    with get_engine().begin() as lease:
        if not try_extraction_lease(lease, document_id):
            raise DocumentError(409, "EXTRACTION_IN_PROGRESS", "The document is already being processed.")
        claim = claim_document(document_id, retry, settings, execution_id)
        if isinstance(claim, ExtractionResult):
            return claim
        return execute_claim(claim, settings)


def execute_claim(claim: Claim, settings: Settings) -> ExtractionResult:
    start = perf_counter()
    raw_text = None
    payload = ExtractionPayload(parser_version=settings.extraction_parser_version)
    error_code = None
    try:
        path = DocumentStorage(settings.document_storage_root).verify_file(
            claim.storage_key, claim.file_size_bytes, claim.sha256,
        )
        if settings.extraction_parser_version == CANDIDATE_VERSION:
            payload, pages = candidate_extraction(path, claim.mime_type, settings)
        else:
            pages = extract_pages(path, claim.mime_type, settings)
        raw_text = "\n\f\n".join(page.text for page in pages)
        if settings.extraction_parser_version == PARSER_VERSION:
            payload = parse_invoice(pages)
        if not any(page.metadata.usable for page in pages):
            page_errors = [page.metadata.error_code for page in pages]
            error_code = next((code for code in ("OCR_TIMEOUT", "OCR_ERROR") if code in page_errors), None)
            error_code = error_code or next(filter(None, page_errors), "NO_USABLE_TEXT")
    except (OSError, StorageIntegrityError):
        error_code = "SOURCE_UNAVAILABLE"
    except PageFailure as error:
        error_code = error.code
    except Exception:
        error_code = "EXTRACTION_PROCESSING_ERROR"

    if error_code:
        payload.warnings.append(f"TECHNICAL_FAILURE:{error_code}")
    duration_ms = round((perf_counter() - start) * 1000)
    try:
        result = finish_attempt(claim, payload, raw_text, duration_ms, error_code)
    except SQLAlchemyError:
        # The result transaction rolled back or its outcome is unknown. Only the same active claim may be failed.
        try:
            payload.warnings.append("TECHNICAL_FAILURE:EXTRACTION_PERSISTENCE_ERROR")
            finish_attempt(claim, payload, raw_text, duration_ms, "EXTRACTION_PERSISTENCE_ERROR")
        except (SQLAlchemyError, DocumentError):
            pass
        raise
    if error_code:
        raise error_response(error_code)
    return result


def invoice_items(session: Session, invoice_id: UUID) -> list[InvoiceLineItem]:
    return list(session.scalars(select(InvoiceLineItem).where(
        InvoiceLineItem.invoice_id == invoice_id,
    ).order_by(InvoiceLineItem.line_number)))


def candidate_details(invoice: Invoice, items: list[InvoiceLineItem]) -> CandidateInvoice:
    return CandidateInvoice(
        invoice_id=invoice.id, vendor_id=invoice.vendor_id, header=InvoiceHeader.model_validate(invoice),
        line_items=[LineItem.model_validate(item) for item in items],
    )


def read_extraction(document_id: UUID) -> ExtractionDetails:
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        document = session.get(Document, document_id)
        if document is None:
            raise DocumentError(404, "DOCUMENT_NOT_FOUND", "The document was not found.")
        attempt = latest_attempt(session, document_id)
        if attempt is None:
            raise DocumentError(404, "EXTRACTION_NOT_FOUND", "The document has no extraction attempt.")

        candidate = None
        invoice = invoice_for(session, document_id)
        if invoice is not None:
            candidate = candidate_details(invoice, invoice_items(session, invoice.id))
        return ExtractionDetails(**result_for(document, attempt).model_dump(), candidate_invoice=candidate)
