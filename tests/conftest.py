"""Fixtures of test_cli.py that test_connect.py uses too."""

import pytest
from test_cli import cfg, today  # noqa: F401

SETUP_VARS = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "INDEXWATCH_CONFIG",
    "INDEXWATCH_DEBUG",
    "BING_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
)


@pytest.fixture(autouse=True)
def private_home(tmp_path_factory, monkeypatch):
    """No test may read or write the developer's own config, keys or history."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    for var in SETUP_VARS:
        monkeypatch.delenv(var, raising=False)
