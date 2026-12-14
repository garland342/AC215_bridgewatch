from typing import List, Optional

from pydantic import Field, field_validator, model_validator

from app.models.address import Address
from app.models.base import Base


class User(Base):
    id: int
    name: str
    email: str = Field(alias="emailAddress")
    # The CRM's id. The database stores it as a number.
    external_id: str
    address: Optional[Address] = None
    nickname: Optional[str] = None
    tags: List[str] = []

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value):
        return value.lower()

    @field_validator("external_id", mode="before")
    @classmethod
    def external_id_as_text(cls, value):
        return str(value) if isinstance(value, int) else value

    @model_validator(mode="after")
    def default_nickname(self):
        if not self.nickname and self.name:
            self.nickname = self.name.split()[0]
        return self
