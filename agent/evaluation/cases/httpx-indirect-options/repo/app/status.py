from app.http import make_client


def service_status(url, **client_options):
    with make_client(**client_options) as client:
        response = client.get(url)
    return {"url": url, "ok": response.status_code == 200, "status": response.status_code}
