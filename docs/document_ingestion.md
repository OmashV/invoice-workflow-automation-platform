# Day 03 document ingestion

The local FastAPI service accepts one multipart file, validates and hashes its original bytes, and stages it on the document filesystem. PostgreSQL registers the document and its audit event in the same transaction. Reads return metadata or download the verified original. Use the current Alembic head when starting the full stack.

## API contract

Use `http://127.0.0.1:8001` from Windows and `http://127.0.0.1:8000` inside the API container.

| Endpoint | Success behavior |
| --- | --- |
| `POST /api/v1/documents` | Accepts one multipart part named `file`. Returns HTTP 201 for a new document or HTTP 200 for exact bytes already registered. |
| `GET /api/v1/documents` | Returns `items`, `limit`, and `offset`. `limit` defaults to 25 and permits 1–100. `offset` defaults to 0 and permits 0–1,000,000. Optional `status` matches an existing workflow status. Results are ordered by newest `received_at`, then descending document UUID. |
| `GET /api/v1/documents/{document_id}` | Returns HTTP 200 with metadata or HTTP 404 for an unknown UUID. |
| `GET /api/v1/documents/{document_id}/file` | Verifies the stored size and hash, then returns HTTP 200 with the registered MIME type and a safe `Content-Disposition: attachment` filename. An unknown UUID returns HTTP 404. |

Metadata fields are `document_id`, `original_filename`, `sha256`, `file_size` in bytes, `content_type`, `status`, and `received_at`. The upload response also has `is_duplicate`. For a duplicate, its ID, filename, workflow status, and timestamps come from the existing document. HTTP responses omit storage keys and filesystem paths.

Application errors use `{"error":{"code":"…","message":"…"}}`.

| HTTP | Error codes |
| --- | --- |
| 400 | `INVALID_MULTIPART`, `UPLOAD_INTERRUPTED`, `INVALID_FILENAME`, `EMPTY_FILE` |
| 404 | `DOCUMENT_NOT_FOUND` |
| 413 | `FILE_TOO_LARGE`, `PDF_PAGE_LIMIT`, `IMAGE_PIXEL_LIMIT` |
| 415 | `MULTIPART_REQUIRED`, `UNSUPPORTED_FORMAT`, `FILE_TYPE_MISMATCH` |
| 422 | `INVALID_REQUEST`, `INVALID_PDF`, `INVALID_IMAGE`, `ENCRYPTED_PDF` |
| 500 | `DOCUMENT_SERVICE_ERROR` |
| 503 | `STORAGE_INTEGRITY_ERROR`, `STORAGE_UNAVAILABLE`, `DATABASE_UNAVAILABLE` |

## File validation and configuration

Accepted formats are PDF (`.pdf`), PNG (`.png`), and JPEG (`.jpg`, `.jpeg`). Extension matching is case-insensitive. A filename must be a plain basename of at most 255 UTF-8 bytes. Paths, control characters, reserved Windows filenames, and unsafe filename punctuation are rejected. The detected signature must match the extension. The multipart MIME declaration is advisory. The service stores the detected MIME type.

`pypdf` checks the PDF structure and page tree. PDFs that require an unavailable password or encryption implementation are rejected. Pillow checks image structure and decodes frames within the pixel limit. A file with incorrect invoice data can still be ingested if the file structure is valid. The multipart request has a bounded allowance for form headers and boundaries, and the uploaded file is copied and hashed in 256 KiB chunks. Large parts spool to disk. Normal completion and handled errors close uploads and remove staging files.

| Environment variable | Default |
| --- | --- |
| `DOCUMENT_STORAGE_ROOT` | `/var/lib/invoice-platform/documents` |
| `DOCUMENT_MAX_FILE_BYTES` | `20971520` (20 MiB) |
| `DOCUMENT_MAX_PDF_PAGES` | `25` |
| `DOCUMENT_MAX_IMAGE_PIXELS` | `25000000` (cumulative decoded pixels for a multi-frame image) |

These are local application checks. Internet-facing deployment requires additional security controls and separate malware scanning. The Compose port is bound to `127.0.0.1`, and the application has no authentication.

## Storage and transaction behavior

Compose mounts the `invoice_documents` named volume at `/var/lib/invoice-platform`. The image initializes this directory for the non-root application account, UID `10001`. A custom Compose storage root should be a directory within that mount. The default root contains `.staging` and digest prefix directories. Physical keys look like `ab/abcdef...1234.pdf`. PNG and JPEG use their corresponding canonical extensions. Only the relative key is written to PostgreSQL. Storage resolution rejects symbolic links and paths that leave the configured root.

An `INSERT … ON CONFLICT DO NOTHING` uses the existing unique SHA-256 constraint to choose one request to register a new document. The winning transaction publishes the completed, synced staging file using an atomic hard link that fails if the target already exists. A pre-existing target can be reused after its size and SHA-256 match the upload. The service adds `DOCUMENT_RECEIVED` and commits it with the new row in status `RECEIVED`. A competing transaction sees the committed row, verifies the referenced file, and records `DOCUMENT_DUPLICATE_UPLOAD`. A missing or damaged original returns HTTP 503 and leaves the document and audit history intact.

The filesystem and database commit separately. If a database transaction rolls back after publication, the retained blob can become an orphan. Retaining it avoids deleting bytes that a successful request may reference. A retry can adopt a matching orphan. An abrupt process exit can also leave a staging file. Run the read-only verifier while uploads are idle to avoid transient orphan or staging reports. It lists invalid document references, unreferenced files, and leftover staging files. Review the findings against current database references and backups before any manual cleanup.

Both audit events store the document ID, event type, timestamp, the `local-upload` actor, and the validated incoming filename in JSONB metadata. Rejections and service failures produce structured logs with an event and safe error code. Invoice rows and extraction attempts are outside the ingestion transaction.

## Verification and fixture upload

Run the suite against the dedicated database described in [testing and CI](testing_and_ci.md). Tests check the actual database name before writes, run each committing ingestion test in its own temporary schema, and use temporary directories for storage. The end-to-end batch test exercises all 50 files through the HTTP API and expects 46 new documents and four duplicates.

```powershell
docker compose up --build --wait
docker compose exec -T -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
docker compose exec -T api python -m alembic check
docker compose exec -T api python -m scripts.verify_storage --expected-db invoice_workflow
```

The fixture generator writes to container-local `/tmp`. To populate a clean development store, generate the fixtures and explicitly start the batch. The script reads file paths from the manifest, sends only the actual multipart files, verifies returned hashes and document IDs, and exits nonzero when a request fails or the observed counts differ from the supplied expectations.

```powershell
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures
docker compose exec -T api python -m scripts.upload_fixtures --input-dir /tmp/invoice-fixtures --api-url http://127.0.0.1:8000 --expected-created 46 --expected-duplicates 4
docker compose exec -T api python -m scripts.verify_storage --expected-db invoice_workflow
```
