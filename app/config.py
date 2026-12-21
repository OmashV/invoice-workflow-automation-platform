from pathlib import Path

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
