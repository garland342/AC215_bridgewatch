"""Degrade gracefully when the model is busy."""

import functools

import openai


def with_fallback(fallback):
    def decorate(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (openai.error.RateLimitError, openai.error.APIConnectionError):
                return fallback
        return wrapper
    return decorate
