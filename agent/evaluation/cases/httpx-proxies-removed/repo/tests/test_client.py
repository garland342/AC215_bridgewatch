import httpx

from app.client import make_client


def test_the_client_is_built():
    client = make_client()
    assert isinstance(client, httpx.Client)
    client.close()
