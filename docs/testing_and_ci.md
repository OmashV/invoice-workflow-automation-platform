# Testing and continuous integration

CI runs on pushes and pull requests on a GitHub-hosted Ubuntu 24.04 runner. The [workflow](../.github/workflows/ci.yml) pins Checkout and Upload Artifact to full release SHAs, disables persisted checkout credentials, and requests read-only repository access. It generates a temporary PostgreSQL password and initializes a fresh `invoice_workflow_test` under the runner's isolated Compose project.

The workflow uses [Checkout v7.0.1](https://github.com/actions/checkout/releases/tag/v7.0.1) and [Upload Artifact v7.0.2](https://github.com/actions/upload-artifact/releases/tag/v7.0.2).

| Gate | What runs |
| --- | --- |
| Python lint | Pinned Ruff catches syntax and Pyflakes errors. Test fixture registration accounts for the test-only lint exceptions. |
| Compose and workflow exports | Resolve Compose quietly with the checked-in example settings. Check n8n JSON shape, node links, triggers, local API targets, and credential fields. Existing pytest tests verify the expected workflow operations. |
| Database | Start PostgreSQL 16, apply every Alembic revision, report the current revision, and run `alembic check` for model drift. |
| Backend | Run the complete pytest suite with `INVOICE_TEST_DATABASE=invoice_workflow_test`. |
| UI | Run the Streamlit AppTest suite inside the Streamlit image with mocked API responses. |
| Reports | Upload available backend and UI JUnit XML as `invoice-test-results`, retained for 14 days. |

The CI runner uses clean source, built images, and disposable volumes. Its stages do not deploy the application or import or trigger a workflow in n8n. The workflow validator checks the exported JSON. Verify actual local automation through the release report and the n8n execution history.

## Reproduce locally

Start the Compose stack from the [README](../README.md). Create the dedicated database once if it is missing. In PowerShell:

```powershell
@'
SELECT 'CREATE DATABASE invoice_workflow_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'invoice_workflow_test')
\gexec
'@ | docker compose exec -T postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d postgres'
```

On Bash, use the equivalent heredoc:

```bash
docker compose exec -T postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d postgres' <<'SQL'
SELECT 'CREATE DATABASE invoice_workflow_test'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'invoice_workflow_test')
\gexec
SQL
```

Run the checks on a machine with Python 3.12 and Ruff installed, or use Docker for the test commands:

```bash
python -m pip install ruff==0.15.7
ruff check .
python -m scripts.validate_workflows
docker compose --env-file .env.example config --quiet
docker compose run --rm --no-deps -e POSTGRES_DB=invoice_workflow_test api python -m alembic upgrade head
docker compose run --rm --no-deps -e POSTGRES_DB=invoice_workflow_test api python -m alembic check
docker compose exec -T -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
docker compose exec -T streamlit python -m pytest -q
```

Integration tests check the database name before writes. Schema tests roll back and committing tests use per-test schemas and temporary document directories. An unset test database flag skips PostgreSQL integration tests, so confirm the pytest summary includes the full suite. Use an isolated local Compose project if the working database or volume setup needs to be kept entirely separate from testing.
