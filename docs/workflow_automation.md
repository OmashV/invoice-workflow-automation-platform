# Day 07 n8n workflow automation

Compose runs n8n Community Edition from the official `docker.n8n.io/n8nio/n8n:3.7.6` image. The editor and webhook bind to `127.0.0.1:5678`, and n8n keeps its owner account, SQLite database, workflow versions, and execution history in the `n8n_data` volume. It calls FastAPI at `http://api:8000` on the Compose network. PostgreSQL continues to hold the invoice workflow, audit records, and approval decisions. Both n8n and the workflow use `Asia/Colombo`. [Official n8n 3.7.6 release](https://github.com/n8n-io/n8n/releases/tag/n8n%403.7.6)

## Import and publish

1. From the repository root, run `docker compose up -d --build --wait`, then `docker compose exec -T api python -m alembic upgrade head` to apply the current schema.
2. Open `http://localhost:5678` and complete the local n8n owner-account setup or sign in with your existing owner account.
3. Create a workflow. In the editor's top-right **⋯** menu, choose **Import from File** and select `workflows/invoice_automation.json`. Save the imported workflow.
4. Click **Publish** so the minute schedule and production webhook are registered. The production address is `http://localhost:5678/webhook/invoice-automation` and accepts `POST`. **Execute workflow** runs the Manual Trigger in the editor. [n8n workflow import and export](https://docs.n8n.io/workflows/export-import/) · [n8n webhook publishing](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook/workflow-development/)

Publishing starts the recurring workflow. The schedule can submit previously validated invoices from the existing backlog for human approval. The webhook accepts an optional `document_ids` array of up to 25 UUIDs to scope a run. An omitted array selects the ordinary bounded queue. An empty array selects zero documents. The webhook returns HTTP `202` and the n8n execution ID before processing begins.

## Workflow

```mermaid
flowchart TD
    S[Minute schedule] --> W[Select bounded work]
    M[Manual run] --> W
    H[Published POST webhook] --> A[Return 202 and execution ID] --> W
    W --> L[Process one document at a time]
    L --> E{Refresh extraction status}
    E -->|Received or eligible retry| X[POST extraction]
    E -->|Skip extraction| V{Refresh validation status}
    X -->|Success| V
    V -->|Extracted| Y[POST validation]
    V -->|Skip validation| P{Refresh submission status}
    Y -->|Success| P
    P -->|Validated| Z[POST submit for approval]
    P -->|Skip submission| F[Read final status]
    X -->|Failure| R[Report failed action]
    Y -->|Failure| R
    Z -->|Failure| R
    Z -->|Success| F
    R --> F
    F --> L
    L -->|Batch finished| Q[Save execution summary]
```

| Nodes | Responsibility |
| --- | --- |
| **Every Minute**, **Run Manually**, **Invoice Automation Webhook**, **Acknowledge Webhook** | Trigger the same workflow. The webhook acknowledges asynchronously. |
| **Select Bounded Work**, **Work Request Succeeded?**, **Any Documents?** | Call `POST /api/v1/automation/work` to recover abandoned claims and select eligible IDs. A failed list request ends the run with an error. An empty list produces a no-work summary. |
| **Split Work Items**, **Process Documents Sequentially** | Expand the bounded list and process one invoice at a time within an execution. |
| **Refresh Before Extraction**, **Refresh Before Validation**, **Refresh Before Submission** | Read `GET /api/v1/automation/documents/{id}` before each action to check the current status and eligibility. |
| **Extract Invoice**, **Validate Invoice**, **Submit for Human Approval** | Call the existing `extract`, `validate`, and `submit-for-approval` REST endpoints. The extraction node uses `retry=true` only for eligible retry work. |
| **Record Extraction Failure**, **Record Validation Failure**, **Record Submission Failure** | Report the HTTP status and safe error code against the observed document revision. A successful validation can return `NEEDS_REVIEW`, which is a business outcome. |
| **Read Final Status**, **Document Result**, **Collect Document Results**, **Execution Summary** | Summarize document IDs, end states, safe audit events, and recovery counts in n8n. Open **Executions** and select a run to view its summary. |

The actor is `n8n-invoice-automation`. Existing extraction, validation, and approval-request events carry the n8n execution ID. FastAPI returns compact status responses for these automation calls, and failure reports contain status codes and audit metadata. The workflow leaves `NEEDS_REVIEW` in the review queue and `PENDING_APPROVAL` with a human approver. `APPROVED`, `REJECTED`, and `DUPLICATE` stay terminal. The workflow has no final decision node, and FastAPI rejects final decisions marked as automated or using the reserved automation actor.

## Retries, recovery, and limits

| `.env` setting | Default | Effect |
| --- | --- | --- |
| `AUTOMATION_BATCH_SIZE` | `10` | Maximum work items per run, configurable from 1 to 25. |
| `AUTOMATION_RETRY_LIMIT` | `2` | Additional retries after the first failure. Extraction counts actual attempts. Other failures count reports per current workflow revision. |
| `AUTOMATION_RETRY_DELAY_SECONDS` | `60` | Minimum delay after a recorded failure or recovered extraction. |
| `AUTOMATION_STALE_PROCESSING_SECONDS` | `1800` | Minimum age of both the processing state and the open attempt before a recovery check. Minimum configurable value is 600 seconds. |

HTTP nodes retry a transport error once. For reported HTTP timeouts, rate limits, and selected server errors, the next run can retry within the budget. OCR timeouts, transient OCR errors, extraction persistence failures, and recovered claims are eligible for automated extraction retries when the budget permits. Missing or unreadable originals, unsupported inputs, and other permanent extraction failures stay `FAILED`. A permanent failure during validation or submission is parked until the workflow revision changes. An explicit human revalidation refreshes the revision for a validated invoice. Existing manual extraction retries remain available.

An extraction worker holds a PostgreSQL advisory lease for the entire attempt. Recovery requires a stale open attempt and acquisition of that same lease. It locks the document, closes the old attempt as failed, and records `EXTRACTION_RECOVERED`. A later claim receives a new attempt ID. Completion requires the current open attempt ID, so a worker that lost its connection and lease cannot overwrite a recovered or replaced attempt. `EXTRACTION_RETRIED` links each retry with its previous attempt. Overlapping n8n runs can select the same invoice, and the backend's claims and transaction guards control the writes.

The stack is a local simulation. The editor retains owner authentication and the webhook is reachable by local callers. Automated API identity headers are for attribution, and do not authenticate an operator. The workflow expects caller-supplied webhook data to consist only of document IDs. Execution history is retained for seven days, subject to n8n's execution pruning. An outage that prevents writing a failure report can only be retried by a later trigger. Recovery needs a reachable PostgreSQL connection, and a worker that still owns its database lease remains protected until it finishes or exits.

## Run the synthetic demo

The demo generates two deterministic PDFs with separate Day 07 invoice numbers, uploads them through intake, and triggers the published webhook. It polls FastAPI until the valid invoice reaches `PENDING_APPROVAL` and the total-mismatch invoice reaches `NEEDS_REVIEW`. It reports the webhook execution ID and any observed stage events, and checks that prior approvals and rejections are preserved. Repeating it reuses the same uploaded files. The original benchmark fixtures are separate.

```powershell
docker compose exec -T api python -m scripts.verify_automation --expected-db invoice_workflow --capture-baseline /tmp/day07-before.json
docker compose exec -T api python -m scripts.demo_automation --api-url http://127.0.0.1:8000 --n8n-url http://n8n:5678 --confirm-synthetic-demo
docker compose exec -T api python -m scripts.verify_automation --expected-db invoice_workflow --baseline /tmp/day07-before.json
```

The verifier uses a read-only database snapshot. It checks the demo routing and audit trails, counts successful extraction attempts, looks for automated final decisions, and matches the 46 original benchmark documents by SHA-256. The optional baseline additionally compares storage references and extraction records from before the demo. Use `--input-dir /tmp/invoice-fixtures` to read the existing benchmark manifest instead of regenerating it. Run verification before a human decides either Day 07 demonstration invoice if you want to verify its initial routing.

## Pause automation and run tests

Unpublish the workflow in the n8n editor to pause its schedule and production webhook. Running executions may still finish. To stop the n8n service entirely while retaining its data, run `docker compose stop n8n`.

Create the dedicated test database using the [test setup](testing_and_ci.md) before running the full backend suite. The [release check](release_checklist.md) reads stored automation evidence and local service readiness without triggering n8n.

```powershell
docker compose exec -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
```
