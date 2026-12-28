# Day 09 extraction optimization

The API uses parser `1.0.0` by default. Candidate `1.1.0-candidate.1` runs in the offline benchmark. The benchmark writes local reports and uses a read-only database connection.

For an explicit trial on a local instance, set `EXTRACTION_PARSER_VERSION=1.1.0-candidate.1` in its `.env` and run `docker compose up -d --no-deps --wait api`. This selects the candidate for new extraction attempts. Existing structured results continue to report the version stored with the attempt. To restore the default for future attempts, set the option to `1.0.0` and recreate the API container.

## Development investigation

The development-split scans and images showed character substitutions, lost decimals, and stray glyphs in quantity and unit-price cells. One scan attached an OCR-misread row number to its description. The existing OCR had already identified the relevant rows and table headings, so the candidate concentrates on cell reads. It keeps native PDF parsing, the first page OCR pass, header parsing, and printed totals.

After a recognized heading, the candidate uses word bounding boxes and the median right edges of the observed cells to isolate a small region in a suspicious numeric column. It preserves the existing page OCR timeout. The cell is read twice in single-line mode, with different grayscale thresholds. Both numeric readings must agree. Arithmetic can identify a suspicious source reading and reject an ambiguous numeric replacement. Every replacement value comes from the image. The candidate also uses the explicit row-number heading and word positions to remove a misread line-number token from a description. The development rerun recovered all five mismatched scan and image rows under investigation.

The held-out evaluation starts after those rules and thresholds are frozen. The benchmark records a SHA-256 fingerprint of the candidate and its parser dependencies. Candidate and baseline results use Day 04's normalization, expected-present field denominator, and exact positional line-item matching. A row with one different field counts as a false positive and false negative. F1 is the harmonic mean of precision and recall when both denominators exist.

## Reproduce the benchmark

```powershell
docker compose exec -T api python -m scripts.generate_fixtures --output-dir /tmp/day09-fixtures
docker compose exec -T api mkdir -p /tmp/day04-baseline
docker compose cp reports/day04/. api:/tmp/day04-baseline/
docker compose exec -T api python -m scripts.benchmark_extraction --input-dir /tmp/day09-fixtures --baseline-dir /tmp/day04-baseline --expected-db invoice_workflow --output-dir /tmp/day09-extraction-report
```

The manifest selects the original 46 distinct file hashes and verifies fixture bytes. The four exact re-uploads contribute no additional samples. The two Day 07 demonstration files are outside the manifest. A read-only database query selects the first successful original extraction attempt for each hash and compares its accuracy and timings against the saved Day 04 reports. The command also replays the unchanged baseline on the same fixture bytes and machine so it can compare current extraction duration on the same terms. It fingerprints all original extraction attempt rows before and after the run.

Outputs include `benchmark_summary.json`, `comparison_metrics.csv`, `header_accuracy.csv`, `document_comparison.csv`, `header_error_analysis.csv`, and `line_error_analysis.csv`. The comparison includes the combined cohort and each development, evaluation, and document-type grouping. The recommendation requires improved overall and held-out F1, with no drop in overall or held-out technical success or header field counts. The persisted baseline remains available regardless of the recommendation.

## Measured results

The 46-document Docker run used Tesseract 5.5.0. Precision, recall, and F1 were equal within each group because both parsers returned the expected number of line items in every document.

| Cohort | Documents | Baseline line F1 | Candidate line F1 |
| --- | ---: | ---: | ---: |
| Overall | 46 | 96.43% | 98.81% |
| Development | 27 | 95.83% | 100.00% |
| Held-out evaluation | 19 | 96.97% | 97.73% |
| Digital PDF | 31 | 100.00% | 100.00% |
| Scanned PDF | 10 | 92.31% | 94.87% |
| PNG or JPEG | 5 | 72.73% | 95.45% |

Both parsers completed all 46 documents, had 100% expected-present header accuracy, and missed zero expected header fields. The candidate recovered six of the nine baseline line mismatches, including one held-out image row, with zero new mismatches. The two remaining scanned rows have description errors and the remaining PNG row has a net amount error. Held-out scanned PDF F1 stayed at 85.71% on four documents.

Mean processing time was 465 ms in the persisted baseline, 422 ms in the same-machine baseline replay, and 484 ms for the candidate. On the same machine both medians were 7 ms. Mean image time went from 800 ms to 1,298 ms, and mean scanned PDF time went from 1,515 ms to 1,557 ms. The original attempts matched all saved Day 04 accuracy and timing reports, and their database hash matched before and after the run. Full results are in [reports/day09](../reports/day09/).

The candidate meets the benchmark criteria for review. The remaining scan errors and the additional image latency warrant evaluation on a broader set of invoices before making it the default.

## Limits and future evaluation

The additional local OCR passes add latency when a row needs a second reading. The candidate depends on a recognizable table heading and reasonably aligned cells. This version leaves handwritten material, complex wrapped rows, and documents with heavily distorted columns to future work. The small synthetic dataset supports repeatable comparisons, while a broader held-out dataset would better measure layout generalization. Future AI-assisted extraction could suggest low-confidence readings for human review, evaluated against the same header, row, and evidence checks before deployment.
