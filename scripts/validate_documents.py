import argparse
import json
from collections import Counter

import httpx

from app.validation_schemas import ValidationResult
from app.validation_service import MUTABLE_STATUSES
from scripts.process_documents import select_document_ids


def run_batch(client: httpx.Client, api_url: str, status: str, *, revalidate: bool = False) -> dict:
    url = f"{api_url.rstrip('/')}/api/v1/documents"
    document_ids = select_document_ids(client, url, status)
    outcomes, issues, severities, failures = Counter(), Counter(), Counter(), Counter()
    for document_id in document_ids:
        try:
            response = client.post(f"{url}/{document_id}/validate", params={"revalidate": revalidate})
            if response.status_code != 200:
                try:
                    code = response.json()["error"]["code"]
                except (ValueError, KeyError, TypeError):
                    code = f"HTTP_{response.status_code}"
                failures[code] += 1
                continue
            result = ValidationResult.model_validate(response.json())
            if str(result.document_id) != document_id or result.outcome != result.status:
                raise ValueError("Unexpected validation result")
            outcomes[result.outcome] += 1
            issues.update(issue.issue_code for issue in result.issues if issue.resolved_at is None)
            severities.update(issue.severity for issue in result.issues if issue.resolved_at is None)
        except httpx.TimeoutException:
            failures["HTTP_TIMEOUT"] += 1
        except httpx.HTTPError:
            failures["HTTP_ERROR"] += 1
        except (TypeError, ValueError):
            failures["INVALID_RESPONSE"] += 1
    return {
        "selected": len(document_ids), "attempted": len(document_ids), "validated": outcomes["VALIDATED"],
        "needs_review": outcomes["NEEDS_REVIEW"], "failed": sum(failures.values()), "issue_counts": dict(issues),
        "severity_counts": dict(severities), "failure_reasons": dict(failures),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate selected invoices through the document API.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--status", choices=sorted(MUTABLE_STATUSES), default="EXTRACTED")
    parser.add_argument("--revalidate", action="store_true")
    parser.add_argument("--timeout", type=float, default=60, help="HTTP read timeout in seconds")
    args = parser.parse_args()
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout must be a positive finite number")
    try:
        with httpx.Client(timeout=httpx.Timeout(args.timeout, connect=5), trust_env=False) as client:
            report = run_batch(client, args.api_url, args.status, revalidate=args.revalidate)
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError):
        parser.exit(1, "Could not retrieve the document list. Check the API URL and status filter.\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    if report["failed"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
