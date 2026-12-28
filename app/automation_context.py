from typing import Annotated
from uuid import UUID

from fastapi import Header
from pydantic import BaseModel

from app.models import DocumentStatus

AUTOMATION_ACTOR = "n8n-invoice-automation"
EXECUTION_HEADER = "X-Automation-Execution-Id"
EXECUTION_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
ExecutionId = Annotated[str | None, Header(alias=EXECUTION_HEADER, pattern=EXECUTION_PATTERN)]
RequiredExecutionId = Annotated[str, Header(alias=EXECUTION_HEADER, pattern=EXECUTION_PATTERN)]


class AutomationActionResult(BaseModel):
    document_id: UUID
    status: DocumentStatus


def execution_metadata(execution_id: str | None) -> dict[str, str]:
    return {"automation_execution_id": execution_id} if execution_id else {}
