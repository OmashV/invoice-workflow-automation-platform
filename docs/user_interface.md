# Day 08 invoice operations dashboard

Start the local stack and apply the current migration from the repository root.

```powershell
docker compose up -d --build --wait
docker compose exec -T api python -m alembic upgrade head
```

Open `http://localhost:8501`. The Streamlit container calls FastAPI at `http://api:8000`. Database credentials and original storage are held by the API service. The dashboard uses the same REST operations and validation rules as Swagger. Reviewer and approver names entered into forms are simulated audit identities. The dashboard is intended for local use.

## Navigation

| Page | What you can do |
| --- | --- |
| **Overview** | Read live document, extraction, review, approval, and final decision counts. See the latest audit activity. |
| **Analytics** | Explore invoice values by currency, vendor, and month, and inspect workflow, extraction, and delivery metrics. Filter the intake cohort and export CSV reports. |
| **Upload Invoices** | Select multiple PDF, PNG, JPG, or JPEG files, inspect their sizes and formats, and upload them together. The results show each new document, exact duplicate, or error. New files enter `RECEIVED` and the published n8n invoice automation picks them up on its schedule. |
| **Document Management** | Search by filename, vendor, invoice number, hash, or document ID. Filter by workflow status and move between pages. Open a document to see file metadata, the current candidate, and the original extraction. |
| **Human Review Queue** | Filter `NEEDS_REVIEW` by issue code or severity. Inspect the original attachment alongside candidate details, extraction warnings, and validation issues. Correct fields, edit the full line-item list, or acknowledge eligible extraction warnings. |
| **Approval Queue** | Open a pending submission and inspect its candidate and validation issues. Enter an approver identity and comment, then choose approval or rejection. The backend checks current workflow state and separation of duties. |
| **Audit History** | Search event types, actors, and document IDs. Filter by an exact event code or part of an actor name. The list includes timestamps, status transitions, and execution IDs where available. |
| **Notifications** | Filter the local outbox by type, delivery status, recipient, and document ID. See timestamps, retry counts, and safe error codes. The page links to the Mailpit inbox. |

Tables show timestamps in `Asia/Colombo`. Live data refreshes on page interactions or when you click **Refresh**.

## Review a document

1. Open an invoice in **Human Review Queue**. Select a page for a PDF preview. Image invoices show their stored image. Use **Prepare original download** then **Download original** to retrieve the stored attachment.
2. In **Correct invoice**, edit the candidate values. A cleared header field is submitted as `null`. Use ISO dates such as `2026-12-28` and decimal strings for amounts. Edit, add, or remove line items in the table using unique line numbers. If you change the table, the complete table is submitted for replacement.
3. Enter a reviewer name and correction reason, then click **Save and revalidate**. The form sends the version it displayed. A stale version or a changed workflow state requires reading the current invoice before retrying. The result shows the new status and open issues.
4. For a business duplicate, expand **Resolve business duplicate group**. Compare the original files in Document Management, select the canonical invoice, and confirm the listed copies with a reviewer and reason. FastAPI rechecks the complete duplicate group before recording the resolution.

Extraction warnings can be acknowledged in the review form when the backend marks them eligible. Arithmetic errors, missing fields, and business duplicates still need to be resolved by the existing workflow rules.

## Approve or reject

Open an item in **Approval Queue** and check the submitter and validation results. Choose a decision, enter the approver identity and decision comment, and click **Record decision**. FastAPI records the actor and status transition. For approval, the approver must differ from the submitter. Another user's completed decision can make the page stale, so refresh before retrying a conflict.

## API access and tests

The dashboard uses the existing invoice, intake, review, duplicate, and decision routes. Read-only additions include `GET /api/v1/overview`, `GET /api/v1/audit/events`, `GET /api/v1/documents/{id}/preview`, and the notification outbox list. The document list accepts `q` alongside its existing status and paging parameters. A PDF preview renders one verified page per request with a maximum side of 1,200 pixels. Very large or unsupported originals can still be inspected through the existing download route when available.

The Streamlit Docker image includes the mocked API client and AppTest suite. Run it independently of the backend.

```powershell
docker compose exec -T streamlit python -m pytest -q
```

The interface uses pinned Streamlit 1.69.0 and the project's local Docker network. [Streamlit AppTest documentation](https://docs.streamlit.io/develop/api-reference/app-testing/st.testing.v1.apptest)
