from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    postgres_host: str = Field(default="localhost", min_length=1)
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)
    document_storage_root: Path = Path("/var/lib/invoice-platform/documents")
    document_max_file_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    document_max_pdf_pages: int = Field(default=25, gt=0)
    document_max_image_pixels: int = Field(default=25_000_000, gt=0)
    extraction_parser_version: Literal["1.0.0", "1.1.0-candidate.1"] = "1.0.0"
    ocr_language: str = Field(default="eng", pattern=r"^[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*$")
    ocr_pdf_dpi: int = Field(default=300, ge=72, le=600)
    ocr_page_timeout_seconds: float = Field(default=15, gt=0, le=120)
    ocr_max_image_side: int = Field(default=4096, ge=512, le=8192)
    ocr_max_image_pixels: int = Field(default=12_000_000, ge=262_144, le=25_000_000)
    validation_currency: str = Field(default="LKR", pattern=r"^[A-Z]{3}$")
    validation_monetary_tolerance: Decimal = Field(default=Decimal("0.01"), ge=0)
    validation_ocr_confidence_threshold: Decimal = Field(default=Decimal("0.85"), ge=0, le=1)
    automation_batch_size: int = Field(default=10, ge=1, le=25)
    automation_retry_limit: int = Field(default=2, ge=0, le=5)
    automation_retry_delay_seconds: int = Field(default=60, ge=0, le=3600)
    automation_stale_processing_seconds: int = Field(default=1800, ge=600, le=86400)
    notification_max_attempts: int = Field(default=3, ge=1, le=5)
    notification_retry_delay_seconds: int = Field(default=60, ge=0, le=3600)
    notification_smtp_timeout_seconds: float = Field(default=5, gt=0, le=10)
