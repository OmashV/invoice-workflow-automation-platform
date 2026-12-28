from datetime import date
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analytics_schemas import AnalyticsReport, AnalyticsScope, AnalyticsVendor
from app.analytics_service import report
from app.config import Settings
from app.db import get_engine
from app.document_errors import DocumentError
from app.document_routes import READ_ERRORS, DocumentRoute
from app.models import DocumentStatus, Vendor

router = APIRouter(prefix="/api/v1/analytics", tags=["Analytics"], route_class=DocumentRoute)


@router.get("/summary", responses=READ_ERRORS)
def analytics_summary(date_from: date | None = None, date_to: date | None = None,
                      vendor_id: UUID | None = None, status: DocumentStatus | None = None) -> AnalyticsReport:
    """Summarize a document intake cohort using current workflow data."""
    if date_from and date_to and date_from > date_to:
        raise DocumentError(422, "INVALID_ANALYTICS_PERIOD", "The start date must be on or before the end date.")
    with Session(get_engine()) as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})
        scope = AnalyticsScope(date_from=date_from, date_to=date_to, vendor_id=vendor_id, status=status)
        return report(session, scope, Settings().validation_monetary_tolerance)


@router.get("/vendors", responses=READ_ERRORS)
def analytics_vendors() -> list[AnalyticsVendor]:
    """List the vendor master identities available for report filtering."""
    with Session(get_engine()) as session:
        rows = session.execute(select(Vendor.id, Vendor.vendor_code, Vendor.canonical_name, Vendor.active).order_by(
            Vendor.canonical_name, Vendor.vendor_code,
        )).mappings()
        return [AnalyticsVendor.model_validate(row) for row in rows]
