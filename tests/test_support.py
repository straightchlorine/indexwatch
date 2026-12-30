"""Tests of the shared test setup in conftest.py, of small helpers with no home of their own, and the
layer guard: which module of the package may import which."""

import ast
import importlib
import importlib.metadata
import os
import webbrowser
from pathlib import Path

import pytest

import indexwatch
from indexwatch import output

pytestmark = pytest.mark.usefixtures("engines_connected")


@pytest.mark.parametrize(
    "call",
    [
        lambda: webbrowser.open("https://a.dev/"),
        lambda: webbrowser.open_new("https://a.dev/"),
        lambda: webbrowser.open_new_tab("https://a.dev/"),
        lambda: webbrowser.get("firefox").open("https://a.dev/"),
        lambda: webbrowser.get().open_new_tab("https://a.dev/"),
    ],
)
def test_the_browser_guard_fails_a_test_that_opens_a_page(call):
    with pytest.raises(pytest.fail.Exception, match="open a browser on https://a.dev/"):
        call()


def test_a_test_can_still_record_the_urls_instead(monkeypatch):
    urls = []
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: urls.append(url) or True)
    webbrowser.open("https://a.dev/")
    assert urls == ["https://a.dev/"]


def test_printable_removes_terminal_control_characters():
    assert output.printable("a\x1b[31mred\x07\x00b") == "a[31mredb"
    assert output.printable("a\tb\nc") == "a b c"
    assert output.printable("a\rb\x7fc\x9bd\x85e") == "abcde"
    assert output.printable("x\u202eevil\u202c \u2066y\u2069") == "xevil y"
    assert output.printable("plain é 中 \U0001f600") == "plain é 中 \U0001f600"


def test_printable_passes_none_and_non_text_through():
    assert output.printable(None) is None
    assert output.printable("") == ""
    assert output.printable(42) == "42"


def test_the_version_is_unknown_when_the_package_is_not_installed(monkeypatch):
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    try:
        assert importlib.reload(indexwatch).__version__ == "unknown"
    finally:
        monkeypatch.undo()
        importlib.reload(indexwatch)


def test_fixture_clears_the_loaded_key():
    assert output.KEY == ""
    output.KEY = "leaks?"  # the next test must see "" again


def test_fixture_cleared_the_key_again():
    assert output.KEY == ""


def test_the_suite_never_uses_the_developers_own_home():
    home = Path("~").expanduser()
    assert "pytest" in str(home) and not (home / ".config" / "indexwatch").exists()
    assert not any(os.environ.get(v) for v in ("BING_API_KEY", "INDEXWATCH_CONFIG"))


# Layers of the modules, lowest first. A module imports only modules of a lower layer, as whole
# modules (`from indexwatch import config`), never `from indexwatch.x import name`.
LAYERS = {
    "urltools": 0,
    "store": 0,
    "output": 1,
    "config": 2,
    "web": 3,
    "url_list": 3,
    "bing_api": 4,
    "google_api": 4,
    "audit": 5,
    "diagnosis": 5,
    "engines": 5,
    "gather": 6,
    "report_view": 6,
    "submit": 6,
    "snapshots": 7,
    "sync": 8,
    "reports": 8,
    "tui_data": 8,
    "triage": 8,
    "connect": 9,
    "doctor": 9,
    "tui": 9,
    "init": 10,
    "cli": 11,
}

SRC = Path(indexwatch.__file__).parent


def indexwatch_imports(path):
    """(line, module imported) for each import of another indexwatch module in the file,
    and (line, "!...") for an import form that is not allowed."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level:
            found.append((node.lineno, f"!relative import {node.module or ''}"))
        elif isinstance(node, ast.ImportFrom) and node.module == "indexwatch":
            for alias in node.names:
                if alias.name == "__version__" and alias.asname is None:
                    continue

                if alias.asname is not None:
                    found.append((node.lineno, f"!alias {alias.name}"))
                else:
                    found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "indexwatch."
        ):
            found.append((node.lineno, f"!from {node.module} import ..."))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("indexwatch."):
                    found.append((node.lineno, f"!import {alias.name}"))

    return found


@pytest.mark.parametrize(
    "line, found",
    [
        ("from . import gather", "!relative import "),
        ("from .sync import cmd_sites", "!relative import sync"),
        ("from .. import gather", "!relative import "),
        ("from indexwatch import gather", "gather"),
        ("from indexwatch import gather as g", "!alias gather"),
        ("from indexwatch.gather import Run", "!from indexwatch.gather import ..."),
        ("import indexwatch.gather", "!import indexwatch.gather"),
    ],
)
def test_the_import_guard_sees_every_form_of_import(tmp_path, line, found):
    path = tmp_path / "m.py"
    path.write_text(line + "\n")
    assert indexwatch_imports(path) == [(1, found)]


def test_every_module_has_a_layer():
    modules = {p.stem for p in SRC.glob("*.py")} - {"__init__", "__main__"}
    assert modules == set(LAYERS)


def test_modules_import_only_whole_modules_of_a_lower_layer():
    problems = []
    for path in sorted(SRC.glob("*.py")):
        if path.stem in ("__init__", "__main__"):
            continue

        for line, name in indexwatch_imports(path):
            if name.startswith("!"):
                problems.append(f"{path.name}:{line}: {name}")
            elif name not in LAYERS:
                problems.append(f"{path.name}:{line}: unknown module {name}")
            elif LAYERS[name] >= LAYERS[path.stem]:
                problems.append(f"{path.name}:{line}: imports {name}, not a lower layer")
    assert not problems, problems


def test_the_tests_import_only_whole_modules_too():
    problems = []
    for path in sorted(Path(__file__).parent.glob("*.py")):
        for line, name in indexwatch_imports(path):
            if name.startswith("!"):
                problems.append(f"{path.name}:{line}: {name}")
    assert not problems, problems


def test_gitignore_keeps_search_console_exports_out_and_the_test_fixtures_in():
    gitignore = Path(__file__).parent.parent / ".gitignore"
    if not gitignore.exists():
        pytest.skip("no .gitignore here: the sdist does not ship it")

    lines = gitignore.read_text().splitlines()
    for pattern in ("*-Coverage-*.zip", "*-Coverage-Drilldown-*.zip"):
        assert pattern in lines

    # the fixtures are JSON and CSV files, which `*.json` and `*.csv` would hide: the exception comes after them
    assert lines.index("!tests/fixtures/**") > max(
        lines.index("*.json"), lines.index("*.csv")
    )


def test_no_test_file_imports_another_test_file():
    """Shared test code lives in helpers.py and conftest.py, so a test file never runs another one's module code."""
    tests = Path(__file__).parent
    names = {p.stem for p in tests.glob("test_*.py")}

    found = []
    for path in sorted(tests.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            mods = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module]
                if isinstance(node, ast.ImportFrom) and node.module
                else []
            )
            found += [f"{path.name}: {m}" for m in mods if m.split(".")[0] in names]
    assert found == []
