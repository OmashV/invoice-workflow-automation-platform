import csv
from decimal import Decimal
from io import StringIO

import altair as alt
import pandas as pd
import streamlit as st

from invoice_ui.api import InvoiceApi
from invoice_ui.components import STATUSES, label

TEAL = "#155E63"


def percent(value: float | None) -> str:
    return f"{value:.1%}" if value is not None else "—"


def number(value: float | None, unit: str) -> str:
    return f"{value:,.1f} {unit}" if value is not None else "—"


def money(value: str, currency: str) -> str:
    return f"{currency} {Decimal(value):,.2f}"


def export_csv(rows: list[dict]) -> bytes:
    buffer = StringIO(newline="")
    fields = list(dict.fromkeys(field for row in rows for field in row))
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({field: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r"))
                         else value for field, value in row.items()})
    return buffer.getvalue().encode("utf-8-sig")


def metrics_tree(values: dict, path: str = "") -> list[dict]:
    rows = []
    for key, value in values.items():
        current = f"{path}.{key}" if path else key
        if isinstance(value, dict):
            rows.extend(metrics_tree(value, current))
        elif isinstance(value, list):
            for index, item in enumerate(value, start=1):
                identity = item.get("method") or item.get("issue_code") or str(index)
                rows.extend(metrics_tree(item, f"{current}.{identity}"))
        else:
            rows.append({"metric": current, "value": value})
    return rows


def horizontal_bars(rows: list[dict], category: str, value: str, *, color: str = TEAL) -> None:
    chart = alt.Chart(pd.DataFrame(rows)).mark_bar(color=color, cornerRadiusEnd=4).encode(
        x=alt.X(f"{value}:Q", title=value), y=alt.Y(f"{category}:N", sort="-x", title=None),
        tooltip=[alt.Tooltip(f"{category}:N"), alt.Tooltip(f"{value}:Q", format=",.2f")],
    ).properties(height=max(130, 27 * len(rows)))
    st.altair_chart(chart, width="stretch")


def finance(data: dict) -> None:
    st.subheader("Invoice values by currency")
    if not data["by_currency"]:
        st.info("This selection has no eligible invoice values.")
        return
    totals = {row["currency"]: row for row in data["by_currency"]}
    currency = st.selectbox("Reporting currency", list(totals))
    current = totals[currency]
    for column, key, title in zip(st.columns(3),
                                  ("approved_invoice_value", "pending_approval_invoice_value", "average_invoice_value"),
                                  ("Approved invoice value", "Pending approval value", "Average invoice value")):
        column.metric(title, money(current[key], currency), border=True)
    st.caption("An approval records invoice value. Payment transactions are outside this dashboard.")
    st.dataframe(data["by_currency"], hide_index=True, width="stretch")
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Monthly invoice value")
        monthly = [{"Month": row["invoice_month"], "Value": float(Decimal(row["invoice_value"]))}
                   for row in data["by_month"] if row["currency"] == currency]
        if monthly:
            chart = alt.Chart(pd.DataFrame(monthly)).mark_line(color=TEAL, point=True).encode(
                x=alt.X("Month:T", title="Printed invoice month", axis=alt.Axis(format="%b %Y")),
                y=alt.Y("Value:Q", title=f"Invoice value ({currency})"),
                tooltip=[alt.Tooltip("Month:T", format="%b %Y"), alt.Tooltip("Value:Q", format=",.2f")],
            ).properties(height=250)
            st.altair_chart(chart, width="stretch")
    with right:
        st.subheader("Top vendors")
        vendors = sorted((row for row in data["by_vendor"] if row["currency"] == currency),
                         key=lambda row: Decimal(row["invoice_value"]), reverse=True)[:10]
        if vendors:
            horizontal_bars([{"Vendor": row["vendor_name"], f"Value ({currency})": float(Decimal(row["invoice_value"]))}
                             for row in vendors], "Vendor", f"Value ({currency})")
    if data["excluded_ready_documents"]:
        st.caption(f"{data['excluded_ready_documents']} invoices in ready workflow states were excluded from the value totals.")


def workflow(report: dict) -> None:
    first, second = st.columns(2)
    with first:
        st.subheader("Invoice status distribution")
        statuses = report["documents"]["by_status"]
        if statuses:
            horizontal_bars([{"Status": label(status), "Documents": count} for status, count in statuses.items()], "Status", "Documents")
        st.subheader("Duplicates")
        duplicates = report["duplicates"]
        st.dataframe([{"Measure": label(key), "Count": value} for key, value in duplicates.items()], hide_index=True, width="stretch")
    with second:
        st.subheader("Active validation issues")
        issues = report["review"]["active_issues"]
        if issues:
            horizontal_bars([{"Issue": f"{label(row['severity'])} · {label(row['issue_code'])}", "Open issues": row["issues"]}
                             for row in issues], "Issue", "Open issues", color="#A25729")
        else:
            st.info("No active validation issues in this selection.")
        st.caption(f"Documents with review issues · {report['review']['documents_with_open_review_issues']}")
    st.subheader("Approval turnaround")
    st.dataframe([{"Decision": label(decision), "Decisions": value["decisions"], "Timed decisions": value["turnaround_seconds"]["samples"],
                   "Average": number(value["turnaround_seconds"]["average"], "s"),
                   "Median": number(value["turnaround_seconds"]["median"], "s")}
                  for decision, value in report["approvals"]["by_decision"].items()], hide_index=True, width="stretch")


