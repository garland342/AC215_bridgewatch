import httpx

from app.config import TIMEOUT


def make_client(transport=None):
    return httpx.Client(timeout=TIMEOUT, follow_redirects=True, transport=transport)


def fetch_json(url, transport=None):
    with make_client(transport) as client:
        return client.get(url).json()
