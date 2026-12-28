# Intelligent Invoice Processing & Business Workflow Automation Platform

## Objective

Build a backend that takes invoices from intake through validation, approval, and export, with a record of the decisions made along the way.

## Business problem

Finance teams often retype invoice details, chase approvals across email, and reconcile invoice status manually. A shared workflow can reduce duplicate work and give reviewers a clear record of each invoice and its approval status.

## Technology stack

The project uses Python 3.12 in a Linux container, FastAPI, Uvicorn, PostgreSQL 16, SQLAlchemy 2.x, Psycopg 3, Pydantic Settings, Pytest, and Docker Compose. It uses Alembic for migrations, ReportLab, Pillow, pypdf, and pypdfium2 for synthetic fixtures, and HTTPX for the fixture upload command.

## Local startup and database setup

Start Docker Desktop in Linux container mode. Open this repository in Cursor and run the following in its PowerShell terminal.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build --wait
docker compose ps
docker compose exec api python -m alembic upgrade head
docker compose exec api python -m alembic current
docker compose exec api python -m alembic check
docker compose exec api python -m scripts.seed_vendors --expected-db invoice_workflow
Invoke-RestMethod http://127.0.0.1:8001/
Invoke-RestMethod http://127.0.0.1:8001/health/live
Invoke-RestMethod http://127.0.0.1:8001/health
docker compose exec api python -m pytest -q
```

Open the [interactive API docs](http://127.0.0.1:8001/docs) in your browser. `.env.example` contains local development placeholders. Keep `.env` local and review changes in GitHub Desktop before committing. Use `docker compose stop` to stop the local services and retain their data.

The seed adds eight fictional vendors and leaves existing records in place. Repeating the command inserts zero additional vendors. Day 03 uses the existing Alembic revision and records original documents and upload events.

## Ingest and retrieve documents

The local API accepts PDF, PNG, and JPEG files on `POST /api/v1/documents`. It returns HTTP 201 for a new file and HTTP 200 when the same bytes already belong to a document. The `invoice_documents` volume persists originals under `/var/lib/invoice-platform/documents` by default. Upload limits and the storage root are configurable through `.env`.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/documents` | Upload one multipart field named `file` |
| `GET` | `/api/v1/documents` | List documents with `limit`, `offset`, and optional `status` |
| `GET` | `/api/v1/documents/{document_id}` | Read metadata |
| `GET` | `/api/v1/documents/{document_id}/file` | Download the original attachment |

The Compose API is bound to localhost and designed for local use. See the [Day 03 ingestion guide](docs/document_ingestion.md) for validation rules, error codes, storage behavior, and recovery details.

## Extract stored invoices

Day 04 reads each PDF page for native text and uses local Tesseract for unusable pages and image invoices. The API stores the original extraction payload, an invoice candidate, and its line items. Apply the migration at revision `20261222_0002` before extracting. Tesseract and English language data are installed in the Docker image.

```powershell
docker compose up --build --wait
docker compose exec -T api python -m alembic upgrade head
docker compose exec -T api python -m alembic current
docker compose exec -T api tesseract --version
```

Use `POST /api/v1/documents/{document_id}/extract` to process one document and `GET /api/v1/documents/{document_id}/extraction` to read its latest result and candidate. A failed document requires `?retry=true`. When ready, run the batch manually and evaluate the persisted results against the synthetic manifest.

```powershell
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/evaluation-fixtures
docker compose exec -T api python -m scripts.process_documents --api-url http://127.0.0.1:8000 --status RECEIVED
docker compose exec -T api python -m scripts.evaluate_extraction --input-dir /tmp/evaluation-fixtures --expected-db invoice_workflow --output-dir /tmp/extraction-report
```

See the [Day 04 extraction guide](docs/invoice_extraction.md) for configuration, retry behavior, metric definitions, and known limitations.

## Validate extracted invoices

Day 05 matches vendors, checks invoice fields and arithmetic, and routes incomplete, inconsistent, or duplicate invoices to `NEEDS_REVIEW`. Invoices with no findings requiring review move to `VALIDATED`. Validation preserves original extraction data and records issues and audit events.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/documents/{document_id}/validate` | Validate an invoice or revalidate with `?revalidate=true` |
| `GET` | `/api/v1/documents/{document_id}/validation` | Read the latest result, optionally including issue history |
| `GET` | `/api/v1/validation/issues` | Filter and page through validation issues |

Apply migration `20261228_0003` before using these endpoints. When ready to validate development invoices, run the following batch. See the [Day 05 validation guide](docs/business_validation.md) for the rules, configuration, and read-only verification commands.

```powershell
docker compose exec -T api python -m scripts.validate_documents --api-url http://127.0.0.1:8000 --status EXTRACTED
```

## Review and approve invoices

Day 06 adds the review queue, audited corrections with automatic revalidation, explicit business duplicate resolution, and a synthetic submission and decision workflow. Apply migration `20261228_0004` before using these endpoints.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/v1/review/queue` | List and filter invoices that need review |
| `GET`, `PATCH` | `/api/v1/documents/{document_id}/review` | Inspect the original extraction or correct the versioned candidate |
| `POST` | `/api/v1/documents/{document_id}/resolve-duplicate` | Select the canonical invoice and archive its matched copies |
| `POST` | `/api/v1/documents/{document_id}/submit-for-approval` | Submit a validated invoice |
| `POST` | `/api/v1/documents/{document_id}/decision` | Approve or reject a pending invoice |
| `GET` | `/api/v1/documents/{document_id}/approvals` | Read the submission and decisions |

