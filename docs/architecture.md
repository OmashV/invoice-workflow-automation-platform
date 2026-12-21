# Invoice workflow architecture through Day 04

```mermaid
flowchart LR
    Windows["Windows host<br/>PowerShell or browser"]
    subgraph Docker["Docker Desktop · Linux containers"]
        API["api<br/>Uvicorn + FastAPI · port 8000"]
        Postgres["postgres<br/>PostgreSQL 16 · port 5432"]
        Volume[("postgres16_data")]
        Originals[("invoice_documents")]
        OCR["Local Tesseract · English"]
        API -->|"SQLAlchemy + Psycopg"| Postgres
        API -->|"Stage, verify, read originals"| Originals
        API -->|"Rasterized pages and uploaded images"| OCR
        Postgres -->|"Database files"| Volume
    end
    Windows -->|"HTTP · 127.0.0.1:8001"| API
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
| `compose.yaml` | Runs `api` and `postgres` on a shared network, publishes the API on the Windows loopback address, and persists PostgreSQL and originals in separate named volumes. |
| `Dockerfile` | Builds the API image on Python 3.12 slim, installs pinned Python dependencies and Debian's Tesseract and English data, runs as a non-root user, and probes `/health/live`. |
| `tests/test_health.py` | Exercises the HTTP endpoints through FastAPI’s test client and substitutes the SQLAlchemy engine for database tests. |

Compose waits for PostgreSQL’s TCP `pg_isready` check before starting the API. After startup, `/health/live` can still return HTTP 200 during a database outage while `/health` returns HTTP 503.
