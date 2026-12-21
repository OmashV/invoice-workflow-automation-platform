from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import DocumentStatus


class DocumentMetadata(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    document_id: UUID = Field(validation_alias="id")
    original_filename: str
    sha256: str
    file_size: int = Field(validation_alias="file_size_bytes")
    content_type: str = Field(validation_alias="mime_type")
    status: DocumentStatus
    received_at: datetime = Field(validation_alias="created_at")


class UploadResult(DocumentMetadata):
    model_config = ConfigDict(validate_by_alias=True, validate_by_name=True)

    is_duplicate: bool


class DocumentPage(BaseModel):
    items: list[DocumentMetadata]
    limit: int
    offset: int


class ErrorDetails(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetails
