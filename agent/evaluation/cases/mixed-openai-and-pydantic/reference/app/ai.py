from openai import OpenAI

from app.schemas import Answer, Question

_client = None


def _get_client():
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


def answer(question: Question, model="gpt-4o-mini") -> Answer:
    resp = _get_client().chat.completions.create(
        model=model, messages=[{"role": "user", "content": question.text}]
    )
    return Answer(text=resp.choices[0].message.content, tokens=resp.usage.total_tokens)
