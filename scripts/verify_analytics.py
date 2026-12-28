import argparse
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import mean, median
from uuid import UUID

import httpx
from sqlalchemy import Connection, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db import get_engine
from app.invoice_normalization import normalize_name

RECEIVED_SCOPE = """
SELECT d.id, d.status, i.vendor_id, i.normalized_invoice_number, i.invoice_date, i.due_date,
       i.currency, i.subtotal, i.tax_amount, i.total_amount, r.vendor_id AS request_vendor,
       r.normalized_invoice_number AS request_number, a.decision, a.created_at AS decided_at,
       r.created_at AS submitted_at
FROM documents d
LEFT JOIN invoices i ON i.document_id = d.id
LEFT JOIN approval_requests r ON r.document_id = d.id
LEFT JOIN approval_decisions a ON a.document_id = d.id
WHERE (CAST(:date_from AS date) IS NULL OR (d.created_at AT TIME ZONE 'Asia/Colombo')::date >= :date_from)
  AND (CAST(:date_to AS date) IS NULL OR (d.created_at AT TIME ZONE 'Asia/Colombo')::date <= :date_to)
  AND (CAST(:vendor_id AS uuid) IS NULL OR i.vendor_id = :vendor_id)
  AND (CAST(:status AS text) IS NULL OR d.status = :status)
"""
READY = {"VALIDATED", "PENDING_APPROVAL", "APPROVED"}
IDENTITY_STATES = {"EXTRACTED", "NEEDS_REVIEW", "VALIDATED", "PENDING_APPROVAL", "APPROVED", "REJECTED"}


def duration(values: list) -> dict:
    return {"samples": len(values), "average": mean(values) if values else None, "median": median(values) if values else None}


