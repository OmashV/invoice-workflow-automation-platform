# Invoice workflow architecture

```mermaid
flowchart LR
    Host["Local host<br/>Browser or shell"]
    subgraph Docker["Docker Compose · Linux containers"]
        API["api<br/>Uvicorn + FastAPI · port 8000"]
        UI["streamlit · port 8501"]
        N8N["n8n · port 5678"]
        Inbox["mailpit · port 8025"]
        Postgres["postgres<br/>PostgreSQL 16 · port 5432"]
        Volume[("postgres16_data")]
        Originals[("invoice_documents")]
        OCR["Local Tesseract · English"]
        API -->|"SQLAlchemy + Psycopg"| Postgres
        API -->|"Stage, verify, read originals"| Originals
        API -->|"Rasterized pages and uploaded images"| OCR
        Postgres -->|"Database files"| Volume
        UI -->|"REST and analytics queries"| API
        N8N -->|"Bounded workflow actions"| API
        API -->|"Local SMTP"| Inbox
    end
    Host -->|"HTTP · 127.0.0.1:8001"| API
    Host --> UI
    Host --> N8N
    Host --> Inbox
```

## Component responsibilities

| Component | Responsibility |
| --- | --- |
| `app/main.py` | Defines application metadata, liveness, and readiness endpoints. A failed database check returns a generic HTTP 503 and emits a structured warning without database error details. |
| `app/config.py` | Reads PostgreSQL, ingestion, and OCR settings with Pydantic Settings. The password uses `SecretStr` so ordinary settings representations mask it. |
| `app/db.py` | Builds the SQLAlchemy URL from separate values, caches the engine, and checks PostgreSQL with a short-lived connection and `SELECT 1`. |
| `app/document_routes.py` | Serves ingestion, listing, original-file download, and extraction endpoints. |
| `app/extraction_service.py` | Claims documents atomically, releases the transaction for OCR, and persists candidates, attempts, and audit events. |
| `app/text_extraction.py`, `app/ocr.py`, `app/invoice_parser.py` | Route each PDF page to native text or OCR, preprocess images, and parse readings into a structured invoice candidate. |
| `scripts/evaluate_extraction.py` | Reads attempt snapshots and joins them to the synthetic manifest by SHA-256 to calculate metrics. |
| `app/validation_service.py`, `app/review_service.py`, `app/approval_service.py` | Evaluate business rules; check review versions and duplicates; record human decisions in guarded transactions. |
| `app/notification_service.py` | Materializes the outbox from committed audit events, claims due rows, and sends messages to Mailpit using stable message IDs. |
| `app/analytics_service.py`, `dashboard/invoice_ui` | Build read-only reports from a consistent PostgreSQL snapshot and present REST results in Streamlit. |
| `workflows/` | Exports the invoice and notification workflows. n8n stores its owner, local SQLite data, and execution history on its own volume. |
| `compose.yaml` | Runs the five services, publishes web interfaces on loopback, and keeps database, originals, n8n state, and Mailpit data on separate volumes. |
| `Dockerfile` | Builds the API image on Python 3.12 slim, installs pinned Python dependencies and Debian's Tesseract and English data, runs as a non-root user, and probes `/health/live`. |
| `tests/test_health.py` | Exercises the HTTP endpoints through FastAPI’s test client and substitutes the SQLAlchemy engine for database tests. |

Compose waits for PostgreSQL’s TCP `pg_isready` check before starting the API. After startup, `/health/live` can still return HTTP 200 during a database outage while `/health` returns HTTP 503.
