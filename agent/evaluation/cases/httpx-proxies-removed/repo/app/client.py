import httpx

PROXY_URL = "http://proxy.internal:3128"


def make_client() -> httpx.Client:
    """The client every outbound call uses: through the company proxy."""
    return httpx.Client(proxies=PROXY_URL, timeout=10.0)
