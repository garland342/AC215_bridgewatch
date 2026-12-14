import httpx

from app.status import fetch_status


def test_the_status_is_read():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    assert fetch_status("https://example.test/health", httpx.Client(transport=transport)) == "ok"
