from app.billing import amount_due, plan_summary


def test_plan_summary():
    assert plan_summary("cus_ada") == {
        "customer": "cus_ada", "notes": {"tier": "enterprise"},
        "plans": [{"id": "sub_1", "renews": False, "seats": 3, "price": "$49.99"}],
    }


def test_amount_due():
    assert amount_due("in_1") == 1250
