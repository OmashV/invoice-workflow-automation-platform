import json
import logging

from fastapi import FastAPI, Response, status
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.db import check_database

APP_NAME = "Intelligent Invoice Processing & Business Workflow Automation Platform"
APP_VERSION = "0.1.0"

logger = logging.getLogger(__name__)

app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    summary="Backend API for invoice processing and approval workflows",
    description="Day 01 provides service metadata, API liveness, and PostgreSQL readiness checks.",
    openapi_tags=[
        {"name": "Service", "description": "Service identity and version."},
        {"name": "Health", "description": "API liveness and database readiness."},
    ],
)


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
