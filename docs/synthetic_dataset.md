# Day 02 synthetic invoice dataset

All invoices are fictional demonstrations, labeled as such on every page. They use English, LKR, eight fictional supplier names from `data/synthetic/vendors.json`, and a ninth fictional name for the unknown-vendor case. The tax rates are synthetic test inputs.

| Mutually exclusive case | Files |
| --- | ---: |
| Valid digital PDF with searchable text | 24 |
| Valid scanned PDF with images only | 10 |
| Valid image invoice | 5 (3 PNG, 2 JPEG) |
| Exact copy of a valid digital PDF | 4 |
| Business duplicate PDF with different bytes | 3 |
| Invalid digital PDF | 4 |
| **Total** | **50** |

The 50 files comprise 45 PDFs, three PNGs, two JPEGs, and 46 distinct hashes. The four invalid originals each have one intended error.

| Case | Expected issue code |
| --- | --- |
| Invoice number left blank | `MISSING_INVOICE_NUMBER` |
| Vendor absent from the fictional master | `UNKNOWN_VENDOR` |
| Printed total increased by LKR 17.35 | `INCORRECT_PRINTED_TOTAL` |
| Due date three days earlier than the invoice date | `DUE_DATE_BEFORE_INVOICE_DATE` |

The `classic`, `ledger`, `studio`, and `dispatch` layouts use different headers, typography, date formats, and amount formatting. Two valid digital originals span multiple pages. Scan generation rasterizes the digital page, applies modest rotation, contrast changes, and blur, and embeds only the resulting image into the PDF page. Image fixtures are rasterized directly to PNG or JPEG.

## Reproduce and verify

Run these PowerShell commands from the repository root with the Compose services running.

```powershell
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures
docker compose exec api python -m scripts.generate_fixtures --output-dir /tmp/invoice-fixtures-repeat
docker compose exec api python -m scripts.verify_fixtures --input-dir /tmp/invoice-fixtures --compare-dir /tmp/invoice-fixtures-repeat
```

The generator uses a fixed random seed and invariant PDF metadata. The comparison verifies both datasets against their own documents and then compares their manifests and summaries byte for byte. Generated invoice bytes are reproducible across runs in the same pinned container environment. Rendering and encoding can vary across operating systems or library builds.

```text
invoice-fixtures/
  documents/
    invoice-001.pdf
    ...
  ground_truth.jsonl
  dataset_summary.json
```

The manifest contains one row per file. Each row records the fixture ID, relative filename, SHA-256, document type, template, case, split, expected invoice fields, line items, issue codes, expected outcome, and source fixture ID for duplicate variants. `expected_invoice_fields.total_amount` is the printed total. `correct_total_amount` is the reconciled amount calculated from the lines. Monetary values, quantities, and tax rates are encoded as decimal strings. The summary counts files by category, extension, supplier name, layout, split, and expected outcome.

## Rounding and evaluation

Compute each line's quantity times unit price with `Decimal`. Round the line net to two decimals using `ROUND_HALF_UP`. Apply the fictional tax rate to the rounded net, then round the line tax to two decimals with the same rule. Sum the rounded nets and line taxes separately and add them to obtain the correct invoice total.

The split has 30 development and 20 evaluation files, or 27 and 19 unique hashes. Both contain valid digital and scanned PDFs. A duplicate inherits its source fixture's split, so identical bytes and duplicate invoice identities stay together. Templates and suppliers appear across splits by design. This small benchmark covers four English layouts, one currency, and controlled scan variation. Fixture verification covers file structure, digital text, arithmetic, and labels. The [extraction benchmark](extraction_optimization.md) measures OCR on this corpus. Real supplier diversity, multilingual invoices, handwriting, and severe scan damage are outside its coverage.
