from collections import defaultdict

import httpx

PAGE_SIZE = 100


def read_inbox(client: httpx.Client, mailpit_url: str) -> dict[str, list[dict]]:
    url = f"{mailpit_url.rstrip('/')}/api/v1/messages"
    by_id = {}
    start = 0
    while True:
        response = client.get(url, params={"start": start, "limit": PAGE_SIZE})
        response.raise_for_status()
        rows = response.json()["messages"] or []
        by_id.update((row["ID"], row) for row in rows)
        if len(rows) < PAGE_SIZE:
            break
        start += len(rows)
    messages = defaultdict(list)
    for row in by_id.values():
        identifier = row.get("MessageID", "").strip("<>")
        if identifier.startswith("invoice-notification-"):
            messages[identifier].append(row)
    return dict(messages)


def matches_message(message: dict, recipient: str, subject: str) -> bool:
    return message.get("Subject") == subject and [row.get("Address") for row in message.get("To", [])] == [recipient]
