from pydantic import BaseModel, ConfigDict, field_validator


class Question(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    text: str

    @field_validator("text")
    @classmethod
    def not_blank(cls, value):
        if not value:
            raise ValueError("empty question")
        return value


class Answer(BaseModel):
    text: str
    tokens: int
