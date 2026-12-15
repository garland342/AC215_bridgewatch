"""Log in to GitHub as the BridgeWatch GitHub App.

Until now every GitHub call used one long-lived *personal* token. A GitHub App
logs in differently, in two stages:

1. **App JWT.** We sign a short JSON Web Token with the App's private key
   (RS256: an RSA signature over a SHA-256 hash). It says "I am App <id>" and
   is valid for at most 10 minutes. GitHub checks the signature with the
   public half of the key, which it kept when the key was generated, so the
   private key itself never leaves our machine. A JWT can only call the
   ``/app/...`` endpoints: describe the App, list its installations, and
   exchange itself for an installation token. It cannot read any repository.

2. **Installation token.** Each time an account installs the App it gets an
   *installation id*. ``POST /app/installations/{id}/access_tokens`` (sent
   with the JWT) returns a token (``ghs_...``) valid for one hour, limited to
   the repositories that installation granted and the permissions the App
   was registered with. We narrow it further to one repository per token, so
   a leaked token can touch only that repository, and only for an hour.

The only long-lived secret is therefore the private key. Tokens are minted
when needed, cached in memory until they are close to expiring, and never
printed, logged or written to disk.

``client_for`` hands the result to the rest of the monitor as an ordinary
``GitHubClient``, so code such as ``subscribe.discover`` works unchanged; only
where the token comes from is different.

Configuration (environment variables):

- ``BRIDGEWATCH_APP_ID``: the App ID shown on the App's settings page.
- ``BRIDGEWATCH_APP_PRIVATE_KEY_PATH``: path to the ``.pem`` file GitHub
  generated. Relative paths are relative to the current directory, so run
  commands from the repository root like the other ``.env``-based commands.
- ``BRIDGEWATCH_APP_PRIVATE_KEY``: alternatively, the PEM text itself. This
  is how a cloud secret store usually injects a secret. Set one of the two,
  never both, so it is always obvious which key is in use.
"""

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from bridgewatch_monitor.github import (
    API_URL,
    API_VERSION,
    RETRY_DELAYS,
    TIMEOUT,
    USER_AGENT,
    GitHubClient,
    GitHubError,
    _message,
    _raise_if_rate_limited,
)

logger = logging.getLogger(__name__)

APP_ID_VARIABLE = "BRIDGEWATCH_APP_ID"
KEY_PATH_VARIABLE = "BRIDGEWATCH_APP_PRIVATE_KEY_PATH"
KEY_VARIABLE = "BRIDGEWATCH_APP_PRIVATE_KEY"

# The JWT claims "issued 60 seconds ago" so a server clock slightly ahead of
# GitHub's doesn't produce a token from the future, which GitHub rejects.
JWT_BACKDATE = timedelta(seconds=60)
# GitHub refuses JWTs that expire more than 10 minutes in the future; 9 minutes
# leaves room for clock differences in the other direction.
JWT_LIFETIME = timedelta(minutes=9)

# Reuse a cached installation token only while it has more than this left.
# Long jobs (cloning, an agent run) start with at least this much time, so a
# token can't expire halfway through one.
REFRESH_MARGIN = timedelta(minutes=5)


class GitHubAppConfigError(ValueError):
    """The App isn't configured: a missing variable, or an unreadable key.

    A ``ValueError`` (not a ``GitHubError``) because nothing was sent to
    GitHub; the fix is in ``.env``, so the CLI exits 2 (configuration).
    """


@dataclass(frozen=True)
class InstallationToken:
    """A one-hour token for one repository of one installation.

    Attributes:
        token: The secret itself. ``repr=False`` keeps it out of ``print``,
            log lines and tracebacks that show the object.
        expires_at: When GitHub stops accepting it (UTC).
        installation_id: The installation it was minted for.
        repository: The single repository (``owner/name``) it can access,
            or ``None`` for a metadata-only token covering the whole
            installation (used only to list its repositories).
    """

    token: str = field(repr=False)
    expires_at: datetime
    installation_id: int
    repository: str | None


