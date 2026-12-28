# Day 06 human review and approval

The review workflow uses the existing validation rules to correct extracted invoices, confirm business duplicates, and record simulated approval decisions. Reviewer and approver names are supplied by the caller. The [notification workflow](notification_workflow.md) captures selected committed events in a local inbox.

```mermaid
stateDiagram-v2
    [*] --> EXTRACTED
    EXTRACTED --> NEEDS_REVIEW: Validation finds an issue
    EXTRACTED --> VALIDATED: Validation passes
    NEEDS_REVIEW --> NEEDS_REVIEW: Correct or acknowledge and revalidate
    NEEDS_REVIEW --> VALIDATED: Revalidation passes
    VALIDATED --> NEEDS_REVIEW: Revalidation finds an issue
    VALIDATED --> PENDING_APPROVAL: Submit after fresh validation checks
    PENDING_APPROVAL --> APPROVED: Approve after fresh checks
    PENDING_APPROVAL --> REJECTED: Reject with a comment
    NEEDS_REVIEW --> DUPLICATE: Confirm as a copy
    PENDING_APPROVAL --> DUPLICATE: Confirm as a copy
```

## API contract

Apply revision `20261228_0004` before using these APIs. Swagger at `/docs` shows request and response schemas. Errors use `error.code` and `error.message`. A `404` indicates a missing document, extraction, or invoice candidate. A `409` indicates a workflow conflict, stale version, changed duplicate group, or failed approval checks. Invalid request bodies and pagination parameters return `422`.

| Method | Path | Input and result |
| --- | --- | --- |
| `GET` | `/api/v1/review/queue` | Lists `NEEDS_REVIEW` documents. Optional `issue_code` and `severity` filters require a matching active issue. `limit` defaults to 25 and ranges from 1 to 100. `offset` defaults to 0. |
| `GET` | `/api/v1/documents/{id}/review` | Returns upload metadata, original extraction including warnings, editable candidate fields and line items, current issues, `review_version`, and any canonical link. Use `include_resolved=true` to see issue history. Use `/api/v1/documents/{id}/file` for the original attachment. |
| `PATCH` | `/api/v1/documents/{id}/review` | Requires `reviewer`, `reason`, and `expected_version`. Provide `fields`, `line_items`, or `acknowledge_issue_ids`. Returns the candidate and workflow state after validation. |
| `POST` | `/api/v1/documents/{id}/resolve-duplicate` | The path ID is the chosen canonical document. Send `reviewer`, `reason`, `expected_version`, and the complete `duplicate_document_ids` list. Returns the new canonical status and remaining issue codes. |
| `POST` | `/api/v1/documents/{id}/submit-for-approval` | Requires `submitter`. `demo_slot` is reserved for the synthetic demo. Returns the pending submission and approval history. |
| `POST` | `/api/v1/documents/{id}/decision` | Requires `approver`, `decision` (`APPROVED` or `REJECTED`), and `comment`. Returns the final status and recorded decision. |
| `GET` | `/api/v1/documents/{id}/approvals` | Returns the current status, submission if present, and decision history. |

## Corrections and acknowledgment

Use the version returned by the review read. A stale edit receives `409 STALE_REVIEW_VERSION` and requires a fresh read. Supply changed header values in `fields`. An explicit `null` clears a field. Use decimal strings for amounts and quantities, and ISO dates. If supplied, `line_items` replaces the entire candidate line list by `line_number`. Use `[]` to clear the list, after which validation reports the missing lines. The original attachment, raw OCR text, and extraction payload are retained. The audit trail records the candidate values before and after a correction, the reviewer, and their reason.

```json
{
  "reviewer": "Morgan Example",
  "reason": "Compared the printed total with the original invoice attachment.",
  "expected_version": 0,
  "fields": {"total_amount": "157.50"}
}
```

After checking the original, a reviewer may acknowledge active `WARNING` issues with code `LOW_OCR_CONFIDENCE` or `AMBIGUOUS_EXTRACTION` by including their IDs in `acknowledge_issue_ids`. The acknowledgment is audited and applies to the same warning from the same extraction attempt. Required fields, arithmetic, vendor checks, and duplicate findings still apply. Every accepted review reruns validation, and any remaining review-requiring finding keeps the invoice in `NEEDS_REVIEW`.

## Duplicate resolution

The reviewer supplies the exact current set of copies and chooses the canonical invoice. The service recomputes the group from the vendor and normalized invoice number, including documents extracted since the queue was read. Adding, omitting, or repeating a copy is a request conflict or validation error. Confirmed copies become `DUPLICATE`, link directly to the canonical document, and retain their files, extraction records, candidate values, and issue history. Open issues on archived copies are closed in the same transaction as the resolution audit. Exact file duplicates still use intake deduplication.

A canonical invoice with linked copies keeps its vendor and normalized invoice number. A finalized document or an existing canonical invoice with linked copies cannot become a copy. A pending, approved, or rejected invoice can be referenced as canonical for a later copy. In that case, the canonical invoice receives a fresh read-only business check and its workflow status is retained. A pending copy may be archived and its submission remains visible in history. `APPROVED`, `REJECTED`, and `DUPLICATE` are terminal for normal edits and approval actions.

## Approval and concurrency

Submission requires a completed, clean business validation. Both submission and final approval check current invoice values, active findings, vendor identity, and current duplicate candidates. The submission saves the vendor and normalized invoice number. Final approval also verifies that saved identity. A fresh blocker returns `409` and leaves a pending request available for rejection. An approver cannot approve their own submission. The identity comparison uses Unicode NFKC, case folding, and whitespace collapse. Rejection records the decision comment even when approval would fail business checks.

PostgreSQL serializes candidate publication, validation, review, duplicate resolution, and approval writes with the same transaction lock. Operations also lock the affected document rows. The review version detects stale candidate edits after serialization. A database uniqueness constraint allows one decision per document, and the approval recheck considers previously approved invoices by their saved vendor identity. Candidate edits, duplicate links, decisions, and their audit events commit together. The transaction lock serializes these short writes across the local database.

## Run the demonstration and verification

The demo uses the document API and selects two validated original digital fixtures by SHA-256. It labels submissions with reserved outcome slots and records clearly marked comments. A repeated run reports the same two decisions. If a prior run is incomplete, it reports the existing submissions and stops. Running the demo deliberately changes two synthetic invoices.

```powershell
docker compose up --build --wait
docker compose exec -T api python -m alembic upgrade head
docker compose exec -T api python -m alembic check
docker compose exec -T api python -m scripts.verify_review_workflow --expected-db invoice_workflow --capture-baseline /tmp/review-before.json
docker compose exec -T api python -m scripts.demo_approval_workflow --api-url http://127.0.0.1:8000 --confirm-synthetic-demo
docker compose exec -T api python -m scripts.verify_review_workflow --expected-db invoice_workflow --baseline /tmp/review-before.json
```

The verifier checks status, decision and submission records, audit trails, open issues on approved invoices, duplicate approved identities, extraction availability and correction history, and original file hashes and storage paths. The optional baseline also compares the exact saved extraction attempts and original storage references. Capture it after extraction and before applying reviews or decisions. The verifier uses a read-only database snapshot and exits nonzero on integrity failures.

Run the full test suite against `invoice_workflow_test` using the database setup in the README.

```powershell
docker compose exec -e INVOICE_TEST_DATABASE=invoice_workflow_test api python -m pytest -q
```
