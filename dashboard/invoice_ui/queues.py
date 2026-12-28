import pandas as pd
import streamlit as st

from invoice_ui.api import ApiError, InvoiceApi
from invoice_ui.components import (
    HEADER_LABELS, choose_document, error_notice, extraction_context, invoice_data, issue_list, label, original_document,
    pager, status_badge, timestamp,
)

LINE_FIELDS = ("line_number", "description", "quantity", "unit_price", "net_line_amount", "line_tax_amount")
ACKNOWLEDGEABLE = {"LOW_OCR_CONFIDENCE", "AMBIGUOUS_EXTRACTION"}


def replacement_lines(frame: pd.DataFrame) -> list[dict]:
    rows = []
    for record in frame.to_dict(orient="records"):
        if pd.isna(record["line_number"]):
            raise ValueError("Enter a line number for each remaining row.")
        row = {"line_number": int(record["line_number"])}
        for field in LINE_FIELDS[1:]:
            value = record[field]
            row[field] = None if pd.isna(value) else str(value).strip() or None
        rows.append(row)
    return rows


def correction_form(api: InvoiceApi, doc_id: str, detail: dict) -> None:
    candidate = detail["candidate_invoice"]
    header = candidate["header"]
    warnings = {issue["id"]: issue for issue in detail["issues"]
                if issue["severity"] == "WARNING" and issue["issue_code"] in ACKNOWLEDGEABLE}
    version = detail["review_version"]
    suffix = f"{doc_id}-{version}"
    with st.form(f"correction-{suffix}"):
        st.caption(f"Review version {version}. Enter dates as YYYY-MM-DD and amounts as decimal values.")
        columns = st.columns(2)
        changes = {}
        for index, (field, title) in enumerate(HEADER_LABELS.items()):
            original = header.get(field)
            value = columns[index % 2].text_input(title, value=str(original) if original is not None else "",
                                                 key=f"{field}-{suffix}").strip() or None
            if value != (str(original) if original is not None else None):
                changes[field] = value
        st.markdown("**Editable line items**")
        original_lines = pd.DataFrame(candidate["line_items"], columns=LINE_FIELDS)
        original_lines["line_number"] = original_lines["line_number"].astype("Int64")
        for field in LINE_FIELDS[1:]:
            original_lines[field] = original_lines[field].astype("string")
        edited = st.data_editor(original_lines, key=f"lines-{suffix}", num_rows="dynamic", hide_index=True, width="stretch",
                               column_config={"line_number": st.column_config.NumberColumn("Line", min_value=1, step=1, required=True)})
        acknowledged = []
        if warnings:
            acknowledged = st.multiselect("Acknowledge extraction warnings", list(warnings),
                                          format_func=lambda item: warnings[item]["message"], key=f"ack-{suffix}")
        reviewer = st.text_input("Reviewer identity", key=f"reviewer-{suffix}", max_chars=120)
        reason = st.text_area("Correction reason", key=f"reason-{suffix}", max_chars=2000)
        submitted = st.form_submit_button("Save and revalidate", type="primary")
    if not submitted:
        return
    if not reviewer.strip() or not reason.strip():
        st.error("Enter a reviewer identity and a reason.")
        return
    try:
        lines = replacement_lines(edited)
        payload = {"expected_version": version, "reviewer": reviewer.strip(), "reason": reason.strip()}
        if changes:
            payload["fields"] = changes
        if lines != replacement_lines(original_lines):
            payload["line_items"] = lines
        if acknowledged:
            payload["acknowledge_issue_ids"] = acknowledged
        if len(payload) == 3:
            st.info("Change a field or line item, or acknowledge an extraction warning.")
            return
        result = api.correct(doc_id, payload)
    except ValueError as error:
        st.error(str(error))
        return
    except ApiError as error:
        error_notice(error)
        return
    st.success(f"Review saved. Revalidation outcome: {label(result['document']['status'])}.")
    issue_list(result["issues"])


