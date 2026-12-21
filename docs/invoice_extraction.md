# Day 04 hybrid invoice extraction

## Local engine and preprocessing

Debian's `tesseract-ocr` and `tesseract-ocr-eng` packages run inside the existing non-root API image. `pytesseract==0.3.13` calls local Tesseract in single-block mode (`--psm 6`) through `image_to_data`. Word boxes preserve text order and visible column gaps. OCR confidence statistics include only finite word scores from 0 to 100. The database confidence column stores the mean divided by 100. These engine scores describe recognition and are uncalibrated for invoice field accuracy.

The service verifies the original's storage key, byte count, and SHA-256 before extracting. For each PDF page, pypdf returns layout-preserving native text. Pages with enough readable words stay native, and pypdfium2 rasterizes other pages. Mixed documents preserve original page order. PDFium rendering is serialized within the process. PNG and JPEG originals are opened through Pillow, with EXIF orientation applied before resizing. Preprocessing uses grayscale, modest automatic contrast adjustment, and inversion of broad dark heading bands. If the first OCR pass missed text in a band, Tesseract can re-read it as a single line within the remaining page timeout. All transformations take place in memory or temporary files.

| Setting | Default |
| --- | ---: |
| `OCR_LANGUAGE` | `eng` |
| `OCR_PDF_DPI` | `300` target DPI |
| `OCR_PAGE_TIMEOUT_SECONDS` | `15` seconds per OCR page |
| `OCR_MAX_IMAGE_SIDE` | `4096` pixels |
| `OCR_MAX_IMAGE_PIXELS` | `12000000` pixels per rendered or preprocessed image |
| `DOCUMENT_MAX_PDF_PAGES` | `25`, shared with ingestion |
| `DOCUMENT_MAX_IMAGE_PIXELS` | `25000000`, shared original image limit |

## Parser and persistence

The deterministic parser recognizes invoice labels and aliases, preserves printed dates and Decimal amounts, and uses visible column separators to read line items. It recognizes English month names, ISO dates, and day-first numeric dates. A supplier name comes from an explicit label or unambiguous text below the invoice title. Repeated header evidence is combined across pages. Conflicting candidates, missing fields, and unreadable values generate warnings. Table headings and footers are recognized separately from item rows. The attempt records raw page text, structured JSON, parsed fields and line items, field provenance, page metadata, warnings, processing duration, and OCR statistics. Decimal values beyond the candidate column's precision are retained in JSON with a warning and stored as null on the candidate.

Revision `20261222_0002` adds `EXTRACTED` to the workflow constraint. A request atomically claims `RECEIVED` or explicitly retried `FAILED` documents, creates an attempt, and records `EXTRACTION_STARTED` in a short transaction. OCR runs after commit. A second transaction writes the attempt, optional candidate and line items, document state, and `EXTRACTION_COMPLETED` or `EXTRACTION_FAILED` together. Candidate `vendor_id` is null for future matching. A usable result becomes `EXTRACTED` even when fields or individual pages are missing. A whole-document technical failure becomes `FAILED`. The attempt and audit store safe error codes.

| API | Behavior |
| --- | --- |
| `POST /api/v1/documents/{document_id}/extract` | Returns HTTP 200 with the extraction result. An `EXTRACTED` document returns its existing attempt. Use `?retry=true` for `FAILED`. HTTP 404 means the document is absent. HTTP 409 means a conflicting state, active extraction, or required retry. An unreadable document returns a safe 422. Storage or database unavailability returns 503. |
| `GET /api/v1/documents/{document_id}/extraction` | Returns the latest attempt including its state, recorded extraction data, and candidate if present. HTTP 404 means the document or extraction attempt is absent. |

An interrupted worker or database outage during finalization can leave `PROCESSING` behind. Confirm the worker is gone and find its unfinished attempt and `EXTRACTION_STARTED` audit entry before any manual recovery. Resetting a genuinely abandoned claim to `FAILED` allows an explicit retry and preserves the original attempt history. A running request owns its specific attempt and checks ownership before committing. Scheduled recovery is a later workflow feature. The status migration downgrade requires that the database have no `EXTRACTED` rows.

## Batch and evaluation

`scripts.process_documents` collects IDs from every listing page before its first extraction request. It then processes sequentially. The default HTTP timeout is 420 seconds and can be overridden with `--timeout`. Use `--status FAILED --retry` for explicit retries. Reported per-document processing times cover successful extraction work through parsing, and batch elapsed time covers all requests.

```powershell
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/evaluation-fixtures
docker compose exec -T api python -m scripts.process_documents --api-url http://127.0.0.1:8000 --status RECEIVED
docker compose exec -T api python -m scripts.evaluate_extraction --input-dir /tmp/evaluation-fixtures --expected-db invoice_workflow --output-dir /tmp/extraction-report
```

The evaluator reads an explicitly checked PostgreSQL database and joins the manifest by SHA-256. It uses the first successful attempt's persisted structured payload, including source totals and dates on invalid invoices. It scores each distinct SHA-256 once, keeping business duplicates with different bytes. Missing documents appear as `missing_document`, missing attempts as `not_attempted`, and technical failures as `failed`. The evaluator writes reports even if records are missing, then returns a nonzero exit status in that case.

The JSON summary and CSVs break down outcomes by split and digital PDF, scanned PDF, or image. Expected-present accuracy and missing-field rates include expected values on failed, unprocessed, and missing documents. A legitimately absent value counts as correctly absent only on a successful extraction. Text uses Unicode NFKC, case folding, and whitespace collapse. Dates use their ISO representation, and monetary values require exact Decimal equality. Line count is checked on the full predicted list. Line precision and recall require an exact field match at the same position, including an explicitly printed line tax where applicable. A mismatched pair counts against both measures. `evaluation_summary.json`, `field_accuracy.csv`, `document_results.csv`, and `line_item_results.csv` contain the metrics and underlying counts.

The runtime has no dependency on ground truth or supplier records. Parser rules are developed using the development split, and the evaluation split is reserved for the final baseline. The small synthetic data set uses four layouts, English, and LKR. Scans with heavy skew or noise, rotated text, unfamiliar multi-column tables, handwritten data, and multi-frame images have limited or no coverage. A failed page can reduce completeness in an otherwise readable document. Tests use real local OCR in Docker, a dedicated PostgreSQL test database, and temporary storage.
