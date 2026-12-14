import httpx

from app.settings import HTTP_CLIENT_OPTIONS


def make_client(**overrides):
    """A configured client; tests pass transport=..."""
    options = {**HTTP_CLIENT_OPTIONS, **overrides}
    return httpx.Client(**options)
