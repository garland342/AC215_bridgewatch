from app.api.serialize import public
from app.services.users import load_user, load_user_record, rename


def test_a_user_loads_from_a_database_row():
    user = load_user(1)
    assert user.email == "ada@example.com" and user.external_id == "4421"
    assert user.nickname == "Ada" and user.address.unit is None


def test_a_user_without_an_address_loads_too():
    user = load_user(2)
    assert user.address is None and user.nickname == "Al" and user.tags == ["admin"]


def test_a_user_loads_from_an_orm_record():
    assert load_user_record(1).external_id == "4421"


def test_the_api_uses_the_aliases_and_drops_empty_fields():
    data = public(rename(load_user(2), "Alan M. Turing"))
    assert data["emailAddress"] == "alan@example.com" and data["name"] == "Alan M. Turing"
    assert "address" not in data
