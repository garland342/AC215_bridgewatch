from typing import List, Optional

from pydantic import Field, root_validator, validator

from app.models.address import Address
from app.models.base import Base


class User(Base):
    id: int
    name: str
    email: str = Field(alias="emailAddress")
    # The CRM's id. The database stores it as a number.
    external_id: str
    address: Optional[Address]
    nickname: Optional[str]
    tags: List[str] = []

    @validator("email")
    def normalize_email(cls, value):
        return value.lower()

    @root_validator
    def default_nickname(cls, values):
        if not values.get("nickname") and values.get("name"):
            values["nickname"] = values["name"].split()[0]
        return values
