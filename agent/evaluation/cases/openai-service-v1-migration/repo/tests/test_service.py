from app.llm.stream import stream_reply
from app.services.search import rank
from app.services.summarize import summarize_ticket


def test_summarize_returns_the_text_and_token_count():
    summary, tokens = summarize_ticket("My invoice was charged twice this month")
    assert summary.startswith("summary of:") and tokens == 12


def test_a_busy_model_gives_the_fallback():
    assert summarize_ticket("anything", model="limited") == ("The assistant is busy; try again shortly.", 0)


def test_streaming_yields_the_reply_text():
    assert "".join(stream_reply([{"role": "user", "content": "hi"}])) == "Hello world"


def test_search_ranks_every_article():
    articles = ["Reset your password", "Update billing details", "Close an account"]
    assert sorted(rank("billing", articles)) == sorted(articles)
