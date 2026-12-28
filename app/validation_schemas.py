from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.models import DocumentStatus

ValidationOutcome = Literal["VALIDATED", "NEEDS_REVIEW"]


class MatchedVendor(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    vendor_code: str
    canonical_name: str


class IssueDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    document_id: UUID
    issue_code: str
    severity: str
    affected_field: str | None
    message: str
    created_at: datetime
    resolved_at: datetime | None
    related_document_ids: list[UUID]


class ValidationResult(BaseModel):
    document_id: UUID
    outcome: ValidationOutcome
    status: DocumentStatus
    matched_vendor: MatchedVendor | None
    validated_at: datetime
    issues: list[IssueDetails]


class IssuePage(BaseModel):
    items: list[IssueDetails]
    limit: int
    offset: int
