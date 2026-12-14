from pydantic import BaseModel, ConfigDict, field_validator


# We dropped orm_mode when moving to pydantic 2; from_attributes replaces it.
class Customer(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str

    @field_validator("email")
    @classmethod
    def lower(cls, value):
        return value.lower()
