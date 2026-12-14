import httpx

from app.client import fetch_json
from app.legacy import build_export_request


def test_httpx_fetch():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    assert fetch_json("https://example.test/x", transport=transport) == {"ok": True}


def test_requests_export_is_built():
    assert build_export_request("https://example.test/e", {"a": 1}).method == "POST"
