import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import ValidationError
from python_multipart.exceptions import MultipartParseError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as ParsedUploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app import document_repository
from app.automation_context import EXECUTION_HEADER, EXECUTION_PATTERN, AutomationActionResult, ExecutionId, execution_metadata
from app.config import Settings
from app.db import get_engine
from app.document_errors import DocumentError, StorageIntegrityError
from app.document_ingestion import ingest_document
from app.document_preview import preview_pdf
from app.document_schemas import DocumentMetadata, DocumentPage, ErrorDetails, ErrorResponse, UploadResult
from app.document_storage import DocumentStorage
from app.extraction_schemas import ExtractionDetails, ExtractionResult
from app.extraction_service import process_document, read_extraction
from app.file_validation import CANONICAL_EXTENSIONS, attachment_filename, file_size_error
from app.models import Document, DocumentStatus

logger = logging.getLogger(__name__)
multipart_logger = logging.getLogger("python_multipart")
multipart_logger.addHandler(logging.NullHandler())
multipart_logger.propagate = False
MULTIPART_OVERHEAD = 64 * 1024


class DocumentRoute(APIRoute):
    def get_route_handler(self):
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route(request)
            except DocumentError as error:
                problem = error
                event = {"DATABASE_UNAVAILABLE": "database_failure", "SOURCE_UNAVAILABLE": "storage_failure"}.get(
                    error.code, "document_request_rejected",
                )
            except RequestValidationError:
                problem = DocumentError(422, "INVALID_REQUEST", "The request has invalid parameters.")
                event = "document_request_rejected"
            except StorageIntegrityError:
                problem = DocumentError(503, "STORAGE_INTEGRITY_ERROR", "The stored document failed an integrity check.")
                event = "storage_failure"
            except OSError:
                problem = DocumentError(503, "STORAGE_UNAVAILABLE", "Document storage is temporarily unavailable.")
                event = "storage_failure"
            except SQLAlchemyError:
                problem = DocumentError(503, "DATABASE_UNAVAILABLE", "The document database is temporarily unavailable.")
                event = "database_failure"
            except ValidationError:
                problem = DocumentError(500, "DOCUMENT_SERVICE_ERROR", "The document service could not complete the request.")
                event = "document_service_failure"
            execution_id = request.headers.get(EXECUTION_HEADER, "")
            metadata = execution_metadata(execution_id) if re.fullmatch(EXECUTION_PATTERN, execution_id) else {}
            logger.warning(json.dumps({"event": event, "code": problem.code, "method": request.method, **metadata}))
            content = ErrorResponse(error=ErrorDetails(code=problem.code, message=problem.message))
            return JSONResponse(status_code=problem.status_code, content=content.model_dump())

        return handle


class RequestTooLarge(MultiPartException):
    pass


class SingleFileParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True

    def close_files(self) -> None:
        # Also close streams after malformed syntax, a disconnect, or route cancellation.
        for file in self._files_to_close_on_error:
            file.close()


@asynccontextmanager
async def single_upload(request: Request, max_file_bytes: int) -> AsyncIterator[UploadFile]:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise DocumentError(415, "MULTIPART_REQUIRED", "Send a multipart form with one file field named file.")

    max_body_bytes = max_file_bytes + MULTIPART_OVERHEAD
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError:
            raise DocumentError(400, "INVALID_MULTIPART", "The multipart request is malformed.") from None
        if length > max_body_bytes:
            raise file_size_error()

    async def bounded_body() -> AsyncIterator[bytes]:
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > max_body_bytes:
                raise RequestTooLarge("Request exceeds upload limit")
            yield chunk

    parser = SingleFileParser(request.headers, bounded_body(), max_files=1, max_fields=0)
    try:
        try:
            form = await parser.parse()
        except ClientDisconnect:
            raise DocumentError(400, "UPLOAD_INTERRUPTED", "The upload was interrupted.") from None
        except RequestTooLarge:
            raise file_size_error() from None
        except (MultiPartException, MultipartParseError):
            raise DocumentError(400, "INVALID_MULTIPART", "Send a complete multipart form with exactly one file.") from None

        uploaded = form.get("file")
        if not parser.complete or not isinstance(uploaded, ParsedUploadFile) or len(form) != 1:
            raise DocumentError(400, "INVALID_MULTIPART", "Send a complete multipart form with exactly one file.")
        if uploaded.size is not None and uploaded.size > max_file_bytes:
            raise file_size_error()
        yield UploadFile(uploaded.file, filename=uploaded.filename, headers=uploaded.headers, size=uploaded.size)
    finally:
        parser.close_files()


