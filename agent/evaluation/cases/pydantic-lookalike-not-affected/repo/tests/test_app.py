from types import SimpleNamespace

from app.invoice import Invoice
from app.models import Customer
from app.rules import RULES, Config


def test_models_and_lookalikes_work():
    assert Customer.model_validate(SimpleNamespace(id=1, email="A@B.C")).email == "a@b.c"
    assert Invoice("7", 9.5).dict() == {"number": "7", "total": 9.5}
    assert RULES and Config.retries == 3
