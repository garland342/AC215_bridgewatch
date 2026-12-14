import httpx


def fetch_status(url: str, client: httpx.Client | None = None) -> str:
    """The "status" field of a JSON health endpoint."""
    client = client or httpx.Client(timeout=10.0)
    response = client.get(url)
    response.raise_for_status()
    return response.json()["status"]
