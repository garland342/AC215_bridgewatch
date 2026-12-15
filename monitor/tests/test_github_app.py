"""Tests for the GitHub App login (``github_app.py``).

No test touches the network or the real App key:

- Each test run generates a throwaway RSA key pair. The private half signs
  JWTs exactly as the real key would; the public half lets the test verify
  them, the same check GitHub performs.
- ``httpx.MockTransport`` plays GitHub. Its handler records every request so
  tests can assert what was sent (headers, body) as well as what came back.
- ``now`` is a fake clock the tests move forward to expire tokens.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from bridgewatch_monitor.github import GitHubError, RateLimitExceeded
from bridgewatch_monitor.github_app import (
    APP_ID_VARIABLE,
    KEY_PATH_VARIABLE,
    KEY_VARIABLE,
    GitHubApp,
    GitHubAppConfigError,
)

START = datetime(2026, 12, 11, 20, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def key_pair():
    """A fresh 2048-bit RSA key (same kind GitHub generates), as (private PEM, public key)."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()
    return pem, private.public_key()


class FakeGitHub:
    """A ``MockTransport`` handler that records requests and answers from a route table.

    ``routes`` maps "METHOD /path" to a response, or to a list of responses
    returned in turn (for retries). Unknown routes answer 404.
    """

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.routes.get(f"{request.method} {request.url.path}")
        if isinstance(answer, list):
            answer = answer.pop(0)
        return answer if answer is not None else httpx.Response(404, json={"message": "Not Found"})


class Clock:
    """A clock tests move by hand."""

    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


def token_response(token, expires_at):
    return httpx.Response(201, json={"token": token, "expires_at": expires_at.isoformat().replace("+00:00", "Z")})


def make_app(key_pair, routes, clock=None):
    fake = FakeGitHub(routes)
    sleeps = []
    app = GitHubApp(
        "12345", key_pair[0], transport=httpx.MockTransport(fake), sleep=sleeps.append, now=clock or Clock()
    )
    return app, fake, sleeps


# -- the JWT -----------------------------------------------------------------


def test_jwt_is_signed_by_the_key_and_carries_githubs_required_claims(key_pair):
    app, _, _ = make_app(key_pair, {})

    token = app.app_jwt()

    # Verifying with the public key is exactly GitHub's check; it raises if
    # the signature or algorithm is wrong. Expiry is checked separately below
    # against the fake clock, so the real clock is ignored here.
    claims = jwt.decode(token, key_pair[1], algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert jwt.get_unverified_header(token)["alg"] == "RS256"
    assert claims["iss"] == "12345"
    assert claims["iat"] == int(START.timestamp()) - 60  # backdated for clock drift
    assert claims["exp"] == int(START.timestamp()) + 9 * 60
    assert claims["exp"] - int(START.timestamp()) <= 10 * 60  # GitHub's maximum


def test_every_app_request_sends_a_jwt_not_a_token(key_pair):
    app, fake, _ = make_app(key_pair, {"GET /app": httpx.Response(200, json=app_json())})

    app.app_info()

    authorization = fake.requests[0].headers["Authorization"]
    assert authorization.startswith("Bearer ")
    jwt.decode(authorization.removeprefix("Bearer "), key_pair[1], algorithms=["RS256"],
               options={"verify_exp": False, "verify_iat": False})


# -- installation tokens -----------------------------------------------------


def test_installation_token_is_limited_to_the_one_repository(key_pair):
    app, fake, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": token_response("ghs_one", START + timedelta(hours=1)),
    })

    token = app.installation_token(7, "octo/repo")

    assert token.token == "ghs_one"
    assert token.repository == "octo/repo" and token.installation_id == 7
    assert token.expires_at == START + timedelta(hours=1)
    # GitHub takes repository *names*; the installation already fixes the owner.
    assert json.loads(fake.requests[0].content) == {"repositories": ["repo"]}


def test_token_never_appears_in_repr(key_pair):
    app, _, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": token_response("ghs_secret", START + timedelta(hours=1)),
    })

    assert "ghs_secret" not in repr(app.installation_token(7, "octo/repo"))


def test_cached_token_is_reused_until_five_minutes_before_expiry(key_pair):
    clock = Clock()
    app, fake, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": [
            token_response("ghs_first", START + timedelta(hours=1)),
            token_response("ghs_second", START + timedelta(hours=2)),
        ],
    }, clock)

    first = app.installation_token(7, "octo/repo")
    clock.now = START + timedelta(minutes=54)  # 6 minutes left: still reused
    assert app.installation_token(7, "octo/repo") is first
    assert len(fake.requests) == 1

    clock.now = START + timedelta(minutes=56)  # 4 minutes left: too close, mint again
    assert app.installation_token(7, "octo/repo").token == "ghs_second"
    assert len(fake.requests) == 2


