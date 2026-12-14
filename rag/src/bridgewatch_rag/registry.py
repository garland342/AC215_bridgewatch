"""The latest published version of a package on PyPI or npm, for the repository page.

The page compares what a repository pins with what upstream has released
("pinned 3.36.0, latest 3.68.0"). The monitor doesn't store latest versions,
so they are read from the registries' public JSON APIs (fixed hosts, no
credentials), like the monitor's ``registries.latest_version``, which this
mirrors so the API needn't import monitor code.

Answers are cached in memory for ``CACHE_SECONDS``: a repository page lists
up to ~20 packages and is reloaded while a review runs, and a release every
few minutes is far more often than packages actually publish. A failed lookup
gives ``None`` (the page shows "unknown") and is cached briefly, so a
registry outage doesn't slow every page load.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import httpx
from packaging.version import InvalidVersion, Version

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 4.0
CACHE_SECONDS = 900
FAILURE_CACHE_SECONDS = 120
MAX_PARALLEL = 8

# (ecosystem, name) -> latest version or None; tests pass their own.
LatestLookup = Callable[[str, str], "str | None"]

_cache: dict[tuple[str, str], tuple[float, str | None]] = {}
_lock = threading.Lock()


def fetch_latest(ecosystem: str, name: str, *, client: httpx.Client | None = None) -> str | None:
    """Ask the registry for ``name``'s newest non-pre-release version (no cache)."""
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
        # PyPI's info.version can be a pre-release; Bridgewatch never reports those.
        return None if Version(version).is_prerelease else version
    except InvalidVersion:
        return version


def latest_version(ecosystem: str, name: str, *, now: Callable[[], float] = time.monotonic) -> str | None:
    """``fetch_latest`` with the in-memory cache."""
    key = (ecosystem, name)
    with _lock:
        cached = _cache.get(key)
    if cached and now() < cached[0]:
        return cached[1]
    value = fetch_latest(ecosystem, name)
    with _lock:
        _cache[key] = (now() + (CACHE_SECONDS if value else FAILURE_CACHE_SECONDS), value)
    return value


def latest_versions(packages: Iterable[tuple[str, str]], lookup: LatestLookup = latest_version) -> dict:
    """Look up several packages at once (in parallel, so a page waits for the slowest, not the sum)."""
    keys = list(dict.fromkeys(packages))
    if not keys:
        return {}
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(keys))) as pool:
        return dict(zip(keys, pool.map(lambda key: lookup(*key), keys), strict=True))


def is_at_least(version: str | None, other: str | None) -> bool:
    """Whether ``version`` >= ``other``; False when either is missing or can't be compared."""
    if not version or not other:
        return False
    try:
        return Version(version) >= Version(other)
    except InvalidVersion:
        return version == other
