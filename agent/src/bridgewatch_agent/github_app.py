"""Get a one-repository token from the BridgeWatch GitHub App, for the hosted worker.

The worker clones a subscribed repository and opens an issue on it. It does
both as the GitHub App (``bridgewatch-ac-215[bot]``), with a token that is
minted just before the work starts, covers only that one repository, and
expires an hour later. No personal token is involved.

How a token is obtained (three requests' worth of work, one call here):

1. Sign an **App JWT** with the App's private key (RS256). It proves "I am
   App <id>" for up to 10 minutes and can only call ``/app``-level endpoints.
2. Ask which **installation** covers the repository
   (``GET /repos/{owner}/{repo}/installation``, with the JWT). A 404 means
   the App isn't installed there, so the work must wait.
3. Exchange the JWT for an **installation token** limited to that repository
   (``POST /app/installations/{id}/access_tokens``).

The installation is looked up by name for every message, not stored in the
message, so it is always current: a repository that reinstalled the App gets
a new installation id, and an old message still finds it.

This is a deliberately small copy of the monitor's
``bridgewatch_monitor.github_app``. The monitor and the agent are separate
packages that share contracts (the ChangeEvent envelope, the outbox message),
not code, so each can be built and deployed on its own. This side needs only
"a token for this repository", without caching or listing installations.
The configuration variables are the same:

- ``BRIDGEWATCH_APP_ID``
- ``BRIDGEWATCH_APP_PRIVATE_KEY_PATH`` (the ``.pem`` file; use an absolute
  path, because the pipeline runs the worker from the ``agent/`` folder), or
  ``BRIDGEWATCH_APP_PRIVATE_KEY`` (the PEM text itself, as a cloud secret
  store injects it). Set one of the two.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

APP_ID_VARIABLE = "BRIDGEWATCH_APP_ID"
KEY_PATH_VARIABLE = "BRIDGEWATCH_APP_PRIVATE_KEY_PATH"
KEY_VARIABLE = "BRIDGEWATCH_APP_PRIVATE_KEY"
GITHUB_API = "https://api.github.com"

# Same JWT timing as the monitor: claim it was issued a minute ago (clocks
# differ slightly) and let it expire after 9 minutes (GitHub's maximum is 10).
JWT_BACKDATE = timedelta(seconds=60)
JWT_LIFETIME = timedelta(minutes=9)


class AppConfigError(ValueError):
    """The App isn't configured (missing variable, unreadable or invalid key). Fix ``.env``."""


class AppNotInstalled(RuntimeError):
    """The App isn't installed on the repository (or no longer covers it): the work must wait."""


class AppTokenError(RuntimeError):
    """GitHub refused or couldn't be reached while minting a token. Worth retrying later."""


class GitHubAppTokens:
    """Mint installation tokens for single repositories. Call it like a function: ``tokens("owner/repo")``."""

    def __init__(
        self,
        app_id: str,
        private_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Check the configuration now, so a wrong key fails at start-up, not mid-run.

        Raises:
            AppConfigError: Empty App ID or a key that isn't an RSA private
                key in PEM format. The message never contains the key.
        """
        if not app_id.strip():
            raise AppConfigError(f"{APP_ID_VARIABLE} is empty")
        self.app_id = app_id.strip()
        try:
            key = serialization.load_pem_private_key(private_key.encode("utf-8"), password=None)
        except (ValueError, TypeError):
            raise AppConfigError(
                "the App's private key isn't a valid PEM private key; use the .pem file from the App's settings page"
            ) from None
        if not isinstance(key, RSAPrivateKey):
            raise AppConfigError("the App's private key must be an RSA key (GitHub App keys are RSA)")
        self._key = key
        self._now = now
        self._http = httpx.Client(
            base_url=GITHUB_API,
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "bridgewatch-agent"},
            timeout=30,
            transport=transport,
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **kwargs) -> GitHubAppTokens:
        """Create the token source from the variables in the module docstring.

        Raises:
            AppConfigError: Missing App ID or key, both key variables set,
                or a key file that can't be read.
        """
        environ = os.environ if environ is None else environ
        app_id = environ.get(APP_ID_VARIABLE, "").strip()
        if not app_id:
            raise AppConfigError(f"set {APP_ID_VARIABLE} to the BridgeWatch GitHub App's ID")
        key_text = environ.get(KEY_VARIABLE, "").strip()
        key_path = environ.get(KEY_PATH_VARIABLE, "").strip()
        if key_text and key_path:
            raise AppConfigError(f"set only one of {KEY_VARIABLE} and {KEY_PATH_VARIABLE}")
        if key_path:
            path = Path(key_path).expanduser()
            try:
                key_text = path.read_text(encoding="utf-8")
            except OSError as error:
                raise AppConfigError(
                    f"can't read the App's private key at {path.resolve()} ({error.strerror}); "
                    f"use an absolute path in {KEY_PATH_VARIABLE}"
                ) from None
        elif key_text and "\n" not in key_text:
            key_text = key_text.replace("\\n", "\n")  # a PEM squeezed into one .env line
        if not key_text:
            raise AppConfigError(f"set {KEY_PATH_VARIABLE} to the App's .pem file (or {KEY_VARIABLE})")
        return cls(app_id, key_text, **kwargs)

    def close(self) -> None:
        self._http.close()

    def app_jwt(self) -> str:
        """A freshly signed App JWT (see the module docstring, step 1)."""
        now = self._now()
        claims = {
            "iat": int((now - JWT_BACKDATE).timestamp()),
            "exp": int((now + JWT_LIFETIME).timestamp()),
            "iss": self.app_id,
        }
        return jwt.encode(claims, self._key, algorithm="RS256")

    def __call__(self, repository: str) -> str:
        """Return a one-hour token for ``repository`` (``owner/name``) alone.

        Raises:
            AppNotInstalled: The App doesn't cover the repository.
            AppTokenError: Anything else (network, GitHub refusing the JWT,
                a suspended installation); the message should be retried.
        """
        installation = self._call("GET", f"/repos/{repository}/installation", {
            404: None,  # handled below
        })
        if installation is None:
            raise AppNotInstalled(f"the BridgeWatch GitHub App is not installed on {repository}")
        name = repository.split("/", 1)[1]
        minted = self._call("POST", f"/app/installations/{installation['id']}/access_tokens", {
            403: " (the owner may have suspended the App)",
            404: " (the installation was just removed)",
            422: f" (the installation doesn't include {repository})",
        }, json={"repositories": [name]})
        return minted["token"]

    def _call(self, method: str, url: str, hints: dict[int, str | None], **kwargs) -> dict | None:
        """One request with a fresh JWT. Returns ``None`` for a status whose hint is ``None``."""
        try:
            response = self._http.request(method, url, headers={"Authorization": f"Bearer {self.app_jwt()}"},
                                          **kwargs)
        except httpx.TransportError as error:
            raise AppTokenError(f"{method} {url}: network error: {error!r}") from None
        if response.is_success:
            return response.json()
        if response.status_code in hints and hints[response.status_code] is None:
            return None
        hint = hints.get(response.status_code) or (
            f" (GitHub rejected the App's JWT: check that {APP_ID_VARIABLE} belongs to this private key, "
            "that the key wasn't deleted, and that this computer's clock is correct)"
            if response.status_code == 401 else ""
        )
        raise AppTokenError(f"{method} {url} returned {response.status_code}{hint}")
