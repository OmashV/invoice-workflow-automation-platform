import json
import re
from pathlib import Path

WORKFLOWS = {
    "invoice_automation.json": "invoice-automation",
    "invoice_notifications.json": "invoice-notifications",
}
PRIVATE_KEYS = {"apikey", "authorization", "clientsecret", "credentials", "password", "pindata", "secret", "token"}
LOCAL_URL = "http://api:8000/api/v1/"


def contains_private_data(value) -> bool:
    if isinstance(value, dict):
        return any((re.sub(r"[^a-z]", "", key.lower()) in PRIVATE_KEYS and bool(item))
                   or contains_private_data(item) for key, item in value.items())
    if isinstance(value, list):
        return any(contains_private_data(item) for item in value)
    if isinstance(value, str):
        return bool(re.search(r"\b(?:Bearer|Basic)\s+\S+|-----BEGIN [A-Z ]+PRIVATE KEY-----", value))
    return False


def validate(path: Path, webhook_path: str) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload["active"] is not False or contains_private_data(payload):
        raise ValueError("export must be inactive and free of pinned data or credentials")
    nodes = {node["name"]: node for node in payload["nodes"]}
    if not nodes or len(nodes) != len(payload["nodes"]) or len({node["id"] for node in nodes.values()}) != len(nodes):
        raise ValueError("node IDs and names must be unique")
    types = {node["type"] for node in nodes.values()}
    triggers = {"n8n-nodes-base.scheduleTrigger", "n8n-nodes-base.manualTrigger", "n8n-nodes-base.webhook"}
    if not triggers <= types:
        raise ValueError("missing a schedule, manual, or webhook trigger")
    webhooks = [node["parameters"] for node in nodes.values() if node["type"] == "n8n-nodes-base.webhook"]
    if len(webhooks) != 1 or webhooks[0]["path"] != webhook_path or webhooks[0]["httpMethod"] != "POST":
        raise ValueError("production webhook path or method changed")
    for node in nodes.values():
        if node["type"] != "n8n-nodes-base.httpRequest":
            continue
        url = node["parameters"]["url"]
        if not url.startswith((LOCAL_URL, "={{ '" + LOCAL_URL)) or "/decision" in url:
            raise ValueError("workflow HTTP requests must target local API operations other than final decisions")
    for source, connections in payload["connections"].items():
        if source not in nodes:
            raise ValueError("connection has an unknown source")
        for ports in connections.values():
            for edges in ports:
                if any(edge["node"] not in nodes for edge in edges):
                    raise ValueError("connection has an unknown destination")


def main() -> None:
    root = Path(__file__).resolve().parents[1] / "workflows"
    for name, webhook_path in WORKFLOWS.items():
        try:
            validate(root / name, webhook_path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise SystemExit(f"{name}: invalid workflow ({type(error).__name__}).") from None
        print(f"{name}: workflow export validated")


if __name__ == "__main__":
    main()
