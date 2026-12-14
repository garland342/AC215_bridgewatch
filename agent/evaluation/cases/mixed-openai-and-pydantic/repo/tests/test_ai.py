import pytest
from pydantic import ValidationError

from app.ai import answer
from app.schemas import Question


def test_answer():
    result = answer(Question(text="  What is a webhook?  "))
    assert result.text.startswith("summary of: What is a webhook") and result.tokens == 12


def test_blank_questions_are_refused():
    with pytest.raises(ValidationError):
        Question(text="   ")
