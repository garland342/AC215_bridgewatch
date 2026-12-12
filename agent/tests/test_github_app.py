"""Tests for the worker's GitHub App token source (``github_app.py``).

A throwaway RSA key signs the JWTs; its public half verifies them the way
GitHub does. ``httpx.MockTransport`` plays GitHub. Nothing touches the
network or the real App key.
"""

import json
from datetime import UTC, datetime

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from bridgewatch_agent.github_app import (
    APP_ID_VARIABLE,
    KEY_PATH_VARIABLE,
    KEY_VARIABLE,
    AppConfigError,
    AppNotInstalled,
    AppTokenError,
    GitHubAppTokens,
)

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def key_pair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()
    return pem, private.public_key()


def make_tokens(key_pair, routes):
    """A token source whose GitHub answers from ``routes`` ("METHOD /path" -> response) and records requests."""
    requests = []

    def handler(request):
        requests.append(request)
        answer = routes.get(f"{request.method} {request.url.path}")
        return answer if answer is not None else httpx.Response(404, json={"message": "Not Found"})

    tokens = GitHubAppTokens("12345", key_pair[0], transport=httpx.MockTransport(handler), now=lambda: NOW)
    return tokens, requests


def verify(token, public_key):
    return jwt.decode(token, public_key, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})


def test_a_token_for_one_repository(key_pair):
    tokens, requests = make_tokens(key_pair, {
        "GET /repos/me/app/installation": httpx.Response(200, json={"id": 42}),
        "POST /app/installations/42/access_tokens": httpx.Response(
            201, json={"token": "ghs_app", "expires_at": "2026-12-11T21:00:00Z"}),
    })

    assert tokens("me/app") == "ghs_app"

    lookup, mint = requests
    assert json.loads(mint.content) == {"repositories": ["app"]}  # only this repository
    for request in (lookup, mint):  # both are signed by the App, with a valid JWT
        claims = verify(request.headers["Authorization"].removeprefix("Bearer "), key_pair[1])
        assert claims["iss"] == "12345"
        assert claims["iat"] == int(NOW.timestamp()) - 60 and claims["exp"] == int(NOW.timestamp()) + 540


def test_a_repository_without_the_app_is_reported_as_not_installed(key_pair):
    tokens, requests = make_tokens(key_pair, {})

    with pytest.raises(AppNotInstalled, match="not installed on garland/team-repo"):
        tokens("garland/team-repo")
    assert len(requests) == 1  # no attempt to mint


@pytest.mark.parametrize(("status", "hint"), [
    (401, "rejected the App's JWT"),
    (403, "suspended"),
    (422, "doesn't include me/app"),
    (502, "returned 502"),
])
def test_minting_failures_are_retryable_with_a_hint(key_pair, status, hint):
    tokens, _ = make_tokens(key_pair, {
        "GET /repos/me/app/installation": httpx.Response(200, json={"id": 42}),
        "POST /app/installations/42/access_tokens": httpx.Response(status, json={"message": "nope"}),
    })

    with pytest.raises(AppTokenError, match=hint):
        tokens("me/app")


def test_network_failure_is_retryable(key_pair):
    def handler(request):
        raise httpx.ConnectError("offline")

    tokens = GitHubAppTokens("12345", key_pair[0], transport=httpx.MockTransport(handler))
    with pytest.raises(AppTokenError, match="network error"):
        tokens("me/app")


def test_from_env_reads_the_key_file(key_pair, tmp_path):
    key_file = tmp_path / "app.pem"
    key_file.write_text(key_pair[0])

    tokens = GitHubAppTokens.from_env({APP_ID_VARIABLE: "12345", KEY_PATH_VARIABLE: str(key_file)})

    verify(tokens.app_jwt(), key_pair[1])


@pytest.mark.parametrize(("environ", "message"), [
    ({}, "set BRIDGEWATCH_APP_ID"),
    ({APP_ID_VARIABLE: "1"}, "set BRIDGEWATCH_APP_PRIVATE_KEY_PATH"),
    ({APP_ID_VARIABLE: "1", KEY_VARIABLE: "x", KEY_PATH_VARIABLE: "y"}, "set only one"),
    ({APP_ID_VARIABLE: "1", KEY_PATH_VARIABLE: "secrets/missing.pem"}, "use an absolute path"),
    ({APP_ID_VARIABLE: "1", KEY_VARIABLE: "not a key"}, "isn't a valid PEM private key"),
])
def test_configuration_problems_are_explained(environ, message):
    with pytest.raises(AppConfigError, match=message):
        GitHubAppTokens.from_env(environ)


def test_key_text_with_escaped_newlines(key_pair):
    tokens = GitHubAppTokens.from_env({APP_ID_VARIABLE: "1", KEY_VARIABLE: key_pair[0].replace("\n", "\\n")})

    verify(tokens.app_jwt(), key_pair[1])
