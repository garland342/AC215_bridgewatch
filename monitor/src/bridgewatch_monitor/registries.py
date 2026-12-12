"""Latest published versions from the package registries (PyPI, npm).

Used when a repository doesn't say which version of a package it uses: no
exact pin, no lock file. A fresh install then gets the newest release, so
BridgeWatch assumes that version as of the moment the repository connected,
and only later releases count as upgrades for it.

Public, read-only JSON APIs on fixed hosts; no credentials. A failed lookup
returns ``None`` (the version stays unknown), never an error: it must not
stop a repository from being subscribed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from urllib.parse import quote

import httpx
from packaging.version import InvalidVersion, Version

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0

# (ecosystem, package name) -> latest version, or None if unknown.
LatestLookup = Callable[[str, str], "str | None"]


def latest_version(ecosystem: str, name: str, *, client: httpx.Client | None = None) -> str | None:
    """The newest non-pre-release version of ``name`` on PyPI or npm, or ``None``."""
    if ecosystem == "pypi":
        url = f"https://pypi.org/pypi/{quote(name, safe='')}/json"
    elif ecosystem == "npm":
        url = f"https://registry.npmjs.org/{quote(name, safe='@')}/latest"
    else:
        return None
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS, headers={"Accept": "application/json"})
    try:
        response = http.get(url)
        if response.status_code != 200:
            logger.warning("%s:%s: registry answered %s", ecosystem, name, response.status_code)
            return None
        data = response.json()
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("%s:%s: registry lookup failed: %s", ecosystem, name, error)
        return None
    finally:
        if client is None:
            http.close()
    version = (data.get("info") or {}).get("version") if ecosystem == "pypi" else data.get("version")
    if not isinstance(version, str):
        return None
    try:
        # PyPI's info.version is the latest release, which can be a pre-release
        # for some projects; never assume a pre-release is installed.
        return None if Version(version).is_prerelease else version
    except InvalidVersion:
        return version