def duplicate_resolution(api: InvoiceApi, doc_id: str, detail: dict) -> None:
    peers = sorted({related for issue in detail["issues"] if issue["issue_code"] == "BUSINESS_DUPLICATE"
                    for related in issue["related_document_ids"]})
    if not peers:
        return
    group = [doc_id, *peers]
    with st.expander("Resolve business duplicate group"):
        st.caption("Compare the original attachments before selecting the invoice to keep.")
        members = {member: api.get(f"documents/{member}") for member in group}
        canonical = st.selectbox("Canonical invoice", group, key=f"canonical-{doc_id}",
                                 format_func=lambda member: f"{members[member]['original_filename']} · {member[:8]}")
        st.write("Copies to archive", [f"{members[member]['original_filename']} · {member}" for member in group if member != canonical])
        version = detail["review_version"] if canonical == doc_id else api.get(f"documents/{canonical}/review")["review_version"]
        with st.form(f"duplicate-{doc_id}-{canonical}-{version}"):
            reviewer = st.text_input("Duplicate reviewer identity", max_chars=120)
            reason = st.text_area("Duplicate resolution reason", max_chars=2000)
            confirmed = st.checkbox("I compared the original attachments and confirm this selection.")
            submit = st.form_submit_button("Confirm duplicate copies", type="primary")
        if submit:
            if not reviewer.strip() or not reason.strip() or not confirmed:
                st.error("Enter a reviewer and reason, then confirm the selection.")
                return
            try:
                result = api.resolve(canonical, {"expected_version": version, "reviewer": reviewer, "reason": reason,
                                                 "duplicate_document_ids": [member for member in group if member != canonical]})
            except ApiError as error:
                error_notice(error)
                return
            st.success(f"Duplicate copies archived. The canonical invoice is {label(result['status']).lower()}.")


def review_queue(api: InvoiceApi) -> None:
    left, right = st.columns(2)
    issue = left.text_input("Validation issue code", max_chars=64)
    severity = right.selectbox("Issue severity", [None, "ERROR", "WARNING"], format_func=lambda value: label(value) if value else "Any severity")
    rows = pager(api, "review/queue", "review", issue_code=issue.strip().upper() or None, severity=severity)
    selected = choose_document(rows, "review")
    if selected is None:
        return
    doc_id = selected["document_id"]
    detail = api.get(f"documents/{doc_id}/review")
    status_badge(detail["document"]["status"])
    source, fields = st.columns(2)
    with source:
        st.subheader("Original invoice")
        original_document(api, detail["document"])
    with fields:
        st.subheader("Current invoice candidate")
        invoice_data(detail["candidate_invoice"]["header"], detail["candidate_invoice"]["line_items"])
        with st.expander("Original extracted fields"):
            invoice_data(detail["extraction"]["header"], detail["extraction"]["line_items"])
        extraction_context(detail["extraction"])
    st.subheader("Validation issues")
    issue_list(detail["issues"])
    if detail["document"]["status"] == "NEEDS_REVIEW":
        st.subheader("Correct invoice")
        correction_form(api, doc_id, detail)
        duplicate_resolution(api, doc_id, detail)


def approval_queue(api: InvoiceApi) -> None:
    rows = pager(api, "documents", "approval", status="PENDING_APPROVAL")
    selected = choose_document(rows, "approval")
    if selected is None:
        return
    doc_id = selected["document_id"]
    history = api.get(f"documents/{doc_id}/approvals")
    detail = api.get(f"documents/{doc_id}/review")
    status_badge(history["status"])
    if submission := history.get("submission"):
        st.text(f"Submitted by {submission['submitter']} · {timestamp(submission['created_at'])} SLST")
    st.subheader("Invoice details")
    invoice_data(detail["candidate_invoice"]["header"], detail["candidate_invoice"]["line_items"])
    st.subheader("Validation issues")
    issue_list(detail["issues"])
    if history["status"] != "PENDING_APPROVAL":
        return
    with st.form(f"decision-{doc_id}"):
        decision = st.selectbox("Decision", ["APPROVED", "REJECTED"], index=None, format_func=label, placeholder="Choose a decision")
        approver = st.text_input("Approver identity", max_chars=120)
        comment = st.text_area("Decision comment", max_chars=2000)
        submit = st.form_submit_button("Record decision", type="primary")
    if submit:
        if decision is None or not approver.strip() or not comment.strip():
            st.error("Choose a decision and enter an approver identity and comment.")
            return
        try:
            result = api.decide(doc_id, {"decision": decision, "approver": approver, "comment": comment})
        except ApiError as error:
            error_notice(error)
            return
        st.success(f"Decision recorded. The invoice is {label(result['status']).lower()}.")
