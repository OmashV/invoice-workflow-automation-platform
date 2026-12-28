import os

import httpx


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class InvoiceApi:
    def __init__(self, base_url: str, *, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(base_url=base_url.rstrip("/") + "/api/v1/", trust_env=False,
                                   timeout=httpx.Timeout(30, connect=4), transport=transport)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.client.close()

    def request(self, method: str, path: str, **options) -> httpx.Response:
        try:
            response = self.client.request(method, path.lstrip("/"), **options)
        except httpx.RequestError:
            raise ApiError(503, "BACKEND_UNREACHABLE", "The invoice API is temporarily unavailable. Refresh and try again.") from None
        if response.is_error:
            try:
                error = response.json()["error"]
                raise ApiError(response.status_code, error["code"], error["message"])
            except (ValueError, KeyError, TypeError):
                raise ApiError(response.status_code, "API_REQUEST_FAILED", "The invoice API could not complete the request.") from None
        return response

    def get(self, path: str, **filters) -> dict:
        return self.request("GET", path, params={key: value for key, value in filters.items() if value is not None}).json()

    def optional(self, path: str) -> dict | None:
        try:
            return self.get(path)
        except ApiError as error:
            if error.status != 404:
                raise
            return None

    def upload(self, filename: str, content: bytes, media_type: str) -> dict:
        return self.request("POST", "documents", files={"file": (filename, content, media_type)}).json()

    def file(self, document_id: str) -> bytes:
        return self.request("GET", f"documents/{document_id}/file").content

    def preview(self, document_id: str, page: int) -> tuple[bytes, int]:
        response = self.request("GET", f"documents/{document_id}/preview", params={"page": page})
        return response.content, int(response.headers["X-Document-Pages"])

    def correct(self, document_id: str, payload: dict) -> dict:
        return self.request("PATCH", f"documents/{document_id}/review", json=payload).json()

    def resolve(self, document_id: str, payload: dict) -> dict:
        return self.request("POST", f"documents/{document_id}/resolve-duplicate", json=payload).json()

    def decide(self, document_id: str, payload: dict) -> dict:
        return self.request("POST", f"documents/{document_id}/decision", json=payload).json()


def make_api() -> InvoiceApi:
    return InvoiceApi(os.getenv("INVOICE_API_URL", "http://api:8000"))
