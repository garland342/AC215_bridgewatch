"""Shared test setup: no test may reach a real package registry."""

import pytest


@pytest.fixture(autouse=True)
def no_registry_lookups(monkeypatch):
    """Discovery asks PyPI/npm for latest versions; by default tests know none.

    A test that needs versions patches ``bridgewatch_monitor.installations.latest_version``
    (or passes ``latest=``) itself.
    """
    monkeypatch.setattr("bridgewatch_monitor.installations.latest_version", lambda ecosystem, name: None)
