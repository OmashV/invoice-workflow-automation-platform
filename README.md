# Intelligent Invoice Processing & Business Workflow Automation Platform

## Objective

Build a backend that takes invoices from intake through validation, approval, and export, with a record of the decisions made along the way.

## Business problem

Finance teams often retype invoice details, chase approvals across email, and reconcile invoice status manually. A shared workflow can reduce duplicate work and give reviewers a clear record of each invoice and its approval status.

## Technology stack

Day 01 uses Python 3.12 in a Linux container, FastAPI, Uvicorn, PostgreSQL 16, SQLAlchemy 2.x, Psycopg 3, Pydantic Settings, Pytest, and Docker Compose. The development workflow uses Cursor, Docker Desktop, and GitHub Desktop on Windows. Alembic is planned for schema migrations when the first invoice models are introduced.

## Day 01 startup

Start Docker Desktop in Linux container mode. Open this repository in Cursor and run the following in its PowerShell terminal.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up --build --wait
docker compose ps
Invoke-RestMethod http://127.0.0.1:8001/
Invoke-RestMethod http://127.0.0.1:8001/health/live
Invoke-RestMethod http://127.0.0.1:8001/health
docker compose exec api python -m pytest -q
```

Open the [interactive API docs](http://127.0.0.1:8001/docs) in your browser. `.env.example` contains local development placeholders. Keep `.env` local and review changes in GitHub Desktop before committing. Use `docker compose stop` to stop the local services and retain their data.

## Current status

| Endpoint | Day 01 behavior |
| --- | --- |
| `GET /` | Returns the application name and version `0.1.0`. |
| `GET /health/live` | Returns HTTP 200 when the API can respond. |
| `GET /health` | Runs `SELECT 1` and returns HTTP 200 on success or HTTP 503 when PostgreSQL is unavailable. |

The PostgreSQL data directory uses a named volume. Pytest exercises the endpoint behavior without writing to a database. Invoice processing and approval workflows are planned for later milestones.

See [architecture](docs/architecture.md) and [project scope](docs/project_scope.md) for details.
