import argparse
import json
from dataclasses import asdict, dataclass, field

from pydantic import ValidationError
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db import get_engine
from app.document_errors import StorageIntegrityError
from app.document_storage import STAGING_DIRECTORY, DocumentStorage
from app.models import Document


@dataclass
class StorageReport:
    documents_checked: int = 0
    valid_documents: int = 0
    document_errors: list[str] = field(default_factory=list)
    orphan_files: list[str] = field(default_factory=list)
    staging_files: list[str] = field(default_factory=list)
    scan_errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any((self.document_errors, self.orphan_files, self.staging_files, self.scan_errors))


def verify_storage(connection: Connection, storage: DocumentStorage, expected_db: str) -> StorageReport:
    actual_db = connection.scalar(text("SELECT current_database()"))
    if actual_db != expected_db:
        raise ValueError(f"Expected database {expected_db!r}, connected to {actual_db!r}.")

    report = StorageReport()
    referenced = set()
    rows = connection.execute(select(Document.id, Document.storage_key, Document.file_size_bytes, Document.sha256))
    for row in rows:
        report.documents_checked += 1
        referenced.add(row.storage_key)
        try:
            storage.verify_file(row.storage_key, row.file_size_bytes, row.sha256)
        except StorageIntegrityError as error:
            report.document_errors.append(f"{row.id}: {error}")
        except (OSError, RuntimeError):
            report.document_errors.append(f"{row.id}: could not read stored file")
        else:
            report.valid_documents += 1

    def scan_failed(error: OSError) -> None:
        report.scan_errors.append(f"Could not scan a storage directory ({type(error).__name__})")

    for directory, _, files in storage.root.walk(on_error=scan_failed):
        for name in files:
            path = directory / name
            key = path.relative_to(storage.root)
            if key.parts[0] == STAGING_DIRECTORY:
                report.staging_files.append(key.as_posix())
            elif key.as_posix() not in referenced:
                report.orphan_files.append(key.as_posix())

    for entries in (report.document_errors, report.orphan_files, report.staging_files, report.scan_errors):
        entries.sort()
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Check document storage and report integrity problems without changing data.")
    parser.add_argument("--expected-db", required=True)
    args = parser.parse_args()
    try:
        with get_engine().connect() as connection:
            report = verify_storage(connection, DocumentStorage(Settings().document_storage_root), args.expected_db)
    except ValidationError:
        parser.exit(1, "Storage verification failed: check the application configuration.\n")
    except ValueError as error:
        parser.exit(1, f"Storage verification failed: {error}\n")
    except (SQLAlchemyError, OSError, RuntimeError):
        parser.exit(1, "Storage verification failed: check the database connection and storage configuration.\n")

    print(json.dumps({"ok": report.ok, **asdict(report)}, indent=2))
    if not report.ok:
        parser.exit(1)


if __name__ == "__main__":
    main()
