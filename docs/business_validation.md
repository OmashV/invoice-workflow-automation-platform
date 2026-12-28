# Day 05 business validation

Validation evaluates the persisted invoice candidate and uses the last extraction attempt for OCR and page evidence. It can update the candidate's vendor link, document status, validation issues, and audit events. Extracted values, raw text, structured payloads, and original files are kept as recorded. The service runs without fixture or ground-truth data.

## Rules and severity

Both `ERROR` and `WARNING` require human review. `WARNING` describes uncertainty in the extraction. An open warning alone moves the document to `NEEDS_REVIEW`.

| Check | Issue codes | Severity |
| --- | --- | --- |
| Required header fields | `MISSING_INVOICE_NUMBER`, `MISSING_VENDOR`, `MISSING_INVOICE_DATE`, `MISSING_DUE_DATE`, `MISSING_CURRENCY`, `MISSING_SUBTOTAL`, `MISSING_TAX_AMOUNT`, `MISSING_TOTAL` | `ERROR` |
| Invoice lines | `MISSING_LINE_ITEMS`, `MISSING_LINE_ITEM_FIELD` for absent description, quantity, unit price, or net amount | `ERROR` |
| Vendor identity | `VENDOR_NOT_FOUND`, `AMBIGUOUS_VENDOR`, `INACTIVE_VENDOR` | `ERROR` |
| Dates and scope | `INVALID_DUE_DATE` when the due date is earlier than the invoice date, `UNSUPPORTED_CURRENCY` outside the configured currency | `ERROR` |
| Quantities and amounts | `INVALID_QUANTITY` for quantities at or below zero, `NEGATIVE_AMOUNT` for negative invoice or line amounts, `LINE_AMOUNT_MISMATCH`, `SUBTOTAL_MISMATCH`, `TAX_MISMATCH`, `TOTAL_MISMATCH` | `ERROR` |
| Duplicate invoice identity | `BUSINESS_DUPLICATE` | `ERROR` |
| Extraction evidence | `LOW_OCR_CONFIDENCE` for a mean below the threshold, `AMBIGUOUS_EXTRACTION` for conflicting extracted fields or pages with unusable text | `WARNING` |

Vendor matching uses the existing NFKC, case folding, and whitespace collapse rules. An exact name must identify one active vendor. Multiple active matches are ambiguous. Names matching only inactive vendors produce `INACTIVE_VENDOR`. Vendor names with no exact match require review.

Monetary calculations use `Decimal`. Each expected line net is quantity times unit price rounded to two decimals with `ROUND_HALF_UP`. Validation compares the extracted subtotal with the sum of extracted line nets, the extracted tax with the sum of extracted line taxes, and the extracted total with subtotal plus tax. The absolute difference must exceed the tolerance to produce a mismatch. Line tax is optional. A sum comparison requires every amount in that sum. Missing header tax is itself an error and prevents the subtotal-plus-tax comparison. Zero is a valid amount, and the service accepts complete tax arithmetic at any rate.

| Environment setting | Default | Meaning |
| --- | --- | --- |
| `VALIDATION_CURRENCY` | `LKR` | Allowed three-letter currency code |
| `VALIDATION_MONETARY_TOLERANCE` | `0.01` | Inclusive tolerance in the configured currency |
| `VALIDATION_OCR_CONFIDENCE_THRESHOLD` | `0.85` | Minimum mean OCR confidence on the stored 0–1 scale |

OCR confidence reflects recognition quality and is an uncalibrated review signal. Native text generally has no OCR score. Some extraction errors can pass arithmetic checks or escape detection when evidence is incomplete. Validation supports whole invoices with positive quantities and nonnegative amounts. The [review workflow](review_and_approval.md) supports audited corrections and revalidation. Credit notes are outside the supported invoice model.

## Duplicate review and workflow

A business key consists of the matched vendor and the extracted invoice number after case folding. Meaningful punctuation remains in the key. Candidate vendors are resolved from extracted names using the same vendor master, including when a candidate has no `vendor_id`. Distinct file hashes can share a key. Exact copies continue to resolve to the original document through ingestion.

Validating one member evaluates all mutable members of the same group in one transaction. Each gets `NEEDS_REVIEW` and a `BUSINESS_DUPLICATE` issue with the other document IDs. An already validated invoice can return to review when a new peer is found. Pending approval, approved, and rejected documents can be referenced by an issue on an eligible invoice. Their records and statuses are immutable through validation.

`EXTRACTED` moves to `VALIDATED` when no issue requires review and to `NEEDS_REVIEW` otherwise. `VALIDATED` and `NEEDS_REVIEW` accept explicit revalidation. A PostgreSQL transaction lock serializes validation runs and document row locks protect status changes. Unchanged findings keep their existing IDs and creation times. A finding that no longer applies or whose details changed is resolved with a timestamp. A new finding receives a new record. Revalidation follows previous duplicate links to reconcile affected peers. The transaction writes `VALIDATION_COMPLETED` for each evaluated document and `VALIDATION_REQUIRES_REVIEW` when it requires review.

Apply Alembic revision `20261228_0003` before use. It adds `related_document_ids` to `validation_issues` so the API and verifier can check duplicate links directly.

## API

| Method | Endpoint | Parameters and behavior |
| --- | --- | --- |
| `POST` | `/api/v1/documents/{document_id}/validate` | Returns the outcome, vendor, active findings, validated time, and current workflow status. Repeat requests return the stored result by default. Use `revalidate=true` to run the rules again. |
| `GET` | `/api/v1/documents/{document_id}/validation` | Reads the latest result. Use `include_resolved=true` to include issue history. Returns `404` if validation has never completed. |
| `GET` | `/api/v1/validation/issues` | Filters by `document_id`, `issue_code`, `severity`, or `resolved`. Defaults to active issues, a limit of 25, and offset 0. Limits range from 1 to 100. |

Missing documents return `404`. Ineligible workflow states and missing candidates return `409`. Invalid parameters return `422`. Error bodies use the existing `error.code` and `error.message` fields.

## Run and verify the synthetic batch

Run these commands when ready to change the development document workflow. The manifest must correspond to the files already ingested and extracted, and the vendor master must be seeded. Capture the optional baseline before validation to verify the original raw text, structured outputs, and attempt metadata by fingerprint afterward.

```powershell
docker compose up --build --wait
docker compose exec -T api python -m alembic upgrade head
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/validation-fixtures
docker compose exec -T api python -m scripts.verify_validation --input-dir /tmp/validation-fixtures --expected-db invoice_workflow --output-dir /tmp/validation-report --capture-baseline
docker compose exec -T api python -m scripts.validate_documents --api-url http://127.0.0.1:8000 --status EXTRACTED
docker compose exec -T api python -m scripts.verify_validation --input-dir /tmp/validation-fixtures --expected-db invoice_workflow --output-dir /tmp/validation-report --baseline /tmp/validation-report/extraction_baseline.json
```

The batch takes all selected IDs before posting validation requests. Its counts describe those selected documents, including any evaluated by an earlier request in the same batch because they were duplicate peers. Use `--status NEEDS_REVIEW --revalidate` or `--status VALIDATED --revalidate` for an explicit revalidation batch.

The verifier checks the connected database name and reads a single read-only snapshot. It checks the unique manifest documents, completed validation, workflow routing, planted findings and both ends of each business duplicate link, approval-decision count, and candidate fields and line items against the original successful extraction payloads. It reports unrelated extracted documents separately. It writes `validation_summary.json` and `validation_issues.csv`. Additional findings are reported separately from planted cases. The command exits nonzero if a verification check fails. The verification command can also run without `--baseline` to compare candidates with their stored payloads.