@dataclass(frozen=True)
class AppInfo:
    """What GitHub says about the App itself (``GET /app``).

    Attributes:
        name: Display name, e.g. ``BridgeWatch AC215``.
        slug: URL name; the bot account is ``<slug>[bot]``.
        owner: Account that registered the App.
        url: The App's public page on github.com.
        permissions: Registered permissions, e.g. ``{"contents": "write"}``.
        events: Webhook events the App subscribed to, e.g. ``("push",)``.
    """

    name: str
    slug: str
    owner: str
    url: str
    permissions: dict[str, str]
    events: tuple[str, ...]


@dataclass(frozen=True)
class Installation:
    """One installation of the App: one account that clicked Install.

    Attributes:
        id: The installation id that installation tokens are minted for.
        account: The user or organization it is installed on.
        repository_selection: ``"all"`` (every current and future repository
            of the account) or ``"selected"`` (a list the owner chose).
        suspended: ``True`` if the owner suspended the App; tokens can't be
            minted until they lift the suspension.
    """

    id: int
    account: str
    repository_selection: str
    suspended: bool


class GitHubApp:
    """Authenticate as the GitHub App and mint installation tokens.

    One instance is meant to live as long as its process (the webhook server
    keeps one for its whole life), so that cached tokens are reused. It is
    safe to share between threads.

    Use it as a context manager so the connection pool is closed::

        with GitHubApp.from_env() as app:
            installation_id = app.installation_for("owner/repo")
            with app.client_for(installation_id, "owner/repo") as github:
                discovery = discover("owner/repo", sources, github)
    """

    def __init__(
        self,
        app_id: str,
        private_key: str,
        *,
        contents_read_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Create the App client; the key is checked here, not at first use.

        Args:
            app_id: The App ID (or client ID; GitHub accepts either as the
                JWT issuer).
            private_key: PEM text of the App's private key.
            contents_read_only: Limit repository tokens to reading contents.
            transport: Replaces the real network, for tests
                (``httpx.MockTransport``). Also passed to ``client_for``'s
                clients, so tests can follow a token through.
            sleep: Called to wait between retries; tests record instead.
            now: Current UTC time; tests move it forward to expire tokens.

        Raises:
            GitHubAppConfigError: Empty App ID, or a key that isn't an RSA
                private key in PEM format. The message never includes the key.
        """
        if not app_id.strip():
            raise GitHubAppConfigError(f"{APP_ID_VARIABLE} is empty")
        self.app_id = app_id.strip()
        self._key = _load_private_key(private_key)
        self._contents_read_only = contents_read_only
        self._transport = transport
        self._sleep = sleep
        self._now = now
        self._http = httpx.Client(
            base_url=API_URL,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": USER_AGENT},
            timeout=TIMEOUT,
            transport=transport,
        )
        # (installation id, repository) -> token. The lock stops two threads
        # that need the same token at the same moment from both minting one.
        self._tokens: dict[tuple[int, str], InstallationToken] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **kwargs: Any) -> "GitHubApp":
        """Create the App client from the environment variables listed in the module docstring.

        Raises:
            GitHubAppConfigError: A variable is missing, both key variables
                are set, or the key file can't be read or parsed.
        """
        environ = os.environ if environ is None else environ
        app_id = environ.get(APP_ID_VARIABLE, "").strip()
        if not app_id:
            raise GitHubAppConfigError(f"set {APP_ID_VARIABLE} to the App ID from the App's settings page")
        key_text = environ.get(KEY_VARIABLE, "").strip()
        key_path = environ.get(KEY_PATH_VARIABLE, "").strip()
        if key_text and key_path:
            raise GitHubAppConfigError(f"set only one of {KEY_VARIABLE} and {KEY_PATH_VARIABLE}")
        if key_path:
            path = Path(key_path).expanduser()
            try:
                key_text = path.read_text(encoding="utf-8")
            except OSError as error:
                raise GitHubAppConfigError(
                    f"can't read the App's private key at {path.resolve()} ({error.strerror}); "
                    f"{KEY_PATH_VARIABLE} is relative to the current directory"
                ) from None
        elif key_text and "\n" not in key_text:
            # A PEM squeezed into one line of a .env file usually has its line
            # breaks written as the two characters "\n"; restore them.
            key_text = key_text.replace("\\n", "\n")
        if not key_text:
            raise GitHubAppConfigError(f"set {KEY_PATH_VARIABLE} to the App's .pem file (or {KEY_VARIABLE})")
        return cls(app_id, key_text, **kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GitHubApp":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- stage 1: the App JWT --------------------------------------------------

    def app_jwt(self) -> str:
        """Return a freshly signed App JWT, valid for about 9 minutes.

        Signing takes well under a millisecond, so this signs a new one per
        request instead of caching; a new JWT can never be the expired one.
        """
        now = self._now()
        claims = {
            "iat": int((now - JWT_BACKDATE).timestamp()),  # issued at
            "exp": int((now + JWT_LIFETIME).timestamp()),  # expires
            "iss": self.app_id,  # issuer: which App is speaking
        }
        return jwt.encode(claims, self._key, algorithm="RS256")

    def app_info(self) -> AppInfo:
        """Describe the App (``GET /app``): the quickest proof the ID and key match.

        Raises:
            GitHubError: See ``_request``.
        """
        data = self._request("GET", "/app").json()
        return AppInfo(
            name=data["name"],
            slug=data["slug"],
            owner=(data.get("owner") or {}).get("login", ""),
            url=data["html_url"],
            permissions=dict(data.get("permissions") or {}),
            events=tuple(data.get("events") or ()),
        )

    def installations(self) -> list[Installation]:
        """List every installation of the App (``GET /app/installations``), all pages.

        Raises:
            GitHubError: See ``_request``.
        """
        found: list[Installation] = []
        page = 1
        while True:
            batch = self._request("GET", "/app/installations", params={"per_page": 100, "page": page}).json()
            found.extend(
                Installation(
                    id=item["id"],
                    account=item["account"]["login"],
                    repository_selection=item["repository_selection"],
                    suspended=item.get("suspended_at") is not None,
                )
                for item in batch
            )
            if len(batch) < 100:
                return found
            page += 1

    def installation_for(self, repository: str) -> int:
        """Return the id of the installation that covers ``repository`` (``owner/name``).

        Used to attach an installation to repositories subscribed before the
        App existed, and as a check that a repository is really covered.

        Raises:
            GitHubError: Status 404 if the App isn't installed on it (or the
                repository doesn't exist), otherwise see ``_request``.
        """
        response = self._request(
            "GET", f"/repos/{repository}/installation",
            hints={404: f" (the App is not installed on {repository}, or it doesn't exist)"},
        )
        return int(response.json()["id"])

    # -- stage 2: installation tokens ------------------------------------------

    def installation_token(self, installation_id: int, repository: str | None) -> InstallationToken:
        """Return a token for one repository, minting one only if needed.

        A cached token is reused while it has more than ``REFRESH_MARGIN``
        left; otherwise a new one is requested, limited to ``repository``.

        Args:
            installation_id: The installation that covers the repository.
            repository: ``owner/name``. GitHub takes only the name, because an
                installation belongs to one account; the owner is checked
                by GitHub, which answers 422 if the repository isn't part of
                this installation. ``None`` asks instead for a token that
                covers every repository of the installation but may only
                read metadata (names, default branches): enough to list
                them, and nothing else.

        Raises:
            GitHubError: 404 if the installation no longer exists
                (uninstalled), 422 if it doesn't include the repository,
                403 if the owner suspended the App; otherwise see ``_request``.
        """
        key = (installation_id, repository or "")
        with self._lock:
            cached = self._tokens.get(key)
            if cached is not None and cached.expires_at - self._now() > REFRESH_MARGIN:
                return cached
            if repository is None:
                body: dict[str, Any] = {"permissions": {"metadata": "read"}}
            else:
                body = {"repositories": [repository.split("/", 1)[-1]]}
                if self._contents_read_only:
                    body["permissions"] = {"contents": "read"}
            response = self._request(
                "POST", f"/app/installations/{installation_id}/access_tokens",
                json=body,
                hints={
                    403: " (the owner may have suspended the App)",
                    404: f" (installation {installation_id} no longer exists; was the App uninstalled?)",
                    422: f" (installation {installation_id} doesn't include {repository})",
                },
            )
            data = response.json()
            token = InstallationToken(
                token=data["token"],
                expires_at=datetime.fromisoformat(data["expires_at"]),
                installation_id=installation_id,
                repository=repository,
            )
            self._tokens[key] = token
            logger.info("minted a token for %s (installation %s), expires %s",
                        repository or "listing repositories", installation_id, token.expires_at.isoformat())
            return token

    def installation_repositories(self, installation_id: int) -> list[str]:
        """List the repositories (``owner/name``) an installation covers, all pages.

        ``GET /installation/repositories`` answers "which repositories can
        *this token* see", so it is called with the installation's
        metadata-only token, not the App JWT.

        Raises:
            GitHubError: See ``installation_token`` and ``_request``.
        """
        token = self.installation_token(installation_id, None)
        found: list[str] = []
        page = 1
        while True:
            data = self._request(
                "GET", "/installation/repositories", token=token.token, params={"per_page": 100, "page": page}
            ).json()
            batch = data["repositories"]
            found.extend(repository["full_name"] for repository in batch)
            if len(batch) < 100:
                return found
            page += 1

    def client_for(self, installation_id: int, repository: str) -> GitHubClient:
        """Return a ``GitHubClient`` that acts as the App on ``repository``.

        The client keeps the token it was created with, so create one per
        job (which takes seconds to minutes) rather than keeping it for hours.
        """
        token = self.installation_token(installation_id, repository)
        return GitHubClient(token.token, transport=self._transport, sleep=self._sleep)

    # -- plumbing --------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        *,
        hints: Mapping[int, str] | None = None,
        token: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one request authenticated with a fresh App JWT; retry network errors and 5xx.

        ``token`` sends an installation token instead, for the few endpoints
        that answer about one installation rather than about the App.

        Retrying is safe even for the POST that mints tokens: asking twice
        just produces two valid tokens, and the second replaces the first.

        Raises:
            RateLimitExceeded: GitHub refused because of rate limits.
            GitHubError: Any other failure. 401 always means GitHub didn't
                accept the JWT, so its message names the usual causes.
        """
        rejected = (
            " (GitHub rejected the installation token; was the App uninstalled?)" if token else
            (f" (GitHub rejected the App's JWT: check that {APP_ID_VARIABLE} belongs to this private "
             "key, that the key wasn't deleted on the App's settings page, and that this computer's "
             "clock is correct)")
        )
        hints = {401: rejected, **(hints or {})}
        attempts = len(RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            headers = {"Authorization": f"Bearer {token or self.app_jwt()}"}
            try:
                response = self._http.request(method, url, headers=headers, **kwargs)
            except httpx.TransportError as error:
                problem, status = f"network error: {error!r}", None
            else:
                if response.is_success:
                    return response
                _raise_if_rate_limited(response)
                if response.status_code < 500:
                    raise GitHubError(
                        f"{method} {url} returned {response.status_code}: {_message(response)}"
                        f"{hints.get(response.status_code, '')}",
                        response.status_code,
                    )
                problem, status = f"server error {response.status_code}", response.status_code
            if attempt == attempts:
                raise GitHubError(f"{method} {url} failed after {attempts} attempts ({problem})", status)
            delay = RETRY_DELAYS[attempt - 1]
            logger.warning("%s %s: %s; retrying in %.0fs", method, url, problem, delay)
            self._sleep(delay)
        raise AssertionError("unreachable")  # the loop always returns or raises


def _load_private_key(text: str) -> RSAPrivateKey:
    """Parse the PEM text into a key object, failing early with a readable message.

    Parsing here means a wrong file (a public key, a certificate, a truncated
    copy) is reported when the App is configured, not as a confusing 401 on
    the first request. The error never repeats the key's contents.
    """
    try:
        key = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
    except (ValueError, TypeError):
        raise GitHubAppConfigError(
            "the App's private key isn't a valid PEM private key; use the .pem file downloaded from "
            "the App's settings page (it starts with -----BEGIN RSA PRIVATE KEY-----)"
        ) from None
    if not isinstance(key, RSAPrivateKey):
        raise GitHubAppConfigError("the App's private key must be an RSA key (GitHub App keys are RSA)")
    return key