The demo uses simulated finance identities and requires explicit confirmation. The [Day 06 guide](docs/review_and_approval.md) covers the workflow, API payloads, and read-only verification commands.

## Orchestrate with n8n

Day 07 adds self-hosted n8n Community Edition 3.7.6 at `http://localhost:5678`. Sign in with your local n8n owner account, import `workflows/invoice_automation.json`, and publish it from the editor. The workflow runs every minute and also accepts manual and webhook triggers. It extracts, validates, and submits eligible invoices for human approval, including previously validated invoices.

The [Day 07 guide](docs/workflow_automation.md) covers exact import steps, the workflow diagram, retries, pausing, and the repeatable synthetic demo. The n8n volume keeps its own SQLite data and execution history.

## Use the business dashboard and local email inbox

Day 08 adds the Streamlit invoice application at `http://localhost:8501` and the Mailpit inbox at `http://localhost:8025`. Apply migration `20261228_0005` before using the notification outbox. Streamlit provides live invoice overview, uploads, document search, human review, approval, audit history, and notification status through FastAPI.

Import and publish `workflows/invoice_notifications.json` as a second workflow in n8n. It delivers local synthetic notifications from committed audit events. The [dashboard guide](docs/user_interface.md) covers navigation and UI tests. The [notification guide](docs/notification_workflow.md) covers workflow import, retries, the demonstration, and inbox verification.

## Analyze invoice and workflow performance

Day 09 adds the Streamlit **Analytics** page with live, filterable financial and operational metrics and CSV exports. The [analytics guide](docs/business_analytics.md) defines the metrics and shows how to reconcile the API against PostgreSQL. The [extraction optimization guide](docs/extraction_optimization.md) documents the offline candidate, its benchmark reports, and the current production parser.

## Generate and verify fixtures

```powershell
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures-repeat
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures --compare-dir /tmp/invoice-fixtures-repeat
```

The dataset has 50 invoices and 46 unique file hashes across text PDFs, scanned PDFs, PNGs, and JPEGs. Each run also writes the ground-truth manifest and summary. See [Synthetic invoice dataset](docs/synthetic_dataset.md) for the case counts, split, and rounding rules.

When ready to populate the development document store, run the batch manually. The expected counts below are for a fresh document store. A second full run against the same store expects 0 new documents and 50 duplicates.

```powershell
docker compose exec -T api python -m scripts.upload_fixtures --input-dir /tmp/invoice-fixtures --api-url http://127.0.0.1:8000 --expected-created 46 --expected-duplicates 4
docker compose exec -T api python -m scripts.verify_storage --expected-db invoice_workflow
```

## Run the PostgreSQL integration tests

Create `invoice_workflow_test` if needed, then opt in to the complete suite. `INVOICE_TEST_DATABASE` supplies the test name, and the suite overrides `POSTGRES_DB` with that value. Before migration or test inserts, it checks the connected database name. Day 02 schema tests roll back their transaction. Day 03 integration tests commit in a schema created for each test, drop that schema on teardown, and store bytes in Pytest temporary directories.

```powershell
@'
SELECT 'CREATE DATABASE invoice_workflow_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'invoice_workflow_test')
\gexec
'@ | docker compose exec -T postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U ${POSTGRES_USER} -d postgres'

docker compose exec -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
```

Running `python -m pytest -q` without the test database variable runs the health, fixture, and database-independent ingestion tests and skips PostgreSQL integration tests.

## Current status

| Endpoint | Day 01 behavior |
| --- | --- |
| `GET /` | Returns the application name and version `0.1.0`. |
| `GET /health/live` | Returns HTTP 200 when the API can respond. |
| `GET /health` | Runs `SELECT 1` and returns HTTP 200 on success or HTTP 503 when PostgreSQL is unavailable. |

PostgreSQL and original documents use separate named volumes.

See the [database design](docs/database_design.md), [architecture](docs/architecture.md), and [project scope](docs/project_scope.md) for details.