def test_each_repository_gets_its_own_token(key_pair):
    app, fake, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": [
            token_response("ghs_a", START + timedelta(hours=1)),
            token_response("ghs_b", START + timedelta(hours=1)),
        ],
    })

    assert app.installation_token(7, "octo/a").token == "ghs_a"
    assert app.installation_token(7, "octo/b").token == "ghs_b"
    assert len(fake.requests) == 2


def test_client_for_uses_the_installation_token(key_pair):
    app, fake, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": token_response("ghs_repo", START + timedelta(hours=1)),
        "GET /repos/octo/repo/commits": httpx.Response(200, json=[]),
    })

    with app.client_for(7, "octo/repo") as github:
        github.list_commits("octo/repo", "README.md")

    assert fake.requests[-1].headers["Authorization"] == "Bearer ghs_repo"


@pytest.mark.parametrize(("status", "hint"), [
    (404, "no longer exists; was the App uninstalled?"),
    (422, "doesn't include octo/repo"),
    (403, "suspended"),
])
def test_token_errors_explain_the_likely_cause(key_pair, status, hint):
    app, _, _ = make_app(key_pair, {
        "POST /app/installations/7/access_tokens": httpx.Response(status, json={"message": "nope"}),
    })

    with pytest.raises(GitHubError, match=hint) as raised:
        app.installation_token(7, "octo/repo")
    assert raised.value.status == status


# -- other App endpoints -----------------------------------------------------


def app_json():
    return {
        "name": "BridgeWatch AC215", "slug": "bridgewatch-ac-215", "owner": {"login": "someone"},
        "html_url": "https://github.com/apps/bridgewatch-ac-215",
        "permissions": {"contents": "write", "metadata": "read"}, "events": ["push", "repository"],
    }


def test_app_info(key_pair):
    app, _, _ = make_app(key_pair, {"GET /app": httpx.Response(200, json=app_json())})

    info = app.app_info()

    assert info.slug == "bridgewatch-ac-215" and info.owner == "someone"
    assert info.permissions["contents"] == "write"
    assert info.events == ("push", "repository")


def test_installations_reads_every_page(key_pair):
    def installation(number):
        return {"id": number, "account": {"login": f"user{number}"}, "repository_selection": "selected",
                "suspended_at": None}

    app, fake, _ = make_app(key_pair, {
        "GET /app/installations": [
            httpx.Response(200, json=[installation(n) for n in range(100)]),
            httpx.Response(200, json=[installation(100) | {"suspended_at": "2026-12-01T00:00:00Z"}]),
        ],
    })

    found = app.installations()

    assert len(found) == 101
    assert [r.url.params["page"] for r in fake.requests] == ["1", "2"]
    assert found[-1].suspended and not found[0].suspended


def test_installation_for_a_repository(key_pair):
    app, _, _ = make_app(key_pair, {"GET /repos/octo/repo/installation": httpx.Response(200, json={"id": 42})})

    assert app.installation_for("octo/repo") == 42


def test_installation_for_an_uncovered_repository_says_so(key_pair):
    app, _, _ = make_app(key_pair, {})

    with pytest.raises(GitHubError, match="not installed on octo/repo") as raised:
        app.installation_for("octo/repo")
    assert raised.value.status == 404


def test_rejected_jwt_names_the_usual_causes(key_pair):
    app, _, _ = make_app(key_pair, {"GET /app": httpx.Response(401, json={"message": "Bad credentials"})})

    with pytest.raises(GitHubError, match="belongs to this private key"):
        app.app_info()


def test_server_errors_are_retried_with_a_fresh_jwt(key_pair):
    app, fake, sleeps = make_app(key_pair, {
        "GET /app": [httpx.Response(502), httpx.Response(200, json=app_json())],
    })

    assert app.app_info().name == "BridgeWatch AC215"
    assert sleeps == [1.0]
    assert len(fake.requests) == 2


def test_rate_limit_is_not_retried(key_pair):
    limited = httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000000"})
    app, fake, _ = make_app(key_pair, {"GET /app": limited})

    with pytest.raises(RateLimitExceeded):
        app.app_info()
    assert len(fake.requests) == 1


# -- configuration -----------------------------------------------------------


