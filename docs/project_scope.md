# Project scope

The platform is a local demonstration of an accounts-payable workflow. Its dataset consists of synthetic invoices, file copies, business duplicates, and planned validation exceptions. Its review and approval identities are simulated, and all notification deliveries stay in Mailpit.

## Implemented scope

- Register PDF, PNG, and JPEG originals and preserve the intake history. Detect exact duplicate uploads by file hash.
- Extract invoice headers and line items from native PDF text and OCR. Keep the original extraction evidence and the candidate separately.
- Evaluate business rules, detect duplicate invoice identities, support versioned human review, and record a final decision.
- Orchestrate bounded work with n8n, recover stale extraction claims, and deliver workflow notifications to a local inbox.
- Reconcile and export read-only financial and operational analytics. Measure invoice values by currency and distinguish approval from payment.
- Reproduce the fixture benchmark, verify the local release, and run the automated test gates in GitHub Actions.

## Current boundaries

The project has no payment execution, accounting integration, or production authentication. The default parser is deterministic, operates on supported English layouts, and needs human review for extraction uncertainty. The synthetic benchmark gives a repeatable measurement on known examples. Broader real-world validation would require a separate labeled, representative dataset.
