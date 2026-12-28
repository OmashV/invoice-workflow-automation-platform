import json
import logging

from fastapi import FastAPI, Response, status
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.analytics_routes import router as analytics_router
from app.automation_routes import router as automation_router
from app.db import check_database
from app.document_routes import router as document_router
from app.notification_routes import router as notification_router
from app.portal_routes import router as portal_router
from app.review_routes import router as review_router
from app.validation_routes import router as validation_router

APP_NAME = "Intelligent Invoice Processing & Business Workflow Automation Platform"
APP_VERSION = "0.1.0"

logger = logging.getLogger(__name__)

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    summary="Backend API for invoice processing and approval workflows",
    description="Local invoice document ingestion, retrieval, and service health checks.",
    openapi_tags=[
        {"name": "Service", "description": "Service identity and version."},
        {"name": "Health", "description": "API liveness and database readiness."},
        {"name": "Documents", "description": "Upload, list, and download original invoice files."},
        {"name": "Validation", "description": "Validate extracted invoices and review findings."},
        {"name": "Review and approval", "description": "Correct, resolve and decide invoices in the synthetic workflow."},
        {"name": "Automation", "description": "Retrieve bounded work and handle workflow execution outcomes."},
    ],
)
app.include_router(document_router)
app.include_router(validation_router)
app.include_router(review_router)
app.include_router(automation_router)
app.include_router(analytics_router)
app.include_router(notification_router)
app.include_router(portal_router)


@app.get("/", tags=["Service"], summary="Get application metadata")
def root() -> dict[str, str]:
    return {"name": APP_NAME, "version": APP_VERSION}


@app.get("/health/live", tags=["Health"], summary="Check API liveness")
def liveness() -> dict[str, str]:
    return {"status": "ok"}


@app.get(
    "/health",
    tags=["Health"],
    summary="Check PostgreSQL readiness",
    responses={
        503: {
            "description": "PostgreSQL is unavailable",
            "content": {"application/json": {"example": {"status": "unavailable"}}},
        }
    },
)
def health(response: Response) -> dict[str, str]:
    try:
        check_database()
    except (SQLAlchemyError, ValidationError):
        logger.warning(
            json.dumps({"event": "database_health_check_failed", "level": "warning"})
        )
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable"}

    return {"status": "ok"}
