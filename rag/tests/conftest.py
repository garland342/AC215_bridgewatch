import os
import sys
from pathlib import Path

import pytest

# Unit tests import the CLI modules but never create cloud clients.
os.environ.setdefault("GCP_PROJECT", "unit-test-project")
os.environ.setdefault("DOCS_BUCKET", "unit-test-bucket")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="Also run read-only/temporary-table Cloud SQL checks")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--live"):
        for item in items:
            if "live" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="Pass --live with a configured database/proxy"))
