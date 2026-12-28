# Intelligent Invoice Processing & Business Workflow Automation Platform

A locally hosted invoice operations system that takes PDFs and images from upload to approval. It combines a Python API, PostgreSQL, native PDF extraction and OCR, n8n orchestration, and a Streamlit dashboard. Approvals use simulated identities, and all email stays in a local Mailpit inbox.

Finance teams often retype invoice details, investigate duplicates manually, and chase approval updates over email. This project puts the original file, extracted values, exceptions, decisions, and delivery history in one workflow. It demonstrates backend transaction design, data integrity and reporting, document extraction, workflow automation, and analytics.

## What it does

| Area | Implemented behavior |
| --- | --- |
| Backend engineering | Validated multipart intake, content-addressed originals, idempotent upload, workflow claims, versioned review, and audited decisions |
| Document processing | Page-level native PDF text extraction with local Tesseract fallback for scans and images, structured headers and line items, and stored extraction evidence |
| Data engineering | Alembic-managed PostgreSQL schema, reproducible synthetic fixtures, and a benchmark tied to original persisted attempts |
| Automation | Bounded n8n batches, retry and recovery rules, human approval queues, and a PostgreSQL notification outbox |
| Analytics | FastAPI reporting, currency-separated Decimal totals, Streamlit filters and CSV exports, and independent SQL reconciliation |

## Architecture

```mermaid
flowchart LR
    U["Local operator"] --> UI["Streamlit · 8501"]
    U --> DOCS["FastAPI OpenAPI · 8001"]
    UI --> API["FastAPI · api:8000"]
    DOCS --> API
    N8N["n8n schedules and webhooks · 5678"] --> API
    API --> PG[("PostgreSQL 16")]
    API --> FILES[("Original-file volume")]
    API --> OCR["Native PDF text / Tesseract"]
    API --> MAIL["Mailpit SMTP"]
    U --> INBOX["Mailpit inbox · 8025"]
    INBOX --- MAIL
```

```mermaid
flowchart TD
    I["Upload PDF or image"] --> D{"Exact file hash exists?"}
    D -->|"Yes"| EXIST["Return existing document and audit the upload"]
    D -->|"No"| R["Register original · RECEIVED"]
    R --> E["n8n invokes extraction"]
    E -->|"Technical failure"| F["FAILED · bounded retries"]
    F -.-> E
    E -->|"Readable candidate"| V{"Validate fields, totals, vendor and business identity"}
    V -->|"Finding requires review"| H["NEEDS_REVIEW"]
    H -->|"Audited correction"| V
    H -->|"Confirm duplicate copy"| X["DUPLICATE"]
    V -->|"Pass"| P["PENDING_APPROVAL"]
    P --> A{"Human decision"}
    A --> APPROVED["APPROVED"]
    A --> REJECTED["REJECTED"]
    H -.-> NOTIFY["Audit events feed notification outbox and Mailpit"]
    P -.-> NOTIFY
    APPROVED -.-> NOTIFY
    REJECTED -.-> NOTIFY
```

FastAPI owns the data and workflow rules. PostgreSQL links each `document` to its immutable `extraction_attempts`, an editable `invoice` candidate, `invoice_line_items`, and any `validation_issues`. Invoice candidates can reference the vendor master. `approval_requests` and `approval_decisions` hold the simulated decisions. The append-only audit history drives notification materialization, keyed by source event. The document volume stores originals by SHA-256. n8n keeps its own local SQLite state. See the [database design](docs/database_design.md) and [system architecture](docs/architecture.md).

**Stack:** Python 3.12, FastAPI, SQLAlchemy, Psycopg, PostgreSQL 16, Alembic, pypdf, pypdfium2, Pillow, Tesseract, n8n, Mailpit, Streamlit, Altair, pytest, Ruff, Docker Compose, and GitHub Actions.

## Run locally

Install Git and Docker with the Compose v2 plugin. On Windows or macOS, use Docker Desktop with Linux containers. Python and Tesseract are installed inside the project images.

```bash
git clone https://github.com/OmashV/invoice-workflow-automation-platform.git
cd invoice-workflow-automation-platform
test -f .env || cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T api python -m alembic upgrade head
docker compose exec -T api python -m scripts.seed_vendors --expected-db invoice_workflow
```

In PowerShell, use `if (-not (Test-Path .env)) { Copy-Item .env.example .env }` for the copy step. The example contains local placeholders. Keep your actual `.env` outside Git. To stop services and keep their named volumes, use `docker compose stop`.

