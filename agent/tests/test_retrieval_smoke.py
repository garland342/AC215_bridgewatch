"""Tests for the retrieval smoke test's pass/fail rules (no Gemini call)."""

import pytest

from bridgewatch_agent.retrieval_smoke_test import validate_retrieval_result

PINNED = "https://raw.githubusercontent.com/openai/openai-python/3eb0837/CHANGELOG.md"
SEARCH = {"results": [{"source_uri": PINNED, "commit_sha": "3eb0837"},
                      {"source_uri": "https://docs.stripe.com/api.md", "commit_sha": None}]}


def test_passes_when_answer_cites_a_pinned_source():
    answer = f"3.34.0 added things. Source: [CHANGELOG]({PINNED})"
    assert validate_retrieval_result({"search_documentation"}, [SEARCH], answer) == PINNED


@pytest.mark.parametrize("tool_calls, responses, answer, message", [
    ({"search_code"}, [SEARCH], PINNED, "did not invoke"),
    ({"search_documentation"}, [{"error": "documentation search unavailable"}], PINNED, "tool errors"),
    ({"search_documentation"}, [{"results": []}], PINNED, "no commit-pinned"),
    ({"search_documentation"}, [SEARCH], "Source: https://docs.stripe.com/api.md", "does not cite"),
])
def test_fails_without_retrieval_or_citation(tool_calls, responses, answer, message):
    with pytest.raises(RuntimeError, match=message):
        validate_retrieval_result(tool_calls, responses, answer)
