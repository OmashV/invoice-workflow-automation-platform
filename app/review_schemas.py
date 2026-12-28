from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.document_schemas import DocumentMetadata
from app.extraction_schemas import CandidateInvoice, ExtractionResult
from app.models import DocumentStatus
from app.validation_schemas import IssueDetails

Identity = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$")]
Version = Annotated[int, Field(ge=0, le=2_147_483_647, strict=True)]
Amount = Annotated[Decimal, Field(max_digits=18, decimal_places=2)]
Quantity = Annotated[Decimal, Field(max_digits=18, decimal_places=4)]
Decision = Literal["APPROVED", "REJECTED"]


class WorkflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvoiceEdits(WorkflowInput):
    invoice_number: Annotated[str, Field(max_length=256, pattern=r"^[^\x00]*$")] | None = None
    extracted_vendor_name: Annotated[str, Field(max_length=512, pattern=r"^[^\x00]*$")] | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: Annotated[str, Field(pattern=r"^[A-Za-z]{3}$")] | None = None
    subtotal: Amount | None = None
    tax_amount: Amount | None = None
    total_amount: Amount | None = None


class LineEdit(WorkflowInput):
    line_number: Annotated[int, Field(ge=1, le=2_147_483_647, strict=True)]
    description: Annotated[str, Field(max_length=2000, pattern=r"^[^\x00]*$")] | None = None
    quantity: Quantity | None = None
    unit_price: Amount | None = None
    net_line_amount: Amount | None = None
    line_tax_amount: Amount | None = None


class ReviewPatch(WorkflowInput):
    reviewer: Identity
    reason: Reason
    expected_version: Version
    fields: InvoiceEdits | None = Field(default=None, description="Header fields to replace. Explicit null clears a value.")
    line_items: list[LineEdit] | None = Field(default=None, max_length=5000, description="Complete replacement list, keyed by line number.")
    acknowledge_issue_ids: list[UUID] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def edits_are_actionable(self):
        if self.line_items is None and not self.acknowledge_issue_ids and not (self.fields and self.fields.model_fields_set):
            raise ValueError("Provide corrected fields, a line list, or extraction warnings to acknowledge")
        if len(set(self.acknowledge_issue_ids)) != len(self.acknowledge_issue_ids):
            raise ValueError("Issue IDs must be unique")
        if self.line_items is not None and len({item.line_number for item in self.line_items}) != len(self.line_items):
            raise ValueError("Line numbers must be unique")
        return self


class ReviewQueuePage(BaseModel):
    items: list[DocumentMetadata]
    limit: int
    offset: int


class ReviewDetails(BaseModel):
    document: DocumentMetadata
    review_version: int
    duplicate_of_document_id: UUID | None
    extraction: ExtractionResult
    candidate_invoice: CandidateInvoice
    issues: list[IssueDetails]


class DuplicateResolution(WorkflowInput):
    reviewer: Identity
    reason: Reason
    expected_version: Version
    duplicate_document_ids: list[UUID] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_copies(self):
        if len(set(self.duplicate_document_ids)) != len(self.duplicate_document_ids):
            raise ValueError("Duplicate document IDs must be unique")
        return self


class DuplicateResult(BaseModel):
    canonical_document_id: UUID
    duplicate_document_ids: list[UUID]
    status: DocumentStatus
    review_version: int
    remaining_issue_codes: list[str]


class SubmitApproval(WorkflowInput):
    submitter: Identity
    demo_slot: Decision | None = Field(default=None, description="Reserved outcome for a confirmed synthetic demonstration.")


class MakeDecision(WorkflowInput):
    approver: Identity
    decision: Decision
    comment: Reason


class SubmissionDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    submitter: str
    created_at: datetime
    vendor_id: UUID
    normalized_invoice_number: str
    demo_slot: Decision | None


class DecisionDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    decision: Decision
    actor: str
    comments: str | None
    created_at: datetime


class ApprovalHistory(BaseModel):
    document_id: UUID
    status: DocumentStatus
    submission: SubmissionDetails | None
    decisions: list[DecisionDetails]
