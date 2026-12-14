"""A stand-in for the database layer: rows as dicts, records as objects."""

from types import SimpleNamespace

ROWS = {
    1: {"id": 1, "name": "Ada Lovelace", "emailAddress": "ADA@EXAMPLE.COM", "external_id": 4421,
        "address": {"street": "1 Main St", "city": "Boston", "zip_code": "02139"}},
    2: {"id": 2, "name": "Alan Turing", "emailAddress": "alan@example.com", "external_id": 7,
        "nickname": "Al", "tags": ["admin"]},
}


def fetch_row(user_id):
    return dict(ROWS[user_id])


def fetch_record(user_id):
    row = fetch_row(user_id)
    row["email"] = row.pop("emailAddress")
    return SimpleNamespace(**{"address": None, "nickname": None, "tags": [], **row})
