import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal
from statistics import mean, median
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import analytics_schemas as schemas
from app.models import (
    ApprovalDecision, ApprovalRequest, AuditEvent, Document, DocumentStatus, ExtractionAttempt, Invoice, Notification,
    ValidationIssue,
)
from app.validation_rules import REVIEW_SEVERITIES, match_vendor
from app.validation_service import DUPLICATE_CODE, DUPLICATE_STATUSES, vendor_catalog

READY = (DocumentStatus.VALIDATED, DocumentStatus.PENDING_APPROVAL, DocumentStatus.APPROVED)
DECISIONS = {"APPROVED", "REJECTED"}
COLOMBO = ZoneInfo("Asia/Colombo")


def timing(values: list[float]) -> schemas.Timing:
    return schemas.Timing(samples=len(values), average=mean(values) if values else None,
                          median=median(values) if values else None)


def proportion(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def document_scope(scope: schemas.AnalyticsScope):
    query = select(Document.id, Document.status)
    if scope.vendor_id is not None:
        query = query.join(Invoice, Invoice.document_id == Document.id).where(Invoice.vendor_id == scope.vendor_id)
    if scope.status is not None:
        query = query.where(Document.status == scope.status)
    if scope.date_from is not None:
        query = query.where(Document.created_at >= datetime.combine(scope.date_from, time.min, COLOMBO))
    if scope.date_to is not None:
        query = query.where(Document.created_at <= datetime.combine(scope.date_to, time.max, COLOMBO))
    return query.cte("analytics_documents")


@dataclass
class Amounts:
    values: dict[DocumentStatus, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    counts: Counter = field(default_factory=Counter)

    def add(self, status: DocumentStatus, value: Decimal) -> None:
        self.values[status] += value
        self.counts[status] += 1

    def metrics(self, currency: str) -> dict:
        total = sum(self.values.values(), Decimal(0))
        count = self.counts.total()
        return {"currency": currency, "invoice_count": count, "invoice_value": total,
                "average_invoice_value": (total / count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                "approved_count": self.counts[DocumentStatus.APPROVED],
                "approved_invoice_value": self.values[DocumentStatus.APPROVED],
                "pending_approval_count": self.counts[DocumentStatus.PENDING_APPROVAL],
                "pending_approval_invoice_value": self.values[DocumentStatus.PENDING_APPROVAL]}


def live_duplicate_keys(session: Session, numbers: set[str], catalog) -> set[tuple[UUID, str]]:
    identities = Counter()
    rows = session.execute(select(Invoice.normalized_invoice_number, Invoice.extracted_vendor_name,
                                  Invoice.vendor_id, Document.status).join(Document, Document.id == Invoice.document_id).where(
        Invoice.normalized_invoice_number.in_(numbers), Document.status.in_(DUPLICATE_STATUSES),
    ))
    for number, name, stored_vendor_id, status in rows:
        vendor_id = stored_vendor_id if status == DocumentStatus.APPROVED else None
        if vendor_id is None:
            vendor = match_vendor(name, catalog).vendor
            vendor_id = vendor.id if vendor is not None else None
        if vendor_id is not None:
            identities[(vendor_id, number)] += 1
    return {key for key, count in identities.items() if count > 1}


def financial_metrics(session: Session, cohort, blockers: set[UUID], tolerance: Decimal) -> schemas.Financials:
    ready_count = session.scalar(select(func.count()).select_from(cohort).where(cohort.c.status.in_(READY)))
    rows = list(session.execute(select(Invoice, cohort.c.status, ApprovalRequest, ApprovalDecision.decision).join(
        cohort, cohort.c.id == Invoice.document_id,
    ).outerjoin(ApprovalRequest, ApprovalRequest.document_id == Invoice.document_id).outerjoin(
        ApprovalDecision, ApprovalDecision.document_id == Invoice.document_id,
    ).where(cohort.c.status.in_(READY))))
    catalog = vendor_catalog(session)
    vendors = {vendor.id: vendor.canonical_name for matches in catalog.values() for vendor in matches}
    duplicates = live_duplicate_keys(session, {row[0].normalized_invoice_number for row in rows if row[0].normalized_invoice_number}, catalog)
    currencies, by_vendor, by_month = defaultdict(Amounts), defaultdict(Amounts), defaultdict(Amounts)
    eligible = 0
    for invoice, status, request, decision in rows:
        currency = (invoice.currency or "").upper()
        key = invoice.vendor_id, invoice.normalized_invoice_number
        amounts = (invoice.subtotal, invoice.tax_amount, invoice.total_amount)
        if (invoice.document_id in blockers or key in duplicates or invoice.vendor_id not in vendors
                or not invoice.normalized_invoice_number or invoice.invoice_date is None
                or invoice.due_date is None or invoice.due_date < invoice.invoice_date
                or not re.fullmatch(r"[A-Z]{3}", currency)
                or any(amount is None or not amount.is_finite() or amount < 0 for amount in amounts)
                or abs(invoice.subtotal + invoice.tax_amount - invoice.total_amount) > tolerance):
            continue
        if status in (DocumentStatus.PENDING_APPROVAL, DocumentStatus.APPROVED) and (
                request is None or (request.vendor_id, request.normalized_invoice_number) != key
                or decision != ("APPROVED" if status == DocumentStatus.APPROVED else None)):
            continue
        eligible += 1
        currencies[currency].add(status, invoice.total_amount)
        by_vendor[(currency, invoice.vendor_id)].add(status, invoice.total_amount)
        by_month[(currency, invoice.invoice_date.replace(day=1))].add(status, invoice.total_amount)
    return schemas.Financials(
        by_currency=[schemas.ValueTotals(**amounts.metrics(currency)) for currency, amounts in sorted(currencies.items())],
        by_vendor=[schemas.VendorValues(vendor_id=vendor_id, vendor_name=vendors[vendor_id], **amounts.metrics(currency))
                   for (currency, vendor_id), amounts in sorted(by_vendor.items())],
        by_month=[schemas.MonthlyValues(invoice_month=month, **amounts.metrics(currency))
                  for (currency, month), amounts in sorted(by_month.items())],
        excluded_ready_documents=ready_count - eligible,
    )


def extraction_metrics(session: Session, cohort) -> schemas.ExtractionMetrics:
    completed = select(ExtractionAttempt).join(cohort, cohort.c.id == ExtractionAttempt.document_id).where(
        ExtractionAttempt.completed_at.is_not(None),
    )
    attempted = session.scalar(select(func.count(func.distinct(ExtractionAttempt.document_id))).select_from(
        ExtractionAttempt,
    ).join(cohort, cohort.c.id == ExtractionAttempt.document_id).where(ExtractionAttempt.completed_at.is_not(None)))
    first_success = completed.where(
        ExtractionAttempt.execution_metadata["error_code"].as_string().is_(None),
        ExtractionAttempt.structured_output.has_key("header"),
        ExtractionAttempt.structured_output.has_key("parser_version"),
    ).distinct(ExtractionAttempt.document_id).order_by(
        ExtractionAttempt.document_id, ExtractionAttempt.created_at, ExtractionAttempt.id,
    )
    rows = list(session.scalars(first_success))
    counts = Counter(row.method for row in rows)
    durations = defaultdict(list)
    for attempt in rows:
        value = attempt.execution_metadata.get("duration_ms")
        if type(value) in (int, float) and value >= 0:
            durations[attempt.method].append(value)
    return schemas.ExtractionMetrics(attempted_documents=attempted, successful_documents=len(rows),
                                     success_rate=proportion(len(rows), attempted),
                                     processing_ms=timing([value for group in durations.values() for value in group]),
                                     by_method=[schemas.ExtractionMethodMetrics(method=method, documents=count,
                                                processing_ms=timing(durations[method])) for method, count in sorted(counts.items())])


def approval_metrics(session: Session, cohort, pending: int) -> schemas.ApprovalMetrics:
    counts = Counter()
    durations = defaultdict(list)
    rows = session.execute(select(ApprovalDecision.decision, ApprovalDecision.created_at, ApprovalRequest.created_at).join(
        cohort, cohort.c.id == ApprovalDecision.document_id,
    ).outerjoin(ApprovalRequest, ApprovalRequest.document_id == ApprovalDecision.document_id))
    for decision, finished, submitted in rows:
        if decision in DECISIONS:
            counts[decision] += 1
            if submitted is not None and finished >= submitted:
                durations[decision].append((finished - submitted).total_seconds())
    return schemas.ApprovalMetrics(pending_documents=pending,
                                   turnaround_seconds=timing([value for group in durations.values() for value in group]),
                                   by_decision={decision: schemas.DecisionMetrics(decisions=counts[decision],
                                                turnaround_seconds=timing(durations[decision])) for decision in sorted(DECISIONS)})


def notification_metrics(session: Session, cohort) -> schemas.NotificationMetrics:
    rows = list(session.execute(select(Notification.state, func.count(), func.sum(Notification.attempt_count),
                                      func.count().filter(Notification.attempt_count > 1)).join(
        cohort, cohort.c.id == Notification.document_id,
    ).group_by(Notification.state)))
    counts = {state.value: count for state, count, _, _ in rows}
    sent = counts.get("SENT", 0)
    return schemas.NotificationMetrics(total=sum(counts.values()), by_state=counts,
                                       delivery_attempts=sum(row[2] for row in rows), retried_notifications=sum(row[3] for row in rows),
                                       terminal_delivery_rate=proportion(sent, sent + counts.get("FAILED", 0)))


def report(session: Session, scope: schemas.AnalyticsScope, tolerance: Decimal) -> schemas.AnalyticsReport:
    cohort = document_scope(scope)
    counts = {status.value: count for status, count in session.execute(select(cohort.c.status, func.count()).group_by(cohort.c.status))}
    open_issues = list(session.execute(select(ValidationIssue.document_id, ValidationIssue.issue_code, ValidationIssue.severity).join(
        cohort, cohort.c.id == ValidationIssue.document_id,
    ).where(ValidationIssue.resolved_at.is_(None))))
    frequencies, affected = Counter(), defaultdict(set)
    for document_id, code, severity in open_issues:
        frequencies[(code, severity)] += 1
        affected[(code, severity)].add(document_id)
    blockers = {doc_id for doc_id, _, severity in open_issues if severity in REVIEW_SEVERITIES}
    exact_events, exact_documents = session.execute(select(func.count(), func.count(func.distinct(AuditEvent.document_id))).join(
        cohort, cohort.c.id == AuditEvent.document_id,
    ).where(AuditEvent.event_type == "DOCUMENT_DUPLICATE_UPLOAD")).one()
    return schemas.AnalyticsReport(
        scope=scope, documents=schemas.Counts(total=sum(counts.values()), by_status=counts),
        financials=financial_metrics(session, cohort, blockers, tolerance), extraction=extraction_metrics(session, cohort),
        review=schemas.ReviewMetrics(needs_review=counts.get("NEEDS_REVIEW", 0), documents_with_open_review_issues=len(blockers),
                                     active_issues=[schemas.IssueFrequency(issue_code=code, severity=severity, issues=count,
                                                    documents=len(affected[(code, severity)]))
                                                    for (code, severity), count in sorted(frequencies.items())]),
        duplicates=schemas.DuplicateMetrics(exact_upload_events=exact_events, exact_original_documents=exact_documents,
                                             unresolved_business_documents=len({doc for doc, code, _ in open_issues if code == DUPLICATE_CODE}),
                                             confirmed_business_copies=counts.get("DUPLICATE", 0)),
        approvals=approval_metrics(session, cohort, counts.get("PENDING_APPROVAL", 0)), notifications=notification_metrics(session, cohort),
    )
