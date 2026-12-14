"""A local stand-in for the Stripe API, so the tests run offline."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OBJECTS = {
    "/v1/customers/cus_ada": {
        "id": "cus_ada", "object": "customer",
        "metadata": {"tier": "enterprise", "_sync": "2026-11-30"},
        "subscriptions": {"object": "list", "url": "/v1/customers/cus_ada/subscriptions", "has_more": False, "data": [{
            "id": "sub_1", "object": "subscription", "cancel_at_period_end": True,
            "items": {"object": "list", "url": "/v1/subscription_items", "has_more": False, "data": [{
                "id": "si_1", "object": "subscription_item", "quantity": 3,
                "price": {"id": "price_1", "object": "price", "unit_amount_decimal": "4999.5"}}]}}]},
    },
    "/v1/invoices/in_1": {"id": "in_1", "object": "invoice", "amount_due": 1250},
}


class FakeStripe(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        found = OBJECTS.get(self.path.split("?")[0])
        body = json.dumps(found or {"error": {"type": "invalid_request_error", "message": "missing"}}).encode()
        self.send_response(200 if found else 404)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), FakeStripe)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
os.environ.update(STRIPE_API_KEY="sk_test_fake", STRIPE_API_BASE=f"http://127.0.0.1:{SERVER.server_port}")
