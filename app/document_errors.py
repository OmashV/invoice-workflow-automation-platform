class DocumentError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class StorageIntegrityError(Exception):
    """A stored path or its contents disagree with the document metadata."""
