"""Shared test setup for every module in tests/.

Fixtures that apply to every test without being asked for (autouse): `private_home`
(HOME and XDG paths in a temp dir), `clean_state` (the module state of output, web and config),
`every_finding_has_a_code` (every finding a test makes carries a code from output.CODES),
`no_browser` (webbrowser.open fails the test) and `close_http_errors`.

Fixtures a test asks for by name, with no import in a new test file: `cfg` (load a
config.toml from TOML text), `today` (a fixed config.today(); call it with n to move n days
on), `bare_env` (the real connected checks in an empty environment), `engines_connected`
(both engines count as connected: most tests mock bing_api.bing and google_api.gsc; a test file
asks for it with `pytestmark = pytest.mark.usefixtures("engines_connected")`), `home` (an empty
config and data directory, no keys, stdin is a terminal: test_connect and test_doctor ask for it).

Plain helpers used by several test files are in helpers.py (`from helpers import ...`); no test
file imports another test file. It holds `D0` (the date `today` starts on) and `http_error`
(an HTTPError that is closed after the test), the commands as functions (`run_cli`,
`sync_json`, `changes`, `status`: run a command, return exit code and output),
`fake_net`, `serve`, `World` (a fake network and Google), `FakeResp`, `FakeBing`,
`conf`, `db` and `fx` (a file of tests/fixtures).
"""

import datetime
import io
import sys
import time
import urllib.request

import pytest
from helpers import D0, HTTP_ERRORS

from indexwatch import config, output, web

REAL_BING, REAL_GOOGLE = config.bing_connected, config.google_connected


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


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """The module state of output, web and config must not leak between tests (random order)."""
    for state in (output.FAILS, web.DEAD, web.SKIPPED, config.CFG):
        state.clear()
    monkeypatch.setattr(output, "KEY", "")
    monkeypatch.setattr(config, "TODAY", config.TODAY)


@pytest.fixture(autouse=True)
def every_finding_has_a_code(monkeypatch):
    """Every finding any test produces must carry a code from output.CODES."""
    made = []
    real = output.fnd

    def spy(*a, **k):
        made.append(real(*a, **k))
        return made[-1]

    monkeypatch.setattr(output, "fnd", spy)

    yield
    assert all(f["code"] in output.CODES for f in made), [
        f for f in made if f["code"] not in output.CODES
    ]


@pytest.fixture
def engines_connected(monkeypatch):
    """Most tests mock bing_api.bing and google_api.gsc, so both engines count as connected; `bare_env` undoes that."""
    monkeypatch.setattr(config, "bing_connected", lambda: True)
    monkeypatch.setattr(config, "google_connected", lambda: True)


@pytest.fixture(autouse=True)
def close_http_errors():
    """An HTTPError holds a temp file: close those made by http_error() after the test."""
    yield
    while HTTP_ERRORS:
        HTTP_ERRORS.pop().close()


class BrowserGuard:
    """Stands in for any webbrowser controller: opening a page fails the test."""

    def open(self, url, *args, **kwargs):
        pytest.fail(f"a test tried to open a browser on {url}")

    open_new = open_new_tab = open


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """Nothing may open the developer's browser; a test that wants the URLs patches webbrowser.open."""
    guard = BrowserGuard()
    monkeypatch.setattr("webbrowser.open", guard.open)
    monkeypatch.setattr("webbrowser.open_new", guard.open_new)
    monkeypatch.setattr("webbrowser.open_new_tab", guard.open_new_tab)
    monkeypatch.setattr("webbrowser.get", lambda *args, **kwargs: guard)


@pytest.fixture
def bare_env(monkeypatch, tmp_path):
    """The real connected checks in an empty environment: no keys, no credentials, no config file.
    A test that needs a config calls cfg(...) afterwards."""
    monkeypatch.setattr(config, "bing_connected", REAL_BING)
    monkeypatch.setattr(config, "google_connected", REAL_GOOGLE)

    for k in ("BING_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "none" / "config.toml"))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    config.load_config()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Load a config from a tmp file; returns a function taking the TOML text."""

    def load(text=""):
        f = tmp_path / "config.toml"
        f.write_text(text)
        monkeypatch.setenv("INDEXWATCH_CONFIG", str(f))
        config.load_config()
        return f

    monkeypatch.setattr(time, "sleep", lambda s: None)
    return load


@pytest.fixture
def today(monkeypatch):
    """A fixed today (sync reads config.today() once per run); the returned function moves it n days after D0."""
    monkeypatch.setattr(
        config, "TODAY", D0
    )  # sync sets it; this makes the teardown restore it

    def move(n):
        monkeypatch.setattr(config, "today", lambda: D0 + datetime.timedelta(days=n))

    move(0)
    return move


class Terminal(io.StringIO):
    """A stdin that is a terminal; a test that wants a pipe passes stdin= to run()."""

    def isatty(self):
        return True


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty home: config dir and data dir that do not exist yet, no keys, no network. stdin is a terminal."""
    monkeypatch.setattr(sys, "stdin", Terminal())

    for k in ("BING_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "conf" / "config.toml"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(time, "sleep", lambda s: None)

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **k: pytest.fail("no network in this test"),
    )

    config.load_config()
    return tmp_path
