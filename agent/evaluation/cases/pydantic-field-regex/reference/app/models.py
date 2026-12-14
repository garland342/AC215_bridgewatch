from pydantic import BaseModel, Field


class Repository(BaseModel):
    owner: str = Field(pattern=r"^[A-Za-z0-9-]+$")
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    stars: int = 0

    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"
