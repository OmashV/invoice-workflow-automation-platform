# Intelligent Invoice Processing & Business Workflow Automation Platform

## Objective

Build a backend that takes invoices from intake through validation, approval, and export, with a record of the decisions made along the way.

## Business problem

Finance teams often retype invoice details, chase approvals across email, and reconcile invoice status manually. A shared workflow can reduce duplicate work and give reviewers a clear record of each invoice and its approval status.

## Technology stack

The project uses Python 3.12 in a Linux container, FastAPI, Uvicorn, PostgreSQL 16, SQLAlchemy 2.x, Psycopg 3, Pydantic Settings, Pytest, and Docker Compose. Day 02 adds Alembic migrations and uses ReportLab, Pillow, pypdf, and pypdfium2 for invoice fixture generation and verification.

## Local startup and Day 02 database setup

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

The seed adds eight fictional vendors and leaves existing records in place. Repeating the command inserts zero additional vendors. Invoice fixtures are generated into the filesystem for Day 02. Ingestion and database insertion of invoice records begin on Day 03.

## Generate and verify fixtures

```powershell
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures-repeat
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures --compare-dir /tmp/invoice-fixtures-repeat
```

The dataset has 50 invoices and 46 unique file hashes across text PDFs, scanned PDFs, PNGs, and JPEGs. Each run also writes the ground-truth manifest and summary. See [Synthetic invoice dataset](docs/synthetic_dataset.md) for the case counts, split, and rounding rules.

## Run the PostgreSQL integration tests

Create `invoice_workflow_test` if needed, then opt in to the complete suite. `INVOICE_TEST_DATABASE` supplies the test name, and the suite overrides `POSTGRES_DB` with that value. Before migration or test inserts, it checks the connected database name. Every run uses a fresh schema inside a rolled-back transaction.

```powershell
@'
SELECT 'CREATE DATABASE invoice_workflow_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'invoice_workflow_test')
\gexec
'@ | docker compose exec -T postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U ${POSTGRES_USER} -d postgres'

docker compose exec -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
```

Running `python -m pytest -q` without the test database variable runs the Day 01 and fixture tests and skips PostgreSQL integration tests.

## Current status

| Endpoint | Day 01 behavior |
| --- | --- |
| `GET /` | Returns the application name and version `0.1.0`. |
| `GET /health/live` | Returns HTTP 200 when the API can respond. |
| `GET /health` | Runs `SELECT 1` and returns HTTP 200 on success or HTTP 503 when PostgreSQL is unavailable. |

The PostgreSQL data directory uses a named volume. Day 02 adds the eight invoice workflow tables while preserving the Day 01 service and health endpoints.

See the [database design](docs/database_design.md), [architecture](docs/architecture.md), and [project scope](docs/project_scope.md) for details.
