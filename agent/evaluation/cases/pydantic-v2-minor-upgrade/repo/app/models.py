from pydantic import BaseModel, Field


class Package(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9-]+$")
    version: str


def as_record(package: Package) -> dict:
    return package.model_dump()