def amounts(currency: str, rows: list) -> dict:
    summed = sum((row.total_amount for row in rows), Decimal("0.00"))
    approved = [row.total_amount for row in rows if row.status == "APPROVED"]
    pending = [row.total_amount for row in rows if row.status == "PENDING_APPROVAL"]
    return {"currency": currency, "invoice_count": len(rows), "invoice_value": summed,
            "average_invoice_value": (summed / len(rows)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "approved_count": len(approved), "approved_invoice_value": sum(approved, Decimal(0)),
            "pending_approval_count": len(pending), "pending_approval_invoice_value": sum(pending, Decimal(0))}


def reference_values(connection: Connection, cohort: list, blocked: set, tolerance: Decimal) -> dict:
    vendors = list(connection.execute(text("SELECT id, canonical_name, normalized_name, active FROM vendors")))
    names = {row.id: row.canonical_name for row in vendors}
    active_names = defaultdict(list)
    for vendor in vendors:
        if vendor.active:
            active_names[vendor.normalized_name].append(vendor.id)
    identities = Counter()
    for invoice in connection.execute(text("""
        SELECT i.vendor_id, i.normalized_invoice_number, i.extracted_vendor_name, d.status
        FROM invoices i JOIN documents d ON d.id = i.document_id WHERE i.normalized_invoice_number IS NOT NULL
    """)):
        if invoice.status not in IDENTITY_STATES:
            continue
        matches = active_names[normalize_name(invoice.extracted_vendor_name or "")]
        vendor_id = invoice.vendor_id if invoice.status == "APPROVED" and invoice.vendor_id is not None else (
            matches[0] if len(matches) == 1 else None
        )
        if vendor_id is not None:
            identities[(vendor_id, invoice.normalized_invoice_number)] += 1

    ready = [row for row in cohort if row.status in READY]
    by_currency, by_vendor, by_month = defaultdict(list), defaultdict(list), defaultdict(list)
    included = 0
    for row in ready:
        identity = row.vendor_id, row.normalized_invoice_number
        currency = (row.currency or "").upper()
        if (row.id in blocked or identities[identity] > 1 or row.vendor_id not in names or not row.normalized_invoice_number
                or row.invoice_date is None or row.due_date is None or row.due_date < row.invoice_date
                or not re.fullmatch("[A-Z]{3}", currency)):
            continue
        if any(value is None or not value.is_finite() or value < 0 for value in (row.subtotal, row.tax_amount, row.total_amount)):
            continue
        if abs(row.total_amount - row.subtotal - row.tax_amount) > tolerance:
            continue
        if row.status == "PENDING_APPROVAL" and (row.decision is not None or identity != (row.request_vendor, row.request_number)):
            continue
        if row.status == "APPROVED" and (row.decision != "APPROVED" or identity != (row.request_vendor, row.request_number)):
            continue
        included += 1
        by_currency[currency].append(row)
        by_vendor[currency, row.vendor_id].append(row)
        by_month[currency, row.invoice_date.replace(day=1)].append(row)
    return {"by_currency": [amounts(currency, rows) for currency, rows in sorted(by_currency.items())],
            "by_vendor": [amounts(currency, rows) | {"vendor_id": str(vendor), "vendor_name": names[vendor]}
                          for (currency, vendor), rows in sorted(by_vendor.items())],
            "by_month": [amounts(currency, rows) | {"invoice_month": month.isoformat()}
                         for (currency, month), rows in sorted(by_month.items())],
            "excluded_ready_documents": len(ready) - included}


def reference_extraction(connection: Connection, ids: dict) -> dict:
    completed, first = set(), {}
    for row in connection.execute(text("""
        SELECT document_id, method, execution_metadata, structured_output
        FROM extraction_attempts WHERE completed_at IS NOT NULL AND document_id = ANY(CAST(:ids AS uuid[]))
        ORDER BY created_at, id
    """), ids):
        completed.add(row.document_id)
        payload = row.structured_output
        if (isinstance(payload, dict) and {"header", "parser_version"} <= payload.keys()
                and row.execution_metadata.get("error_code") is None):
            first.setdefault(row.document_id, row)
    by_method = defaultdict(list)
    for row in first.values():
        by_method[row.method].append(row)

    def durations(items) -> list:
        return [value for row in items if type(value := row.execution_metadata.get("duration_ms")) in (int, float) and value >= 0]

    return {"attempted_documents": len(completed), "successful_documents": len(first),
            "success_rate": len(first) / len(completed) if completed else None, "processing_ms": duration(durations(first.values())),
            "by_method": [{"method": method, "documents": len(rows), "processing_ms": duration(durations(rows))}
                          for method, rows in sorted(by_method.items())]}


def independent_report(connection: Connection, expected_db: str, filters: dict, tolerance: Decimal) -> dict:
    database = connection.scalar(text("SELECT current_database()"))
    if database != expected_db:
        raise ValueError(f"Expected database {expected_db!r}, connected to {database!r}")
    cohort = list(connection.execute(text(RECEIVED_SCOPE), filters))
    ids = {"ids": [row.id for row in cohort]}
    statuses = Counter(row.status for row in cohort)
    issues = defaultdict(list)
    blocked, duplicates = set(), set()
    for row in connection.execute(text("""
        SELECT document_id, issue_code, severity FROM validation_issues
        WHERE resolved_at IS NULL AND document_id = ANY(CAST(:ids AS uuid[]))
    """), ids):
        issues[row.issue_code, row.severity].append(row.document_id)
        if row.severity in ("ERROR", "WARNING"):
            blocked.add(row.document_id)
        if row.issue_code == "BUSINESS_DUPLICATE":
            duplicates.add(row.document_id)
    exact_uploads = list(connection.scalars(text("""
        SELECT document_id FROM audit_events WHERE event_type = 'DOCUMENT_DUPLICATE_UPLOAD'
        AND document_id = ANY(CAST(:ids AS uuid[]))
    """), ids))
    notifications = list(connection.execute(text("SELECT state, attempt_count FROM notifications WHERE document_id = ANY(CAST(:ids AS uuid[]))"), ids))
    states = Counter(row.state for row in notifications)
    terminal = states["SENT"] + states["FAILED"]
    decisions = {}
    delays = []
    for decision in ("APPROVED", "REJECTED"):
        rows = [row for row in cohort if row.decision == decision]
        timed = [(row.decided_at - row.submitted_at).total_seconds() for row in rows
                 if row.submitted_at is not None and row.decided_at >= row.submitted_at]
        delays.extend(timed)
        decisions[decision] = {"decisions": len(rows), "turnaround_seconds": duration(timed)}
    return {
        "scope": {key: str(value) if value is not None else None for key, value in filters.items()}
        | {"date_basis": "document_received_at", "timezone": "Asia/Colombo"},
        "documents": {"total": len(cohort), "by_status": dict(statuses)},
        "financials": reference_values(connection, cohort, blocked, tolerance),
        "extraction": reference_extraction(connection, ids),
        "review": {"needs_review": statuses["NEEDS_REVIEW"], "documents_with_open_review_issues": len(blocked),
                   "active_issues": [{"issue_code": code, "severity": severity, "issues": len(documents),
                                      "documents": len(set(documents))} for (code, severity), documents in sorted(issues.items())]},
        "duplicates": {"exact_upload_events": len(exact_uploads), "exact_original_documents": len(set(exact_uploads)),
                       "unresolved_business_documents": len(duplicates), "confirmed_business_copies": statuses["DUPLICATE"]},
        "approvals": {"pending_documents": statuses["PENDING_APPROVAL"], "turnaround_seconds": duration(delays), "by_decision": decisions},
        "notifications": {"total": len(notifications), "by_state": dict(states), "delivery_attempts": sum(row.attempt_count for row in notifications),
                          "retried_notifications": sum(row.attempt_count > 1 for row in notifications),
                          "terminal_delivery_rate": states["SENT"] / terminal if terminal else None},
    }


def compare(expected, actual, path: str = "report") -> list[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        different = [f"{path}.{key}" for key in sorted(expected.keys() ^ actual.keys())]
        return different + [issue for key in sorted(expected.keys() & actual.keys())
                            for issue in compare(expected[key], actual[key], f"{path}.{key}")]
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        return [issue for index, (left, right) in enumerate(zip(expected, actual, strict=True))
                for issue in compare(left, right, f"{path}[{index}]")]
    if isinstance(expected, Decimal):
        return [] if isinstance(actual, str) and re.fullmatch(r"-?\d+(\.\d+)?", actual) and expected == Decimal(actual) else [path]
    if isinstance(expected, float):
        return [] if isinstance(actual, (int, float)) and math.isclose(expected, actual, abs_tol=1e-9) else [path]
    return [] if expected == actual else [path]


def main() -> None:
    parser = argparse.ArgumentParser(description="Reconcile analytics JSON independently against read-only PostgreSQL queries.")
    parser.add_argument("--expected-db", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--date-from", type=date.fromisoformat)
    parser.add_argument("--date-to", type=date.fromisoformat)
    parser.add_argument("--vendor-id", type=UUID)
    parser.add_argument("--status")
    parser.add_argument("--output", type=Path, help="Optional reconciliation JSON file")
    args = parser.parse_args()
    filters = {key: getattr(args, key) for key in ("date_from", "date_to", "vendor_id", "status")}
    try:
        with get_engine().connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True) as connection:
            expected = independent_report(connection, args.expected_db, filters, Settings().validation_monetary_tolerance)
        with httpx.Client(timeout=20, trust_env=False) as client:
            response = client.get(f"{args.api_url.rstrip('/')}/api/v1/analytics/summary",
                                  params={key: str(value) for key, value in filters.items() if value is not None})
            response.raise_for_status()
            differences = compare(expected, response.json())
        summary = {"passed": not differences, "database": args.expected_db, "scope": expected["scope"],
                   "checks": {section: not any(path == f"report.{section}" or path.startswith(f"report.{section}.")
                                               for path in differences) for section in expected},
                   "documents_checked": expected["documents"]["total"], "mismatched_fields": differences}
        output = json.dumps(summary, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(output, encoding="utf-8")
        print(output, end="")
    except (ValueError, SQLAlchemyError, httpx.HTTPError, httpx.InvalidURL, OSError) as error:
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Analytics reconciliation failed ({message}).\n")
    if not summary["passed"]:
        parser.exit(1, "Analytics differs from the read-only PostgreSQL reference.\n")


if __name__ == "__main__":
    main()
