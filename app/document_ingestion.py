from hashlib import sha256
from typing import BinaryIO

from sqlalchemy.orm import Session

from app import document_audit, document_repository
from app.config import Settings
from app.db import get_engine
from app.document_errors import DocumentError
from app.document_schemas import DocumentMetadata, UploadResult
from app.document_storage import CHUNK_SIZE, DocumentStorage, storage_key
from app.file_validation import (
    CANONICAL_EXTENSIONS, file_size_error, validate_file, validate_filename, validation_type,
)


def ingest_document(stream: BinaryIO, filename: str | None, settings: Settings) -> UploadResult:
    safe_filename = validate_filename(filename)
    mime_type = validation_type(safe_filename)
    storage = DocumentStorage(settings.document_storage_root)
    with storage.staging_file() as (staged_path, staged_file):
        digest = sha256()
        size = 0
        while chunk := stream.read(CHUNK_SIZE):
            size += len(chunk)
            if size > settings.document_max_file_bytes:
                raise file_size_error()
            staged_file.write(chunk)
            digest.update(chunk)
        staged_file.close()
        validate_file(staged_path, mime_type, settings)

        hex_digest = digest.hexdigest()
        key = storage_key(hex_digest, CANONICAL_EXTENSIONS[mime_type])
        with Session(get_engine()) as session, session.begin():
            document = document_repository.insert_document(
                session, filename=safe_filename, mime_type=mime_type, size=size, digest=hex_digest, storage_key=key,
            )
            duplicate = document is None
            if duplicate:
                document = document_repository.find_by_digest(session, hex_digest)
                if document is None:
                    raise DocumentError(503, "DATABASE_UNAVAILABLE", "Please retry the document operation.")
                storage.verify_file(document.storage_key, document.file_size_bytes, document.sha256)
            else:
                storage.publish(staged_path, key, size, hex_digest)

            document_audit.record_upload(session, document, safe_filename, duplicate=duplicate)
            result = UploadResult(
                **DocumentMetadata.model_validate(document).model_dump(), is_duplicate=duplicate,
            )
        return result
