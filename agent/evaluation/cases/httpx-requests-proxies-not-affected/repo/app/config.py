import os

# Used by the legacy requests-based exporter.
PROXIES = {"https": os.getenv("HTTPS_PROXY", "")}
TIMEOUT = 5.0
