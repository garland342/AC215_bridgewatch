"""Tests for the search_documentation tool.

httpx.MockTransport stands in for the network: each test supplies a function
that receives the tool's HTTP request and returns a canned response, so no
RAG service is needed and failures can be simulated exactly.
"""

import json

import httpx

from bridgewatch_agent.tools.retrieval import MAX_CONTENT_CHARS, MAX_RESULTS, create_retrieval_tools

RAG_URL = "http://rag.test:8000/"

API_RESULT = {
    "rank": 1, "score": 0.0328, "vector_rank": 1, "keyword_rank": 1, "distance": 0.2,
    "content": "Section: Changelog > [3.34.0](...) (2026-10-17) > Features\n\n* add things",
    "title": "openai/openai-python: CHANGELOG.md (v3.34.0, 2026-10-17)", "provider": "openai",
    "source_type": "external", "collection": "upstream-monitor",
    "source_uri": "https://raw.githubusercontent.com/openai/openai-python/3eb0837/CHANGELOG.md",
    "document_key": "openai/openai-python:CHANGELOG.md", "commit_sha": "3eb0837",
    "committed_at": "2026-10-17T20:30:00Z", "sdk_version": "3.34.0", "api_version": None,
}


def make_tool(handler):
    """Build the tool with a fake network; return it and the requests it sent."""
    sent = []

    def record(request):
        sent.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(record))
    (search_documentation,) = create_retrieval_tools(RAG_URL, client=client)
    return search_documentation, sent


def respond(status=200, body=None):
    return lambda request: httpx.Response(status, json=body if body is not None else {"query": "q", "results": [API_RESULT]})


def test_sends_external_search_and_returns_trimmed_results_with_citations():
    search, sent = make_tool(respond())

    result = search("  openai 3.34.0 features ", provider=" openai ", max_results=3)

    (request,) = sent
    assert request.method == "POST" and str(request.url) == "http://rag.test:8000/search"
    assert json.loads(request.content) == {
        "query": "openai 3.34.0 features", "limit": 3, "source_type": "external", "provider": "openai",
    }
    assert result["query"] == "openai 3.34.0 features" and result["count"] == 1
    (passage,) = result["results"]
    assert passage["content"].startswith("Section: Changelog > [3.34.0]")
    assert passage["source_uri"].endswith("/3eb0837/CHANGELOG.md") and passage["commit_sha"] == "3eb0837"
    assert passage["sdk_version"] == "3.34.0" and passage["content_truncated"] is False
    # Ranking diagnostics and the collection are for humans, not the model.
    for dropped in ("score", "vector_rank", "keyword_rank", "distance", "collection", "source_type"):
        assert dropped not in passage


def test_empty_provider_searches_all_providers():
    search, sent = make_tool(respond())
    search("stripe customers")
    assert "provider" not in json.loads(sent[0].content)


def test_long_passages_are_capped():
    long_result = {**API_RESULT, "content": "x" * (MAX_CONTENT_CHARS + 10)}
    search, _ = make_tool(respond(body={"query": "q", "results": [long_result]}))
    (passage,) = search("anything")["results"]
    assert len(passage["content"]) == MAX_CONTENT_CHARS and passage["content_truncated"] is True


def test_invalid_input_sends_no_request():
    search, sent = make_tool(respond())
    assert search("   ") == {"error": "query must not be empty"}
    assert "between 1 and" in search("q", max_results=0)["error"]
    assert "between 1 and" in search("q", max_results=MAX_RESULTS + 1)["error"]
    assert sent == []


def test_unreachable_service_is_reported_without_details():
    def refuse(request):
        raise httpx.ConnectError("connection refused to 10.0.0.5", request=request)

    search, _ = make_tool(refuse)
    assert search("q") == {"error": "documentation search unavailable: could not reach the RAG service"}


def test_service_errors_pass_on_the_apis_safe_message():
    search, _ = make_tool(respond(503, {"detail": "documentation database unavailable"}))
    assert search("q") == {"error": "documentation search unavailable: documentation database unavailable"}

    search, _ = make_tool(respond(422, {"detail": [{"msg": "String should have at most 2000 characters"}]}))
    assert search("q") == {"error": "invalid documentation search: String should have at most 2000 characters"}

    search, _ = make_tool(lambda request: httpx.Response(500, text="Internal Server Error"))
    assert search("q") == {"error": "documentation search failed with HTTP 500"}


def test_unexpected_response_shape_is_an_error_not_a_crash():
    search, _ = make_tool(respond(body={"unexpected": True}))
    assert search("q") == {"error": "documentation search returned an unexpected response"}
