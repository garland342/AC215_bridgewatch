"""Answer support questions with OpenAI."""

import os

import openai

openai.api_key = os.environ.get("OPENAI_API_KEY")


def answer(question: str) -> str:
    response = openai.ChatCompletion.create(
        model="gpt-3.5-turbo",
        messages=[{"role": "user", "content": question}],
    )
    return response["choices"][0]["message"]["content"]
