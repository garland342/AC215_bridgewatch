import requests

from app.config import PROXIES, TIMEOUT


def build_export_request(url, payload):
    """Prepared but not sent here; the exporter sends it with the proxies."""
    return requests.Request("POST", url, json=payload).prepare()


def send_export(url, payload):
    return requests.post(url, json=payload, proxies=PROXIES, timeout=TIMEOUT)
