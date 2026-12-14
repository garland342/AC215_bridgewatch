import httpx

from app.admin import admin_app
from app.status import service_status
from app.testing import client_for


def test_status_uses_the_configured_client():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    assert service_status("https://example.test/health", transport=transport)["ok"] is True


def test_the_admin_app_can_be_called_in_process():
    with client_for(admin_app) as client:
        assert client.get("/").text == "admin ok"
