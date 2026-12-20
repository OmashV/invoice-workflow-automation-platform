import json
from pathlib import Path
from unicodedata import normalize

VENDOR_MASTER = Path(__file__).resolve().parents[1] / "data" / "synthetic" / "vendors.json"


def normalize_name(name: str) -> str:
    return " ".join(normalize("NFKC", name).casefold().split())


def load_vendors() -> list[dict[str, str]]:
    vendors = json.loads(VENDOR_MASTER.read_text(encoding="utf-8"))
    if len(vendors) != 8 or len({vendor["vendor_code"] for vendor in vendors}) != 8:
        raise ValueError("The synthetic vendor master must have eight unique vendor codes")
    return vendors
