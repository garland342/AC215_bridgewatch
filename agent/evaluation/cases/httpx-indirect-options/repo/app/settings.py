"""Client settings, overridable per environment."""

import os

HTTP_CLIENT_OPTIONS = {
    "timeout": float(os.getenv("HTTP_TIMEOUT", "10")),
    "follow_redirects": True,
    # Corporate proxy, when set.
    "proxies": os.getenv("HTTPS_PROXY") or None,
    "headers": {"User-Agent": "status-checker/1.4"},
}