router = APIRouter(prefix="/api/v1/documents", tags=["Documents"], route_class=DocumentRoute)
UPLOAD_ERRORS = {code: {"model": ErrorResponse} for code in (400, 413, 415, 422, 500, 503)}
READ_ERRORS = {code: {"model": ErrorResponse} for code in (404, 422, 500, 503)}


@router.post(
    "",
    status_code=201,
    responses={200: {"model": UploadResult, "description": "Exact duplicate"}, **UPLOAD_ERRORS},
    openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
    }}}}},
)
async def upload_document(request: Request, response: Response) -> UploadResult:
    settings = Settings()
    async with single_upload(request, settings.document_max_file_bytes) as uploaded:
        result = await run_in_threadpool(ingest_document, uploaded.file, uploaded.filename, settings)
    if result.is_duplicate:
        response.status_code = 200
    return result


@router.get("", responses=READ_ERRORS)
def documents(
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    status: DocumentStatus | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=160)] = None,
) -> DocumentPage:
    with Session(get_engine()) as session:
        items = document_repository.list_documents(session, limit=limit, offset=offset, status=status, search=q)
        return DocumentPage(items=[DocumentMetadata.model_validate(item) for item in items], limit=limit, offset=offset)


def require_document(session: Session, document_id: UUID) -> Document:
    result = document_repository.get_document(session, document_id)
    if result is None:
        raise DocumentError(404, "DOCUMENT_NOT_FOUND", "The document was not found.")
    return result


@router.get("/{document_id}", responses=READ_ERRORS)
def document(document_id: UUID) -> DocumentMetadata:
    with Session(get_engine()) as session:
        return DocumentMetadata.model_validate(require_document(session, document_id))


@router.post("/{document_id}/extract", responses={**READ_ERRORS, 409: {"model": ErrorResponse}})
def extract_document(document_id: UUID, retry: bool = False, execution_id: ExecutionId = None) -> ExtractionResult | AutomationActionResult:
    result = process_document(document_id, retry=retry, settings=Settings(), execution_id=execution_id)
    return AutomationActionResult(document_id=document_id, status=result.status) if execution_id else result


@router.get("/{document_id}/extraction", responses=READ_ERRORS)
def document_extraction(document_id: UUID) -> ExtractionDetails:
    return read_extraction(document_id)


@router.get("/{document_id}/preview", response_class=Response, responses={
    200: {"description": "Single PDF preview page", "content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}},
    415: {"model": ErrorResponse}, **READ_ERRORS,
})
def document_preview(document_id: UUID, page: Annotated[int, Query(ge=1)] = 1) -> Response:
    settings = Settings()
    with Session(get_engine()) as session:
        row = require_document(session, document_id)
        if row.mime_type != "application/pdf":
            raise DocumentError(415, "PREVIEW_PDF_REQUIRED", "This preview endpoint renders PDF pages only.")
        path = DocumentStorage(settings.document_storage_root).verify_file(row.storage_key, row.file_size_bytes, row.sha256)
    content, page_count = preview_pdf(path, page, settings.document_max_pdf_pages)
    return Response(content, media_type="image/png", headers={"X-Document-Pages": str(page_count), "Cache-Control": "no-store"})


@router.get(
    "/{document_id}/file", response_class=FileResponse, responses={
        200: {"description": "Original file attachment", "content": {
            mime: {"schema": {"type": "string", "format": "binary"}} for mime in CANONICAL_EXTENSIONS
        }}, **READ_ERRORS,
    },
)
def document_file(document_id: UUID) -> FileResponse:
    with Session(get_engine()) as session:
        row = require_document(session, document_id)
        if row.mime_type not in CANONICAL_EXTENSIONS:
            raise StorageIntegrityError("Unsupported registered media type")
        storage = DocumentStorage(Settings().document_storage_root)
        path = storage.verify_file(row.storage_key, row.file_size_bytes, row.sha256)
        return FileResponse(
            path, media_type=row.mime_type, filename=attachment_filename(row.original_filename, row.mime_type),
            headers={"X-Content-Type-Options": "nosniff"},
        )
