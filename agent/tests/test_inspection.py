import pytest

from bridgewatch_agent.inspection_smoke_test import validate_inspection_result


def test_inspection_requires_completed_calls_and_evidence():
    tools = {"read_file"}
    answer = "src/client.py calls Customer.create"
    validate_inspection_result(tools, tools, answer)
    for called, completed, text in [
        (set(), set(), answer),
        ({"other"}, {"other"}, answer),
        (tools, set(), answer),
        (tools, tools, "nothing"),
    ]:
        with pytest.raises(RuntimeError):
            validate_inspection_result(called, completed, text)
