import openai

from app.schemas import Answer, Question


def answer(question: Question, model="gpt-4o-mini") -> Answer:
    resp = openai.ChatCompletion.create(model=model, messages=[{"role": "user", "content": question.text}])
    return Answer(text=resp["choices"][0]["message"]["content"], tokens=resp["usage"]["total_tokens"])