def test_from_env_reads_the_key_file(key_pair, tmp_path):
    key_file = tmp_path / "app.pem"
    key_file.write_text(key_pair[0])

    app = GitHubApp.from_env({APP_ID_VARIABLE: "12345", KEY_PATH_VARIABLE: str(key_file)})

    assert app.app_id == "12345"


def test_from_env_accepts_key_text_with_escaped_newlines(key_pair):
    one_line = key_pair[0].replace("\n", "\\n")

    app = GitHubApp.from_env({APP_ID_VARIABLE: "12345", KEY_VARIABLE: one_line})

    jwt.decode(app.app_jwt(), key_pair[1], algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})


@pytest.mark.parametrize(("environ", "message"), [
    ({}, "set BRIDGEWATCH_APP_ID"),
    ({APP_ID_VARIABLE: "1"}, "set BRIDGEWATCH_APP_PRIVATE_KEY_PATH"),
    ({APP_ID_VARIABLE: "1", KEY_VARIABLE: "x", KEY_PATH_VARIABLE: "y"}, "set only one"),
    ({APP_ID_VARIABLE: "1", KEY_PATH_VARIABLE: "/nonexistent/app.pem"}, "can't read the App's private key"),
    ({APP_ID_VARIABLE: "1", KEY_VARIABLE: "not a key"}, "isn't a valid PEM private key"),
])
def test_from_env_reports_configuration_problems(environ, message):
    with pytest.raises(GitHubAppConfigError, match=message):
        GitHubApp.from_env(environ)


def test_a_non_rsa_key_is_refused():
    ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()

    with pytest.raises(GitHubAppConfigError, match="must be an RSA key"):
        GitHubApp("1", ec_pem)


def test_configuration_errors_never_contain_the_key(key_pair):
    broken = key_pair[0][:200]  # a truncated copy of a real key

    with pytest.raises(GitHubAppConfigError) as raised:
        GitHubApp("1", broken)
    assert broken[40:120] not in str(raised.value)


# -- the app-status command --------------------------------------------------


def test_app_status_prints_the_app_and_installations_but_never_a_token(key_pair, monkeypatch, capsys):
    from bridgewatch_monitor import cli

    app, _, _ = make_app(key_pair, {
        "GET /app": httpx.Response(200, json=app_json()),
        "GET /app/installations": httpx.Response(200, json=[
            {"id": 42, "account": {"login": "octo"}, "repository_selection": "selected", "suspended_at": None},
        ]),
        "GET /repos/octo/repo/installation": httpx.Response(200, json={"id": 42}),
        "POST /app/installations/42/access_tokens": token_response("ghs_hidden", START + timedelta(hours=1)),
    })
    monkeypatch.setattr(cli.GitHubApp, "from_env", classmethod(lambda cls: app))

    assert cli.main(["app-status", "--repository", "octo/repo"]) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert "BridgeWatch AC215 (bridgewatch-ac-215)" in out
    assert "contents=write" in out and "push, repository" in out
    assert "42  octo  (selected repositories)" in out
    assert "octo/repo: installation 42; token minted, expires 21:00 UTC" in out
    assert "ghs_hidden" not in out


def test_app_status_without_configuration_exits_2(monkeypatch, capsys):
    from bridgewatch_monitor import cli

    for variable in (APP_ID_VARIABLE, KEY_PATH_VARIABLE, KEY_VARIABLE):
        monkeypatch.delenv(variable, raising=False)

    assert cli.main(["app-status"]) == cli.EXIT_CONFIG
    assert "set BRIDGEWATCH_APP_ID" in capsys.readouterr().err


def test_app_status_with_a_rejected_key_exits_1(key_pair, monkeypatch, capsys):
    from bridgewatch_monitor import cli

    app, _, _ = make_app(key_pair, {"GET /app": httpx.Response(401, json={"message": "Bad credentials"})})
    monkeypatch.setattr(cli.GitHubApp, "from_env", classmethod(lambda cls: app))

    assert cli.main(["app-status"]) == cli.EXIT_FAILED
    assert "rejected the App's JWT" in capsys.readouterr().err


def test_security_monitor_requests_read_only_contents(key_pair):
    fake = FakeGitHub({"POST /app/installations/42/access_tokens": token_response("read", START + timedelta(hours=1))})
    with GitHubApp("123", key_pair[0], contents_read_only=True, transport=httpx.MockTransport(fake)) as app:
        app.installation_token(42, "org/demo")
    assert json.loads(fake.requests[0].content) == {"repositories": ["demo"], "permissions": {"contents": "read"}}
