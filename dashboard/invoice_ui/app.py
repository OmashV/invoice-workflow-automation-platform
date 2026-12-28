import streamlit as st

from invoice_ui.analytics import analytics
from invoice_ui.api import ApiError, make_api
from invoice_ui.components import error_notice
from invoice_ui.pages import audit_history, documents, notifications, overview, upload_invoices
from invoice_ui.queues import approval_queue, review_queue

PAGES = {
    "Overview": overview,
    "Analytics": analytics,
    "Upload Invoices": upload_invoices,
    "Document Management": documents,
    "Human Review Queue": review_queue,
    "Approval Queue": approval_queue,
    "Audit History": audit_history,
    "Notifications": notifications,
}


def render() -> None:
    st.set_page_config(page_title="Invoice Operations", page_icon=":material/receipt_long:", layout="wide")
    st.sidebar.title("Invoice Operations")
    page = st.sidebar.radio("Workspace", tuple(PAGES), label_visibility="collapsed")
    st.sidebar.divider()
    st.sidebar.caption("Local simulation · reviewer and approver identities are supplied by the user.")
    st.title(page)
    st.button("Refresh", icon=":material/refresh:", key=f"refresh-{page}")
    try:
        with make_api() as api:
            PAGES[page](api)
    except ApiError as error:
        error_notice(error)
