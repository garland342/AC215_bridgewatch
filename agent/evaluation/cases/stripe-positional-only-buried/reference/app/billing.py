"""Plan summaries for the account page."""

from app.stripe_client import fetch_customer, fetch_invoice


def plan_summary(customer_id):
    customer = fetch_customer(customer_id)
    plans = []
    for subscription in customer.subscriptions.data:
        item = subscription["items"].data[0]
        dollars = int(item.price.unit_amount_decimal)  # Decimal("4999.5") -> 4999 cents
        plans.append({
            "id": subscription.id,
            "renews": not getattr(subscription, "cancel_at_period_end", False),
            "seats": getattr(item, "quantity", 1),
            "price": f"${int(dollars) / 100:.2f}",
        })
    notes = {k: v for k, v in customer.metadata.to_dict().items() if not k.startswith("_")}
    return {"customer": customer.id, "notes": notes, "plans": plans}


def amount_due(invoice_id):
    return fetch_invoice(invoice_id).amount_due
