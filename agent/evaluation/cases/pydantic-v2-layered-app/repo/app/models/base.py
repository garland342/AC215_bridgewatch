from pydantic import BaseModel


class Base(BaseModel):
    """Shared settings for every model."""

    class Config:
        orm_mode = True
        anystr_strip_whitespace = True
        allow_population_by_field_name = True
