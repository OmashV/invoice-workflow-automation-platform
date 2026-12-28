from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel

from app.models import DocumentStatus


class AnalyticsScope(BaseModel):
    date_from: date | None = None
    date_to: date | None = None
    vendor_id: UUID | None = None
    status: DocumentStatus | None = None
    date_basis: str = "document_received_at"
    timezone: str = "Asia/Colombo"


class Counts(BaseModel):
    total: int
    by_status: dict[str, int]


class ValueTotals(BaseModel):
    currency: str
    invoice_count: int
    invoice_value: Decimal
    average_invoice_value: Decimal
    approved_count: int
    approved_invoice_value: Decimal
    pending_approval_count: int
    pending_approval_invoice_value: Decimal


class VendorValues(ValueTotals):
    vendor_id: UUID
    vendor_name: str


class MonthlyValues(ValueTotals):
    invoice_month: date


class Financials(BaseModel):
    by_currency: list[ValueTotals]
    by_vendor: list[VendorValues]
    by_month: list[MonthlyValues]
    excluded_ready_documents: int


class Timing(BaseModel):
    samples: int
    average: float | None
    median: float | None


class ExtractionMethodMetrics(BaseModel):
    method: str
    documents: int
    processing_ms: Timing


class ExtractionMetrics(BaseModel):
    attempted_documents: int
    successful_documents: int
    success_rate: float | None
    processing_ms: Timing
    by_method: list[ExtractionMethodMetrics]


class IssueFrequency(BaseModel):
    issue_code: str
    severity: str
    issues: int
    documents: int


class ReviewMetrics(BaseModel):
    needs_review: int
    documents_with_open_review_issues: int
    active_issues: list[IssueFrequency]


class DuplicateMetrics(BaseModel):
    exact_upload_events: int
    exact_original_documents: int
    unresolved_business_documents: int
    confirmed_business_copies: int


class DecisionMetrics(BaseModel):
    decisions: int
    turnaround_seconds: Timing


class ApprovalMetrics(BaseModel):
    pending_documents: int
    turnaround_seconds: Timing
    by_decision: dict[str, DecisionMetrics]


class NotificationMetrics(BaseModel):
    total: int
    by_state: dict[str, int]
    delivery_attempts: int
    retried_notifications: int
    terminal_delivery_rate: float | None


class AnalyticsReport(BaseModel):
    scope: AnalyticsScope
    documents: Counts
    financials: Financials
    extraction: ExtractionMetrics
    review: ReviewMetrics
    duplicates: DuplicateMetrics
    approvals: ApprovalMetrics
    notifications: NotificationMetrics


class AnalyticsVendor(BaseModel):
    id: UUID
    vendor_code: str
    canonical_name: str
    active: bool
