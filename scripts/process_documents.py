import argparse
import json
from collections import Counter
from time import perf_counter
from uuid import UUID

import httpx

from app.models import DocumentStatus

PAGE_SIZE = 100


def select_document_ids(client: httpx.Client, url: str, status: str) -> list[str]:
    selected: dict[str, None] = {}
    offset = 0
    while True:
        response = client.get(url, params={"status": status, "limit": PAGE_SIZE, "offset": offset})
        response.raise_for_status()
        items = response.json()["items"]
        for row in items:
            selected[str(UUID(row["document_id"]))] = None
        if len(items) < PAGE_SIZE:
            return list(selected)
        offset += len(items)


def run_batch(client: httpx.Client, api_url: str, status: str, *, retry: bool = False) -> dict:
    url = f"{api_url.rstrip('/')}/api/v1/documents"
    ids = select_document_ids(client, url, status)
    failures, methods = Counter(), Counter()
    skipped = 0
    attempted = 0
    successful_ms = []
    start = perf_counter()
    for document_id in ids:
        attempted += 1
        try:
            response = client.post(f"{url}/{document_id}/extract", params={"retry": str(retry).lower()})
            data = response.json()
            if response.status_code == 200 and data.get("status") == "EXTRACTED":
                duration = data["duration_ms"]
                method = data["extraction_method"]
                if not isinstance(duration, int) or duration < 0 or method not in {"mixed", "ocr", "native_pdf"}:
                    raise ValueError("Unexpected result metadata")
                successful_ms.append(duration)
                methods[method] += 1
            elif response.status_code in (404, 409):
                skipped += 1
            else:
                code = data.get("error", {}).get("code", f"HTTP_{response.status_code}")
                failures[code] += 1
        except httpx.TimeoutException:
            failures["HTTP_TIMEOUT"] += 1
        except httpx.HTTPError:
            failures["HTTP_ERROR"] += 1
        except (ValueError, KeyError, TypeError, AttributeError):
            failures["INVALID_RESPONSE"] += 1

    return {
        "selected": len(ids), "attempted": attempted, "extracted": len(successful_ms),
        "failed": sum(failures.values()), "skipped": skipped, "methods": dict(methods),
        "total_processing_ms": sum(successful_ms),
        "average_processing_ms": round(sum(successful_ms) / len(successful_ms), 1) if successful_ms else None,
        "batch_elapsed_seconds": round(perf_counter() - start, 3), "failure_reasons": dict(failures),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract selected stored documents sequentially through the API.")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--status", choices=[status.value for status in DocumentStatus], default="RECEIVED")
    parser.add_argument("--retry", action="store_true", help="Explicitly retry documents selected with --status FAILED")
    parser.add_argument("--timeout", type=float, default=420, help="HTTP read timeout in seconds")
    args = parser.parse_args()
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout must be a positive finite number")
    if args.retry != (args.status == DocumentStatus.FAILED):
        parser.error("--status FAILED and --retry must be specified together")
    try:
        with httpx.Client(timeout=httpx.Timeout(args.timeout, connect=5), trust_env=False) as client:
            report = run_batch(client, args.api_url, args.status, retry=args.retry)
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, ValueError, TypeError):
        parser.exit(1, "Could not retrieve the document list. Check the API URL and status filter.\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    if report["failed"]:
        parser.exit(1)


if __name__ == "__main__":
    main()
