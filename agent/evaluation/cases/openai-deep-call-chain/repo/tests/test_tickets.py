from app.routes.tickets import create_ticket


def test_billing_tickets_go_to_finance():
    assert create_ticket({"subject": "Double charge on my invoice"}) == {"status": 201, "queue": "finance"}


def test_other_tickets_go_to_support():
    assert create_ticket({"subject": "How do I export data?"})["queue"] == "support"
