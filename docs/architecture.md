# Day 01 architecture

```mermaid
flowchart LR
    Windows["Windows host<br/>PowerShell or browser"]
    subgraph Docker["Docker Desktop · Linux containers"]
        API["api<br/>Uvicorn + FastAPI · port 8000"]
        Postgres["postgres<br/>PostgreSQL 16 · port 5432"]
        Volume[("postgres16_data")]
        API -->|"SQLAlchemy + Psycopg · SELECT 1"| Postgres
        Postgres -->|"Database files"| Volume
    end
    Windows -->|"HTTP · 127.0.0.1:8001"| API
```

## Component responsibilities

| Component | Responsibility |
| --- | --- |
| `app/main.py` | Defines application metadata, liveness, and readiness endpoints. A failed database check returns a generic HTTP 503 and emits a structured warning without database error details. |
| `app/config.py` | Reads the PostgreSQL host, port, database, username, and password with Pydantic Settings. The password uses `SecretStr` so ordinary settings representations mask it. |
| `app/db.py` | Builds the SQLAlchemy URL from separate values, caches the engine, and checks PostgreSQL with a short-lived connection and `SELECT 1`. |
| `compose.yaml` | Runs `api` and `postgres` on a shared network, publishes only the API to the Windows loopback address, and persists PostgreSQL data in `postgres16_data`. |
| `Dockerfile` | Builds the development API image on Python 3.12 slim, installs pinned dependencies, runs Uvicorn as a non-root user, and probes `/health/live`. |
| `tests/test_health.py` | Exercises the HTTP endpoints through FastAPI’s test client and substitutes the SQLAlchemy engine for database tests. |

Compose waits for PostgreSQL’s TCP `pg_isready` check before starting the API. After startup, `/health/live` can still return HTTP 200 during a database outage while `/health` returns HTTP 503.
