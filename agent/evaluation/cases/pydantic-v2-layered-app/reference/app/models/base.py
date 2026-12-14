from pydantic import BaseModel, ConfigDict


class Base(BaseModel):
    """Shared settings for every model."""

    model_config = ConfigDict(from_attributes=True, str_strip_whitespace=True, populate_by_name=True)