def extraction(data: dict) -> None:
    st.subheader("Extraction performance by method")
    total = data["processing_ms"]
    st.caption(f"{data['successful_documents']} of {data['attempted_documents']} documents with a completed attempt succeeded. "
               f"Average {number(total['average'], 'ms')} · Median {number(total['median'], 'ms')}")
    if not data["by_method"]:
        st.info("No successful extraction methods in this selection.")
        return
    rows = [{"Method": label(row["method"]), "Documents": row["documents"], "Timed documents": row["processing_ms"]["samples"],
             "Average (ms)": row["processing_ms"]["average"], "Median (ms)": row["processing_ms"]["median"]}
            for row in data["by_method"]]
    st.dataframe(rows, hide_index=True, width="stretch")
    times = [{"Method": row["Method"], "Timing": key, "Milliseconds": row[key]} for row in rows
             for key in ("Average (ms)", "Median (ms)") if row[key] is not None]
    if times:
        chart = alt.Chart(pd.DataFrame(times)).mark_bar().encode(
            x=alt.X("Method:N", title=None), xOffset="Timing:N", y="Milliseconds:Q", color="Timing:N",
            tooltip=["Method:N", "Timing:N", alt.Tooltip("Milliseconds:Q", format=",.1f")],
        ).properties(height=240)
        st.altair_chart(chart, width="stretch")


def delivery(data: dict) -> None:
    st.subheader("Notification delivery")
    for column, heading, value in zip(st.columns(3), ("Terminal delivery rate", "Delivery attempts", "Retried notifications"),
                                      (percent(data["terminal_delivery_rate"]), data["delivery_attempts"], data["retried_notifications"])):
        column.metric(heading, value, border=True)
    if data["by_state"]:
        horizontal_bars([{"State": label(state), "Notifications": count} for state, count in data["by_state"].items()],
                        "State", "Notifications")
    else:
        st.info("No notifications in this selection.")


def analytics(api: InvoiceApi) -> None:
    vendors = {vendor["id"]: vendor for vendor in api.get("analytics/vendors")}
    from_col, to_col, vendor_col, status_col = st.columns(4)
    received_from = from_col.date_input("Received from", value=None)
    received_to = to_col.date_input("Received through", value=None)
    vendor = vendor_col.selectbox("Vendor", [None, *vendors], format_func=lambda key: vendors[key]["canonical_name"] if key else "All vendors")
    status = status_col.selectbox("Current workflow status", [None, *STATUSES], format_func=lambda key: label(key) if key else "All statuses")
    if received_from and received_to and received_from > received_to:
        st.warning("The start date must be on or before the end date.")
        return
    report = api.get("analytics/summary", date_from=received_from.isoformat() if received_from else None,
                     date_to=received_to.isoformat() if received_to else None, vendor_id=vendor, status=status)
    st.caption("Date filters use local intake dates in Asia/Colombo. The report shows current workflow state for those invoices.")
    metrics = [("Documents", report["documents"]["total"]), ("Extraction success", percent(report["extraction"]["success_rate"])),
               ("Needs review", report["review"]["needs_review"]), ("Pending approval", report["approvals"]["pending_documents"])]
    for column, (heading, value) in zip(st.columns(4), metrics):
        column.metric(heading, value, border=True)
    if report["documents"]["total"] == 0:
        st.info("No documents match these filters.")
    values_tab, workflow_tab, extraction_tab, delivery_tab = st.tabs(("Invoice values", "Workflow", "Extraction", "Notifications"))
    with values_tab:
        finance(report["financials"])
    with workflow_tab:
        workflow(report)
    with extraction_tab:
        extraction(report["extraction"])
    with delivery_tab:
        delivery(report["notifications"])
    values = [dict(row, grouping=key) for key in ("by_currency", "by_vendor", "by_month") for row in report["financials"][key]]
    first, second = st.columns(2)
    first.download_button("Export invoice values CSV", export_csv(values), "invoice-values.csv", "text/csv", disabled=not values)
    operations = {key: value for key, value in report.items() if key != "financials"}
    second.download_button("Export operational metrics CSV", export_csv(metrics_tree(operations)), "invoice-operations.csv", "text/csv")
