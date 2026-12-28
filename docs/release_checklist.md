# Local release checklist

1. Review Git changes for credentials, generated invoice files, and local artifacts. Keep the benchmark reports and portable workflow exports.
2. Build the two application images, validate Compose and the workflow exports, and run the full [test suite](testing_and_ci.md) against `invoice_workflow_test`.
3. Start the local stack from the [README](../README.md). Apply the latest migrations and verify the n8n exports are published in the local editor. Keep the PostgreSQL, invoice, n8n, and Mailpit volumes in place.
4. Use a populated synthetic instance with completed work to verify the release. Let uploads, automation, and deliveries settle so the database, filesystem, HTTP snapshot, and inbox describe the same completed state.
5. Review any failed or unverified checks before presenting the release. Review the [benchmark](extraction_optimization.md) and [demo guide](demo_guide.md) alongside the report.

## Run the release check

```powershell
docker compose exec -T api python -m scripts.verify_release --expected-db invoice_workflow --api-url http://127.0.0.1:8000 --mailpit-url http://mailpit:8025 --n8n-url http://n8n:5678 --output /tmp/release_verification.json
docker compose cp api:/tmp/release_verification.json ./release_verification.json
```

The verifier compares the database name before inspecting business tables. It checks Alembic revisions and ORM schema drift, file sizes and hashes, the exact-file uniqueness constraint and audit trail, extraction claims and candidate history, validation routing, approvals, automation attribution, the notification outbox and Mailpit, and all analytics sections. It also probes API, n8n, Mailpit, and Streamlit health. Use `--streamlit-url` when running from a different network location. It obtains evidence through database SELECTs in a PostgreSQL read-only transaction, GET requests, and stored file reads. Only the JSON report is written.

| Exit | Interpretation |
| --- | --- |
| `0` | All report checks passed. |
| `1` | At least one check failed, or the report could not be written. |
| `2` | Checks that could run passed, but one or more checks lack verification evidence. This is expected on an empty installation. |

Service probes confirm reachability and readiness. Automation checks use recorded execution IDs and audit events to confirm activity and rule out automated decisions. Look at the [n8n editor](http://127.0.0.1:5678) to confirm publication and recent executions. After a change to the automation itself, exercise the [demo](demo_guide.md) in a synthetic environment and run the release verifier again.

Keep the generated release JSON local by default. For before-and-after evidence, capture original storage references and extraction digests with `scripts.verify_review_workflow --capture-baseline` and compare them with `--baseline`. Both commands require `--expected-db invoice_workflow`. The [review guide](review_and_approval.md) shows the complete command.