| Service | Local address |
| --- | --- |
| Invoice operations and analytics | [Streamlit](http://127.0.0.1:8501) |
| API reference | [Swagger UI](http://127.0.0.1:8001/docs), [ReDoc](http://127.0.0.1:8001/redoc), [OpenAPI JSON](http://127.0.0.1:8001/openapi.json) |
| Automation | [n8n editor](http://127.0.0.1:5678) |
| Simulated email | [Mailpit inbox](http://127.0.0.1:8025) |

In n8n, finish the local owner setup. Create one workflow per export, use **Import from File**, select [invoice_automation.json](workflows/invoice_automation.json) and [invoice_notifications.json](workflows/invoice_notifications.json), then save and **Publish** each one. Publication starts their minute schedules. Both also have manual triggers and production POST webhooks. See the [automation guide](docs/workflow_automation.md) and [notification guide](docs/notification_workflow.md).

### Generate sample invoices

```bash
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures
docker compose exec -T api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures
mkdir -p data/fixtures
docker compose cp api:/tmp/invoice-fixtures/. ./data/fixtures/
```

Use the [five-minute demo](docs/demo_guide.md) to upload a clean invoice and one requiring review. The generator produces 50 files with 46 unique hashes, including exact copies and deliberately invalid examples. For the batching and input manifest details, see the [synthetic dataset guide](docs/synthetic_dataset.md).

## Benchmark and verification

The benchmark scored the same 46 unique synthetic documents using the originally persisted `1.0.0` attempts and the frozen `1.1.0-candidate.1` parser. Day 04 normalization and exact positional line matching were used for both versions. Parser tuning used 27 development documents, and the held-out set contained 19 documents. Both versions had **100% technical success and expected-present header accuracy**, with zero missing expected header fields.

| Line-item F1 | Baseline | Candidate |
| --- | ---: | ---: |
| All documents | 96.43% | **98.81%** |
| Held-out evaluation | 96.97% | **97.73%** |
| Digital PDFs | 100.00% | 100.00% |
| Scanned PDFs | 92.31% | 94.87% |
| PNG and JPEG | 72.73% | 95.45% |

Precision and recall matched F1 in these groups. On the same machine, mean processing time rose from 422 ms to 484 ms overall and from 800 ms to 1,298 ms for images. The candidate fixed six of nine original line mismatches. This is a small synthetic evaluation and accuracy will vary with invoice layout and scan quality. The baseline remains the default. An explicit `EXTRACTION_PARSER_VERSION` setting can opt a local instance in for new attempts. See [methodology and trade-offs](docs/extraction_optimization.md), the [Day 04 reports](reports/day04/), and [Day 09 comparison](reports/day09/benchmark_summary.json).

The local verification dataset contains 48 registered documents, including two automation examples outside the benchmark. Fifty outbox deliveries matched Mailpit, and all eight analytics sections [reconciled against PostgreSQL](reports/day09/analytics_reconciliation.json).
The final local release check passed all 15 checks. The original file references and 48 extraction attempts matched their pre-release fingerprints.

```bash
docker compose exec -T api python -m scripts.verify_release \
  --expected-db invoice_workflow --api-url http://127.0.0.1:8000 \
  --mailpit-url http://mailpit:8025 --n8n-url http://n8n:5678 \
  --output /tmp/release_verification.json
docker compose cp api:/tmp/release_verification.json ./release_verification.json
```

The verifier checks stored evidence and service health using read-only PostgreSQL transactions, HTTP GETs, and stored file reads. See the [release checklist](docs/release_checklist.md) for how to interpret incomplete checks and the PowerShell command.

## Tests and continuous integration

After creating the dedicated `invoice_workflow_test` database, run:

```bash
docker compose exec -T -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
docker compose exec -T streamlit python -m pytest -q
docker compose --env-file .env.example config --quiet
python -m scripts.validate_workflows
```

GitHub Actions runs on pushes and pull requests. It builds the Docker images, initializes a fresh PostgreSQL test database, checks Alembic and Compose, lints Python, validates the exported n8n JSON, and uploads pytest JUnit reports. This is continuous integration for a locally hosted app. See [testing and CI](docs/testing_and_ci.md) for the initialization and lint commands.

The final local run passed **131 backend tests and 9 Streamlit tests** in a disposable Compose project.

## Screenshots

![Streamlit Analytics workflow tab showing document counts, status distribution, active validation issues and duplicate statistics](docs/screenshots/analytics.jpg)

Live local dashboard populated with synthetic invoice data.

## Repository map

| Path | Contents |
| --- | --- |
| [`app/`](app/) | REST APIs, persistence, extraction, business rules, workflow and analytics |
| [`dashboard/`](dashboard/) | Streamlit operations interface, analytics and UI tests |
| [`alembic/`](alembic/) | PostgreSQL migrations |
| [`workflows/`](workflows/) | Portable n8n workflow exports |
| [`scripts/`](scripts/) | Fixtures, demos, benchmark and read-only verifiers |
| [`tests/`](tests/) | Backend unit, concurrency and PostgreSQL integration tests |
| [`reports/`](reports/) | Synthetic benchmark and reconciliation results |
| [`docs/`](docs/) | Architecture and operating guides |

## Limits and next steps

- The Compose stack binds its web services to loopback. The API and Streamlit are local simulations with caller-supplied audit identities. A hosted deployment would require real authentication, authorization, TLS, and an operational data-handling policy.
- Approval records measure invoice values. The project has no payment execution or accounting-system integration. Mailpit captures synthetic notifications.
- OCR quality depends on layout, text clarity, and skew. Future evaluations should cover more independent layouts, long or wrapped descriptions, and poor-quality scans.
- The outbox is idempotent by source event. An SMTP acknowledgement lost during delivery can still yield a duplicate message. The verifier checks stable message identities against the inbox.

[MIT License](LICENSE)
