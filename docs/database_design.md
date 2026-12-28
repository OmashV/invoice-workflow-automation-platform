# PostgreSQL database design

Alembic revision `20261220_0001` created the initial eight business tables. Later revisions add extraction state, validation references, review and approval state, and the notification outbox. The current head is `20261228_0005`. The application and Alembic use the same environment-based SQLAlchemy engine. Apply the migrations explicitly with `python -m alembic upgrade head`.

```mermaid
erDiagram
    DOCUMENTS ||--o{ EXTRACTION_ATTEMPTS : has
    DOCUMENTS ||--o| INVOICES : yields
    VENDORS o|--o{ INVOICES : matches
    INVOICES ||--o{ INVOICE_LINE_ITEMS : contains
    DOCUMENTS ||--o{ VALIDATION_ISSUES : has
    DOCUMENTS ||--o| APPROVAL_REQUESTS : receives
    VENDORS ||--o{ APPROVAL_REQUESTS : identifies
    DOCUMENTS ||--o| APPROVAL_DECISIONS : receives
    DOCUMENTS ||--o{ AUDIT_EVENTS : records
    DOCUMENTS ||--o{ NOTIFICATIONS : generates
    AUDIT_EVENTS ||--o| NOTIFICATIONS : materializes

    VENDORS {
        uuid id PK
        string vendor_code UK
        text canonical_name
        text normalized_name
        boolean active
    }
    DOCUMENTS {
        uuid id PK
        text original_filename
        string mime_type
        bigint file_size_bytes
        string sha256 UK
        text storage_key
        string status
    }
    EXTRACTION_ATTEMPTS {
        uuid id PK
        uuid document_id FK
        string method
        text raw_text
        jsonb structured_output
        numeric confidence
        jsonb execution_metadata
    }
    INVOICES {
        uuid id PK
        uuid document_id FK, UK
        uuid vendor_id FK
        text invoice_number
        text normalized_invoice_number
        text extracted_vendor_name
        date invoice_date
        date due_date
        string currency
        numeric subtotal
        numeric tax_amount
        numeric total_amount
    }
    INVOICE_LINE_ITEMS {
        uuid id PK
        uuid invoice_id FK
        int line_number
        text description
        numeric quantity
        numeric unit_price
        numeric net_line_amount
        numeric line_tax_amount
    }
    VALIDATION_ISSUES {
        uuid id PK
        uuid document_id FK
        string issue_code
        text affected_field
        string severity
        text message
        timestamptz resolved_at
    }
    APPROVAL_DECISIONS {
        uuid id PK
        uuid document_id FK
        string decision
        text actor
        text comments
    }
    APPROVAL_REQUESTS {
        uuid document_id PK, FK
        uuid vendor_id FK
        text submitter
        text normalized_invoice_number
    }
    AUDIT_EVENTS {
        uuid id PK
        uuid document_id FK
        string event_type
        text actor
        jsonb metadata
    }
    NOTIFICATIONS {
        uuid id PK
        uuid source_event_id FK, UK
        uuid document_id FK
        string state
        integer attempt_count
    }
```

All tables have named primary keys and `created_at` timestamps. SQLAlchemy generates UUIDv4 IDs for new entity rows. An approval request uses its document ID as its primary key. Timestamps use PostgreSQL `TIMESTAMPTZ`. Vendors, documents, invoices, and notifications have an `updated_at` field. Foreign keys are required except for the optional invoice vendor and document duplicate links.

| Table | Nullability and constraints |
| --- | --- |
| `vendors` | Code, canonical name, normalized name, and active flag are required. Code is unique. The normalized name is indexed and may be shared by multiple records. The seed normalizes names with Unicode NFKC, case folding, and whitespace collapse. `active` defaults to true. |
| `documents` | All fields are required. The size must be nonnegative. The SHA-256 is a unique, 64-character lowercase hexadecimal digest of the original bytes. The storage key is a relative slash-separated path. A check rejects empty keys, absolute paths, Windows drive prefixes, backslashes and dot segments. Status defaults to `RECEIVED` and is indexed. |
| `extraction_attempts` | Each attempt has a document, method, start time, and execution metadata. `raw_text`, JSONB `structured_output`, confidence, and completion time can be null for pending, unsuccessful, or partially completed attempts. When present, confidence is between 0 and 1. Execution metadata defaults to an empty JSONB object. The document foreign key is indexed. |
| `invoices` | The required document FK is unique, so there can be at most one structured invoice per document. The extracted vendor name remains available independently of an optional vendor master match. The invoice number, normalized number, dates, currency, and amounts can all be null when extraction is incomplete. |
| `invoice_line_items` | Each row requires an invoice and a positive line number. A unique constraint enforces `(invoice_id, line_number)`. Description, quantity, unit price, net, and tax may be null to preserve incomplete line extractions. |
| `validation_issues` | Document, code, severity, and message are required. `affected_field` can be null for a document-level issue, and `resolved_at` is null while the issue is open. The document foreign key is indexed. |
| `approval_requests` | One request per document. It captures the submitter and the business identity at submission. |
| `approval_decisions` | One final decision per document. The current decision API requires a simulated actor and a comment. |
| `audit_events` | Document, event type, simulated actor, and JSONB `metadata` are required. Metadata defaults to an empty object and is exposed in the ORM as `event_metadata`. The `(document_id, created_at)` index supports document history queries. |
| `notifications` | A unique source audit event identifies each outbox row. State, timing, claim, and attempt fields track local delivery and recovery. |

`documents.status` is authoritative. A database check limits it to `RECEIVED`, `PROCESSING`, `EXTRACTED`, `NEEDS_REVIEW`, `VALIDATED`, `PENDING_APPROVAL`, `APPROVED`, `REJECTED`, `FAILED`, and `DUPLICATE`. Revision `20261222_0002` adds `EXTRACTED` for readable extraction candidates. Approval decisions and audit events record actions and observations. Decision, severity, and event codes are text fields so the workflow can define their vocabulary as those features are built.

## Duplicate detection

- **Exact file duplicates** share a SHA-256 hash. The unique constraint allows one document for those bytes. An exact re-upload records an audit event on that document.
- **Business duplicates** have different file hashes and share a resolved vendor and normalized invoice number. `ix_invoices_vendor_invoice_number` indexes that pair and permits both invoices to be saved for review. For fixtures, invoice numbers are normalized with case folding.

## Monetary values

PostgreSQL `NUMERIC(18, 2)` stores invoice amounts and line prices, net amounts, and tax. Quantities use `NUMERIC(18, 4)`, and confidence uses `NUMERIC(5, 4)`. SQLAlchemy exposes these fields as Python `Decimal`, and currency uses a separate three-character field. Inconsistent totals and due dates can be retained for review. The fixture rounding policy is documented in [Synthetic invoice dataset](synthetic_dataset.md).

## Migration and test isolation

`python -m alembic current` reports the applied revision and `python -m alembic check` compares the live schema with ORM metadata. The integration suite verifies `SELECT current_database()`, builds the revision in a fresh schema inside a transaction on `invoice_workflow_test`, and rolls that transaction back. The downgrade test runs inside that disposable schema.
