# Project scope

## Planned features

- Accept invoice documents and record their source and processing status.
- Extract and validate invoice numbers, vendors, dates, totals, and line items. Route missing or inconsistent data for human review.
- Detect potential duplicates using vendor and invoice identifiers.
- Route invoices for approval, record decisions, and expose their status to authorized users.
- Keep an audit history and export approved invoice data for downstream accounting.

## Success criteria

- Day 01 starts from Cursor PowerShell with Docker Compose and provides application metadata, an independent liveness check, and a PostgreSQL readiness check.
- Day 01 tests run in the API container and verify successful and unavailable database responses without changing database records.
- A later end-to-end workflow can take an invoice through intake, validation, review, and approval. Reviewers can identify the source document, follow every status change, and export the approved record.

## Day 01 exclusions

Invoice models, database migrations, file intake, OCR, AI integrations, Streamlit, notifications, and n8n workflows are outside this milestone. Authentication, production deployment, and accounting integrations are also outside Day 01.
