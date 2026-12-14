import pytest
from pydantic import ValidationError

from app.models import Repository


def test_a_valid_repository():
    assert Repository(owner="octo-org", name="hello.world").full_name() == "octo-org/hello.world"


def test_an_invalid_owner_is_rejected():
    with pytest.raises(ValidationError):
        Repository(owner="bad owner", name="x")
