from unicodedata import normalize


def normalize_name(name: str) -> str:
    return " ".join(normalize("NFKC", name).casefold().split())


def normalize_invoice_number(number: str | None) -> str | None:
    return number.casefold() if number and number.strip() else None
