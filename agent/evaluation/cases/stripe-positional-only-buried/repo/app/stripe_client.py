"""The one place that talks to Stripe."""

from stripe import StripeClient

from app.settings import STRIPE_API_BASE, STRIPE_API_KEY


def make_client():
    options = {"base_addresses": {"api": STRIPE_API_BASE}} if STRIPE_API_BASE else {}
    return StripeClient(STRIPE_API_KEY, **options)


def fetch_customer(customer_id, client=None):
    """The customer with their subscriptions expanded (one request)."""
    client = client or make_client()
    return client.v1.customers.retrieve(customer=customer_id, params={"expand": ["subscriptions"]})


def fetch_invoice(invoice_id, client=None):
    client = client or make_client()
    return client.v1.invoices.retrieve(invoice=invoice_id)
