"""Rubric rows and CSV export for string and structured question instructions.

From openai 3.37.0, a Live decision question's ``instructions`` can be a
string or a list of structured parts (text, image, JSON). The objects below
have the shape the SDK returns.
"""

from types import SimpleNamespace as NS

from qa_monitor.export import questions_csv
from qa_monitor.prompts import reviewer_prompt
from qa_monitor.rubric import rubric_rows


def session(instructions, name=None):
    question = NS(name=name, type="boolean", instructions=instructions)
    return NS(triggers=[NS(event_type="call.ended", decisions=NS(questions=[question]))])


STRUCTURED = [
    NS(type="text", text="Did the agent confirm the caller's identity?\nCheck the first minute."),
    NS(type="image", image_url="https://example.com/flow.png"),
]


def test_string_instructions_still_work():
    (row,) = rubric_rows(session("Was the issue resolved?\nLook at the end of the call."))
    assert row.label == "Was the issue resolved?" and len(row.key) == 12
    assert "Was the issue resolved? Look at the end of the call." in questions_csv(
        session("Was the issue resolved?\nLook at the end of the call."))


def test_structured_instructions_use_their_text_parts():
    (row,) = rubric_rows(session(STRUCTURED))
    assert row.label == "Did the agent confirm the caller's identity?"
    assert len(row.key) == 12
    assert "Did the agent confirm the caller's identity?" in questions_csv(session(STRUCTURED))


def test_named_questions_keep_their_name_as_key():
    (row,) = rubric_rows(session(STRUCTURED, name="identity_check"))
    assert row.key == "identity_check"


def test_reviewer_prompt_is_unchanged():
    assert reviewer_prompt("Ada").startswith("Listen to the call and score each rubric row. (agent: Ada)")
