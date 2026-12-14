"""Helpers for exercising the WSGI admin app in tests."""

import httpx


def client_for(wsgi_app):
    return httpx.Client(transport=httpx.WSGITransport(app=wsgi_app), base_url="http://admin.test")
