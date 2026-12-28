from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from invoice_ui.api import ApiError, InvoiceApi

PAGE_SIZE = 20
STATUSES = ("RECEIVED", "PROCESSING", "EXTRACTED", "NEEDS_REVIEW", "VALIDATED", "PENDING_APPROVAL",
            "APPROVED", "REJECTED", "FAILED", "DUPLICATE")
STATUS_COLORS = {"NEEDS_REVIEW": "orange", "PENDING_APPROVAL": "blue", "APPROVED": "green", "VALIDATED": "green",
                 "REJECTED": "red", "FAILED": "red", "SENT": "green", "RETRY": "orange"}
HEADER_LABELS = {
    "invoice_number": "Invoice number", "extracted_vendor_name": "Vendor name", "invoice_date": "Invoice date",
    "due_date": "Due date", "currency": "Currency", "subtotal": "Subtotal", "tax_amount": "Tax", "total_amount": "Total",
}
COLOMBO = ZoneInfo("Asia/Colombo")


def label(value: str | None) -> str:
    return value.replace("_", " ").capitalize() if value else "—"


def timestamp(value: str | None) -> str:
    return datetime.fromisoformat(value).astimezone(COLOMBO).strftime("%d %b %Y · %H:%M") if value else "—"


def status_badge(value: str) -> None:
    st.badge(label(value), color=STATUS_COLORS.get(value, "gray"))


def error_notice(error: ApiError) -> None:
    st.error(f"{error} ({error.code})")


def pager(api: InvoiceApi, path: str, scope: str, **filters) -> list[dict]:
    page_key, filters_key = f"{scope}-page", f"{scope}-filters"
    if st.session_state.get(filters_key) != filters:
        st.session_state[filters_key] = filters
        st.session_state[page_key] = 0
    page = st.session_state[page_key]
    items = api.get(path, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE, **filters)["items"]

    def change_page(value: int) -> None:
        st.session_state[page_key] = value

    back, onward, indicator = st.columns([1, 1, 5])
    back.button("Previous", disabled=page == 0, key=f"{scope}-previous", on_click=change_page, args=(page - 1,))
    onward.button("Next", disabled=len(items) <= PAGE_SIZE, key=f"{scope}-next", on_click=change_page, args=(page + 1,))
    indicator.caption(f"Page {page + 1}")
    return items[:PAGE_SIZE]


def choose_document(items: list[dict], scope: str) -> dict | None:
    if not items:
        st.info("No documents on this page.")
        return None
    by_id = {row["document_id"]: row for row in items}
    selected = st.selectbox("Open invoice", list(by_id), key=f"{scope}-document",
                            format_func=lambda doc_id: f"{by_id[doc_id]['original_filename']} · {doc_id[:8]}")
    return by_id[selected]


def document_table(items: list[dict]) -> None:
    if items:
        st.dataframe([{"File": row["original_filename"], "Status": label(row["status"]),
                       "Size (KiB)": round(row["file_size"] / 1024, 1), "Received (SLST)": timestamp(row["received_at"]),
                       "Document ID": row["document_id"]} for row in items], hide_index=True, width="stretch")


def audit_table(items: list[dict]) -> None:
    if not items:
        st.info("No matching audit events.")
        return
    st.dataframe([{"Time (SLST)": timestamp(row["created_at"]), "Event": label(row["event_type"]), "Actor": row["actor"],
                   "From": label(row["previous_status"]), "To": label(row["new_status"]),
                   "Document ID": row["document_id"], "Execution": row.get("execution_id") or "—",
                   "Error": row.get("error_code") or "—"} for row in items], hide_index=True, width="stretch")


def invoice_data(header: dict, lines: list[dict]) -> None:
    st.table([{"Field": display, "Value": str(header[field]) if header.get(field) is not None else "—"}
              for field, display in HEADER_LABELS.items()])
    if lines:
        st.dataframe(lines, hide_index=True, width="stretch")
    else:
        st.caption("No line items are available.")


def extraction_context(extraction: dict) -> None:
    st.caption(f"Method: {label(extraction.get('extraction_method'))} · Parser: {extraction.get('parser_version', '—')}")
    confidence = extraction.get("ocr_confidence")
    if confidence:
        st.caption(f"Mean OCR confidence {confidence['mean']:.1f}% across {confidence['word_count']} words")
    warnings = extraction.get("warnings", [])
    if warnings:
        st.warning("Extraction warnings\n\n" + "\n".join(f"- {warning}" for warning in warnings))


def issue_list(issues: list[dict]) -> None:
    if not issues:
        st.caption("No open validation issues.")
        return
    st.dataframe([{"Severity": label(issue["severity"]), "Code": issue["issue_code"], "Field": issue["affected_field"] or "—",
                   "Finding": issue["message"]} for issue in issues], hide_index=True, width="stretch")


def original_document(api: InvoiceApi, document: dict) -> None:
    doc_id, name, media_type = document["document_id"], document["original_filename"], document["content_type"]
    content = None
    try:
        if media_type == "application/pdf":
            page = st.number_input("PDF page", min_value=1, step=1, key=f"preview-{doc_id}")
            preview, pages = api.preview(doc_id, page)
            st.image(preview, caption=f"Page {page} of {pages}", width="stretch")
        else:
            content = api.file(doc_id)
            st.image(content, width="stretch")
    except ApiError as error:
        error_notice(error)
    if st.button("Prepare original download", key=f"prepare-{doc_id}"):
        try:
            if content is None:
                content = api.file(doc_id)
            st.download_button("Download original", content, file_name=name, mime=media_type, key=f"download-{doc_id}")
        except ApiError as error:
            error_notice(error)
