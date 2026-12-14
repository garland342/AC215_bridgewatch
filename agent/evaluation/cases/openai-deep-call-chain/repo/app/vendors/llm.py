"""Thin wrapper over the model provider."""

import os

import openai as llm

llm.api_key = os.getenv("OPENAI_API_KEY")


def one_word(prompt, model="gpt-3.5-turbo-instruct"):
    result = llm.Completion.create(model=model, prompt=prompt, max_tokens=3, temperature=0)
    return result.choices[0].text.strip().lower()
