import os

import streamlit as st

from invoice_ui.api import ApiError, InvoiceApi
from invoice_ui.components import (
    STATUSES, audit_table, choose_document, document_table, error_notice, extraction_context, invoice_data,
    issue_list, label, original_document, pager, status_badge, timestamp,
)


def overview(api: InvoiceApi) -> None:
    data = api.get("overview")
    counts = data["status_counts"]
    metrics = [
        ("Total documents", data["total_documents"]), ("Extraction complete", data["successful_extractions"]),
        ("Needs review", counts.get("NEEDS_REVIEW", 0)), ("Pending approval", counts.get("PENDING_APPROVAL", 0)),
        ("Approved", counts.get("APPROVED", 0)), ("Rejected", counts.get("REJECTED", 0)),
    ]
    for start in (0, 3):
        for column, (name, value) in zip(st.columns(3), metrics[start:start + 3]):
            column.metric(name, value, border=True)
    st.caption("Extraction queue · " + " · ".join(f"{label(state)} {counts.get(state, 0)}"
                                                   for state in ("RECEIVED", "PROCESSING", "FAILED")))
    st.subheader("Recent activity")
    audit_table(api.get("audit/events", limit=8)["items"])


def upload_invoices(api: InvoiceApi) -> None:
    files = st.file_uploader("Choose invoice files", type=["pdf", "png", "jpg", "jpeg"], accept_multiple_files=True)
    if not files:
        return
    st.dataframe([{"File": file.name, "Format": file.type or "Unknown", "Size (KiB)": round(file.size / 1024, 1)}
                  for file in files], hide_index=True, width="stretch")
    if not st.button("Upload invoices", type="primary"):
        return
    progress = st.progress(0, text="Uploading invoices")
    results = []
    for index, file in enumerate(files, start=1):
        try:
            result = api.upload(file.name, file.getvalue(), file.type or "application/octet-stream")
            results.append({"File": file.name, "Result": "Exact duplicate" if result["is_duplicate"] else "Received",
                            "Status": label(result["status"]), "Document ID": result["document_id"]})
        except ApiError as error:
            results.append({"File": file.name, "Result": "Upload failed", "Status": error.code, "Document ID": "—"})
            st.error(f"{file.name} — {error}")
        progress.progress(index / len(files), text=f"Processed {index} of {len(files)} files")
    st.dataframe(results, hide_index=True, width="stretch")
    if any(row["Result"] == "Received" for row in results):
        st.success("New invoices entered the intake queue for the published n8n workflow.")


def documents(api: InvoiceApi) -> None:
    left, right = st.columns([2, 1])
    query = left.text_input("Search filename, vendor, invoice number, hash or ID", max_chars=160)
    status = right.selectbox("Workflow status", [None, *STATUSES], format_func=lambda value: label(value) if value else "All statuses")
    rows = pager(api, "documents", "documents", q=query.strip() or None, status=status)
    document_table(rows)
    selected = choose_document(rows, "documents")
    if selected is None:
        return
    doc_id = selected["document_id"]
    document = api.get(f"documents/{doc_id}")
    extraction = api.optional(f"documents/{doc_id}/extraction")
    st.subheader(document["original_filename"])
    status_badge(document["status"])
    with st.expander("File metadata and preview"):
        st.text(f"Document ID: {doc_id}\nSHA-256: {document['sha256']}\n"
                f"Content type: {document['content_type']}\nReceived: {timestamp(document['received_at'])} SLST")
        original_document(api, document)
    if extraction is None:
        st.info("Extraction details will appear after processing starts.")
        return
    if extraction.get("error_code"):
        st.warning(f"Extraction reported {extraction['error_code']}.")
    candidate = extraction.get("candidate_invoice")
    if candidate:
        st.subheader("Current invoice candidate")
        invoice_data(candidate["header"], candidate["line_items"])
    with st.expander("Original extraction"):
        extraction_context(extraction)
        invoice_data(extraction["header"], extraction["line_items"])
        if extraction.get("pages"):
            st.dataframe(extraction["pages"], hide_index=True, width="stretch")


def audit_history(api: InvoiceApi) -> None:
    query = st.text_input("Search event, actor or document ID", max_chars=160)
    left, right = st.columns(2)
    event_type = left.text_input("Exact event code", max_chars=64, placeholder="APPROVAL_REQUESTED")
    actor = right.text_input("Actor contains", max_chars=120)
    items = pager(api, "audit/events", "audit", q=query.strip() or None, event_type=event_type.strip().upper() or None,
                  actor=actor.strip() or None)
    audit_table(items)


def notifications(api: InvoiceApi) -> None:
    st.link_button("Open local Mailpit inbox", os.getenv("MAILPIT_INBOX_URL", "http://localhost:8025"))
    left, middle, right = st.columns(3)
    kind = left.selectbox("Notification type", [None, "REVIEW_REQUIRED", "APPROVAL_REQUESTED", "INVOICE_APPROVED",
                                                "INVOICE_REJECTED", "PROCESSING_FAILED"],
                          format_func=lambda value: label(value) if value else "All types")
    state = middle.selectbox("Delivery status", [None, "PENDING", "SENDING", "RETRY", "SENT", "FAILED"],
                             format_func=lambda value: label(value) if value else "All statuses")
    recipient = right.selectbox("Recipient", [None, "review@example.invalid", "approvals@example.invalid",
                                              "finance@example.invalid", "operations@example.invalid"],
                                format_func=lambda value: value or "All recipients")
    doc_id = st.text_input("Exact document ID", max_chars=36)
    rows = pager(api, "notifications", "notifications", state=state, recipient=recipient, notification_type=kind,
                 document_id=doc_id.strip() or None)
    if not rows:
        st.info("No matching notifications.")
        return
    st.dataframe([{"Type": label(row["notification_type"]), "Recipient": row["recipient"], "Status": label(row["state"]),
                   "Document ID": row["document_id"], "Created (SLST)": timestamp(row["created_at"]),
                   "Last attempt (SLST)": timestamp(row["last_attempt_at"]), "Sent (SLST)": timestamp(row["sent_at"]),
                   "Next attempt (SLST)": timestamp(row["next_attempt_at"]), "Retries": row["retry_count"],
                   "Last error": row["last_error_code"] or "—"} for row in rows], hide_index=True, width="stretch")
