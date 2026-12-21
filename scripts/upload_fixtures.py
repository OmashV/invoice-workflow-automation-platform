import argparse
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from uuid import UUID

import httpx

from app.document_storage import file_digest
from app.file_validation import EXTENSION_TYPES


@dataclass
class UploadSummary:
    attempted: int = 0
    created: int = 0
    duplicates: int = 0
    failures: int = 0
    errors: list[str] = field(default_factory=list)


def fixture_path(root: Path, value: str) -> Path:
    relative = PurePosixPath(value)
    if len(relative.parts) != 2 or relative.parts[0] != "documents" or "\\" in value or ":" in value:
        raise ValueError("Expected a relative path under documents/")
    path = (root / value).resolve()
    if not path.is_relative_to(root / "documents") or not path.is_file():
        raise ValueError("Fixture path is missing or leaves documents/")
    return path


def upload_fixtures(client: httpx.Client, input_dir: Path, api_url: str) -> UploadSummary:
    root = input_dir.resolve()
    summary = UploadSummary()
    ids_by_digest: dict[str, UUID] = {}
    digests_by_id: dict[UUID, str] = {}
    with (root / "ground_truth.jsonl").open(encoding="utf-8") as manifest:
        for line in manifest:
            summary.attempted += 1
            try:
                record = json.loads(line)
                path = fixture_path(root, record["relative_filename"])
                with path.open("rb") as stream:
                    _, digest = file_digest(stream)
                    stream.seek(0)
                    response = client.post(
                        f"{api_url.rstrip('/')}/api/v1/documents",
                        files={"file": (path.name, stream, EXTENSION_TYPES[path.suffix.lower()])},
                    )
                if response.status_code not in (200, 201):
                    summary.errors.append(f"Record {summary.attempted}: HTTP {response.status_code}")
                    continue
                data = response.json()
                duplicate = response.status_code == 200
                document_id = UUID(data["document_id"])
                if data["sha256"] != digest or data["is_duplicate"] is not duplicate:
                    raise ValueError("Response hash or duplicate flag differs")
                if ids_by_digest.get(digest, document_id) != document_id or digests_by_id.get(document_id, digest) != digest:
                    raise ValueError("Response document ID does not match previous uploads")
                ids_by_digest[digest] = document_id
                digests_by_id[document_id] = digest
                if duplicate:
                    summary.duplicates += 1
                else:
                    summary.created += 1
            except (OSError, ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError, httpx.InvalidURL) as error:
                summary.errors.append(f"Record {summary.attempted}: invalid upload or response ({type(error).__name__})")

    summary.failures = len(summary.errors)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload fixture documents through the HTTP ingestion API.")
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--expected-created", type=int)
    parser.add_argument("--expected-duplicates", type=int)
    args = parser.parse_args()
    try:
        with httpx.Client(timeout=30.0, trust_env=False) as client:
            summary = upload_fixtures(client, args.input_dir, args.api_url)
    except (OSError, ValueError):
        parser.exit(1, "Fixture upload failed: check the manifest path and encoding.\n")

    print(json.dumps(asdict(summary), indent=2))
    if not summary.attempted or summary.failures:
        parser.exit(1, "Fixture upload failed: empty manifest or unsuccessful uploads.\n")
    if args.expected_created is not None and args.expected_created != summary.created:
        parser.exit(1, f"Expected {args.expected_created} new documents, received {summary.created}.\n")
    if args.expected_duplicates is not None and args.expected_duplicates != summary.duplicates:
        parser.exit(1, f"Expected {args.expected_duplicates} duplicates, received {summary.duplicates}.\n")


if __name__ == "__main__":
    main()
