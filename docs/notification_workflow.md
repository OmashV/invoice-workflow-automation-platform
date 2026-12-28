# Day 08 local email notifications

FastAPI materializes committed workflow audit events into a PostgreSQL notification outbox. n8n invokes materialization and delivery as separate calls. Mailpit 1.35.1 receives simulated SMTP messages at `mailpit:1025`, and its web inbox is available locally at `http://localhost:8025`. The `mailpit_data` volume retains messages and the host publishes only the web port on loopback. Mailpit accepts the four fictional addresses listed below. [Mailpit release](https://github.com/axllent/mailpit/releases/tag/v1.35.1) · [Mailpit runtime options](https://mailpit.axllent.org/docs/configuration/runtime-options/)

```mermaid
flowchart LR
    W[Committed invoice audit event] --> O[PostgreSQL outbox]
    T[n8n schedule, manual run, or webhook] --> M[Materialize eligible events]
    M --> O
    M --> D[Dispatch due notifications]
    O --> D
    D --> I[Local Mailpit SMTP]
    D --> A[Persist delivery state and audit event]
    A --> R[Execution summary]
```

| Notification type | Trigger | Recipient |
| --- | --- | --- |
| `REVIEW_REQUIRED` | Initial validation or revalidation moves an invoice into `NEEDS_REVIEW` | `review@example.invalid` |
| `APPROVAL_REQUESTED` | A validated invoice enters `PENDING_APPROVAL` | `approvals@example.invalid` |
| `INVOICE_APPROVED` | A human approval decision is committed | `finance@example.invalid` |
| `INVOICE_REJECTED` | A human rejection decision is committed | `finance@example.invalid` |
| `PROCESSING_FAILED` | The latest extraction is permanently failed or it has exhausted Day 07's automatic retry budget | `operations@example.invalid` |

Revalidating an invoice that stays in the review queue leaves the original notification intact. Re-entering review from `VALIDATED` can generate a new notification. Decision and submission notices preserve the historical event even if the invoice has since advanced. A database unique constraint on `source_event_id` keeps materialization idempotent, including when a run picks up audit events from before the outbox was installed.

## Start and publish

```powershell
docker compose up -d --build --wait
docker compose exec -T api python -m alembic upgrade head
```

Apply Alembic revision `20261228_0005` before publishing the workflow. Sign in to n8n at `http://localhost:5678`, create a new workflow, and choose **⋯ → Import from File**. Select `workflows/invoice_notifications.json`, save it, and click **Publish**. Keep `Invoice Automation - Day 07` as its own workflow. [n8n workflow import](https://docs.n8n.io/workflows/export-import/)

The notification workflow runs every minute and also supports **Execute workflow** and `POST http://localhost:5678/webhook/invoice-notifications`. Its HTTP nodes materialize at most 100 events through `POST /api/v1/notifications/materialize` and dispatch at most 25 notifications through `POST /api/v1/notifications/dispatch`. It returns a summary after this bounded batch, with counts for materialized, attempted, sent, retry, failed, recovered, and lost claims. A failed API call appears in n8n execution history. Unpublish the notification workflow to pause its scheduled and webhook runs.

## Delivery and recovery

Dispatch claims a due row with `FOR UPDATE SKIP LOCKED`, commits `SENDING`, and releases the transaction before connecting to Mailpit. A short transaction then saves `SENT`, `RETRY`, or `FAILED` and writes a delivery audit event. Each notification records its source event, recipient, document, attempts, timestamps, and safe error code. SMTP responses and confidential invoice fields are excluded from message content and error logs. Emails consist of a workflow subject and document ID.

| Environment setting | Default |
| --- | --- |
| `NOTIFICATION_MAX_ATTEMPTS` | `3` total attempts |
| `NOTIFICATION_RETRY_DELAY_SECONDS` | `60` seconds before another attempt |
| `NOTIFICATION_SMTP_TIMEOUT_SECONDS` | `5` seconds per socket operation |

A stale `SENDING` row can be recovered after its five-minute lease expires. The claim token fences the database update from an earlier worker. SMTP cannot guarantee exactly-once delivery across every crash: a server can accept a message just before a worker loses its connection or fails to record success. A stable `Message-ID` lets the verifier report repeated messages and inbox/outbox discrepancies. Mailpit is a local inbox, with relay and forwarding unconfigured. Its persistent inbox is retained across restarts.

## Demonstration and verification

The demo uses existing synthetic review and approval events, including the two prior human decisions. It triggers the published n8n webhook, checks the corresponding PostgreSQL rows through FastAPI and their messages in Mailpit, then replays the webhook and verifies that already-sent identities are still single deliveries. It checks existing decisions without making approval or rejection requests.

```powershell
docker compose exec -T api python -m scripts.demo_notifications --api-url http://127.0.0.1:8000 --n8n-url http://n8n:5678 --mailpit-url http://mailpit:8025 --confirm-synthetic-demo
docker compose exec -T api python -m scripts.verify_notifications --expected-db invoice_workflow --mailpit-url http://mailpit:8025
```

The verifier checks source and delivery audits, expected recipients, outbox state, message IDs, retry limits, and all four successful demo categories. It uses a read-only PostgreSQL snapshot and Mailpit listing requests. Run verification after the delivery batch settles so the inbox and outbox reflect the same completed attempt. The demo and verifier keep existing inbox messages and business records.

### Refresh an older API container

The API packages both notification modules when the image is built. `docker compose exec` uses the files already inside the running container. If it reports `No module named`, rebuild and replace the API container from the repository root.

```powershell
docker compose up -d --build --no-deps --wait api
docker compose exec -T api python -m scripts.demo_notifications --help
docker compose exec -T api python -m scripts.verify_notifications --help
```

This refresh reuses the existing PostgreSQL and document volumes. Use the startup commands above if Mailpit or Streamlit still needs to be started. Apply migration `20261228_0005` before running the notification workflow.
