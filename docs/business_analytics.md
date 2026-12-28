# Day 09 business analytics

The Streamlit **Analytics** page reads `/api/v1/analytics/summary` and `/api/v1/analytics/vendors`. The API returns a consistent, read-only PostgreSQL snapshot. Streamlit uses the API totals for cards, charts, and CSV exports. Monetary amounts are serialized as decimal strings and exports retain their cents.

## Report scope

`date_from` and `date_to` are inclusive local dates for original document registration in `Asia/Colombo`. `vendor_id` filters by the vendor master identity saved on the invoice. `status` filters by current workflow status. The same document cohort applies to all sections. For example, a January intake cohort can contain invoices with printed dates in February, and approvals or notifications recorded after January. The monthly financial series uses the printed invoice month. With no filters, the report covers all registered documents, including documents that have yet to be extracted.

## Metric definitions

| Measure | Definition |
| --- | --- |
| Document counts | One row per registered document, grouped by current status. An exact file re-upload does not add a document. |
| Invoice values, approved values, pending values | Total amount on eligible `VALIDATED`, `PENDING_APPROVAL`, and `APPROVED` invoice candidates, grouped separately by currency. Vendor and month views use the same eligible population. |
| Average invoice value | Eligible value divided by eligible invoice count within the currency or grouping. The display average rounds to cents using `ROUND_HALF_UP`. |
| Review workload | Current `NEEDS_REVIEW` documents and distinct documents with open review-required issues. Issue frequency counts open findings and distinct affected documents by code and severity. |
| Extraction success rate | Documents with a successful completed extraction divided by documents with any completed attempt. An unstarted attempt or in-progress first attempt is outside this denominator. |
| Extraction duration and method | The first successful persisted attempt per document supplies its method and duration. Duration statistics use only available `duration_ms` samples. New retries do not change a previously successful document's method or inflate its count. |
| Exact file duplicates | `DOCUMENT_DUPLICATE_UPLOAD` events and the distinct registered originals they reference. |
| Business duplicates | Distinct documents with an open `BUSINESS_DUPLICATE` finding and confirmed copies currently in `DUPLICATE`. |
| Approval turnaround | Time in seconds from the persisted submission to the final decision. Decisions are counted even if timing evidence is missing. Average and median use matched, nonnegative intervals. |
| Notification delivery | One outbox row per notification. Delivery rate uses `SENT / (SENT + FAILED)`. In-flight and retryable rows remain visible, with total attempts and the count of messages attempted more than once. |

Financial totals require an assigned vendor, normalized invoice number, valid dates, a three-letter currency, nonnegative finite amounts, and a header total within the configured monetary tolerance. Invoices with open review-required findings or a live unresolved business identity group are excluded. Duplicate lookup spans the database even when the report filters show just one member of a group. Confirmed duplicate copies stay outside those groups. Pending and approved rows must have a matching approval request and a consistent decision record. Previously established workflow validation remains the source of line-level review findings. Approved invoice value represents the workflow's approved amounts. Payment transactions are outside the dataset.

The UI keeps currencies separate and labels unavailable rates and times with a dash. A zero numerator with a positive denominator displays zero. A denominator of zero gives no rate.

## Reconcile against PostgreSQL

```powershell
docker compose exec -T api python -m scripts.verify_analytics --expected-db invoice_workflow --api-url http://127.0.0.1:8000
```

The command queries PostgreSQL through a read-only connection and independently calculates expected counts, Decimal totals, vendor and month groups, duplicate counts, timing samples, validation frequencies, decisions, and notification states. It compares the result with the API and exits nonzero on differences. Optional `--date-from`, `--date-to`, `--vendor-id`, and `--status` verify the same filtered scope. Use `--output /tmp/analytics-reconciliation.json` to save the report. Run validation after active workflow writes settle, since the REST snapshot and independent query start separately.

The [Day 09 reconciliation](../reports/day09/analytics_reconciliation.json) covered all 48 registered documents with zero differences. The approved-only and empty date selections also reconciled.

The [release verifier](release_checklist.md) uses the same independent PostgreSQL comparison for the unfiltered analytics API.
