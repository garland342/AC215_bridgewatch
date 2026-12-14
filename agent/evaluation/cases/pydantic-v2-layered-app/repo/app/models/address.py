from typing import Optional

from pydantic import Field

from app.models.base import Base


class Address(Base):
    street: str
    city: str
    zip_code: str = Field(regex=r"^\d{5}$")
    unit: Optional[str]
