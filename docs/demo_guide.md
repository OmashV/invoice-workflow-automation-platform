# Five-minute invoice workflow demo

Start with the stack, current schema, and fictional vendors from the [README](../README.md). Publish both n8n workflows. Set up Docker and n8n before timing the demo. Use a fresh local project or two invoices that have never been uploaded there. Re-uploading the same bytes returns the original document and current status.

## Prepare two synthetic files

```bash
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/invoice-demo
mkdir -p data/demo
docker compose cp api:/tmp/invoice-demo/. ./data/demo/
```

- `data/demo/documents/invoice-001.pdf` is a clean digital invoice.
- `data/demo/documents/invoice-042.pdf` has a deliberately inconsistent printed total.

The generated files and manifest are ignored by Git. In PowerShell, use `New-Item -ItemType Directory -Force data/demo` for the directory creation step. The demo deliberately simulates business actions. Run the [release verifier](release_checklist.md) for read-only checks.

## 0:00–1:00 · Upload

Open [Streamlit](http://127.0.0.1:8501), select **Upload Invoices**, and upload the two PDFs together. Both appear in **Document Management** as received. Upload the clean PDF again to show exact-file deduplication and the same document ID.

## 1:00–2:00 · Extract and validate

Open the invoice automation workflow in [n8n](http://127.0.0.1:5678) and click **Execute workflow**, or wait for its published minute schedule. Refresh the dashboard. The clean invoice enters **Approval Queue**, and the total-mismatch invoice enters **Human Review Queue**. The original page, extracted values, issue code, and audit trail are available from the dashboard.

## 2:00–3:00 · Review

Open `invoice-042.pdf` in **Human Review Queue**. Compare the printed total and the subtotal-plus-tax amount in the issue message. For this planted example, enter `78102.00` as the corrected candidate **Total Amount**. Enter `Demo Reviewer` and record a reason such as “Synthetic correction of the planted header total.” Click **Save and revalidate**. The original PDF and raw extraction remain available. Run invoice automation again to submit the validated candidate for human approval.

## 3:00–4:00 · Approve and find the email

Select the reviewed invoice in **Approval Queue**. Choose **Approved**, enter `Demo Approver`, add a comment, and click **Record decision**. The form records a simulated decision. Execute the notification workflow or wait for its minute schedule, then check **Notifications** and the [Mailpit inbox](http://127.0.0.1:8025) for the review, request, and approval messages.

## 4:00–5:00 · Review business metrics

Open **Analytics**. Set **Current workflow status** to **Approved** and choose **LKR** to see the eligible approved invoice value. Clear the filter to see extraction methods, validation workload, turnaround, and notification delivery. Use **Export invoice values CSV** to download the filtered monetary data. Values record workflow approvals, and the demo has no payment transactions.
