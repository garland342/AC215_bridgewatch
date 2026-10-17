"""Tests for the helpers in models.py."""

import re

import pytest

from bridgewatch_monitor.models import ChangeEvent, make_event_id, utc_now


def test_utc_now_format():
    """Same shape as GitHub's timestamps: whole seconds, UTC, trailing Z."""
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", utc_now())


def test_event_id_is_deterministic():
    """The same change must always get the same id, so repeats are detectable."""
    assert make_event_id("openai-python:releases", "v3.33.0") == make_event_id(
        "openai-python:releases", "v3.33.0"
    )


def test_event_id_differs_by_stream_and_ref():
    base = make_event_id("openai-python:releases", "v3.33.0")
    assert make_event_id("openai-python:releases", "v3.32.0") != base
    assert make_event_id("twilio-oai:releases", "v3.33.0") != base


def test_dataclass_rejects_misspelled_field():
    """The reason records are dataclasses: a typo fails immediately."""
    with pytest.raises(TypeError, match="ocurred_at"):
        ChangeEvent(event_id="x", ocurred_at="2026-09-30T00:25:06Z")  # type: ignore[call-arg]
