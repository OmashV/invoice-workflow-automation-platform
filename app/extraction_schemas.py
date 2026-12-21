from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import DocumentStatus

PARSER_VERSION = "1.0.0"
Method = Literal["native_pdf", "ocr", "mixed", "unavailable"]


class InvoiceHeader(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    invoice_number: str | None = None
    extracted_vendor_name: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    subtotal: Decimal | None = None
    tax_amount: Decimal | None = None
    total_amount: Decimal | None = None


class LineItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    line_number: int
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    net_line_amount: Decimal | None = None
    line_tax_amount: Decimal | None = None


class Confidence(BaseModel):
    word_count: int
    mean: float
    minimum: float
    maximum: float


class PageMetadata(BaseModel):
    page_number: int
    method: Literal["native_pdf", "ocr"]
    usable: bool
    native_characters: int | None = None
    width_px: int | None = None
    height_px: int | None = None
    rendered_dpi: float | None = None
    ocr_confidence: Confidence | None = None
    error_code: str | None = None


class Provenance(BaseModel):
    page_number: int
    line_number: int
    method: Literal["native_pdf", "ocr"]


class ExtractionPayload(BaseModel):
    parser_version: str = PARSER_VERSION
    extraction_method: Method = "unavailable"
    header: InvoiceHeader = Field(default_factory=InvoiceHeader)
    line_items: list[LineItem] = Field(default_factory=list)
    pages: list[PageMetadata] = Field(default_factory=list)
    field_provenance: dict[str, Provenance] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    ocr_confidence: Confidence | None = None


class CandidateInvoice(BaseModel):
    invoice_id: UUID
    vendor_id: UUID | None
    header: InvoiceHeader
    line_items: list[LineItem]


class ExtractionResult(ExtractionPayload):
    document_id: UUID
    extraction_attempt_id: UUID
    status: DocumentStatus
    duration_ms: int | None
    attempt_state: Literal["processing", "completed", "failed"]
    error_code: str | None = None


class ExtractionDetails(ExtractionResult):
    candidate_invoice: CandidateInvoice | None = None
