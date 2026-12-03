"""The command line: main(), usage errors, exit codes, the JSON error document, the home screen with no arguments."""

import argparse
import ast
import io
import json
import pathlib
import re
import sys
import urllib.error
import urllib.request

import pytest
from helpers import (
    KEY,
    T2,
    T3,
    World,
    conf,
    no_network,
    put_snapshot,
    run_cli,
    run_main,
    sync_json,
)

from indexwatch import cli, output, store, sync, web

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_main_die_json_document(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(output, "KEY", KEY)
    code, out, err = run_main(
        monkeypatch, capsys, ["sites", "--json"], lambda a: output.die(f"bad {KEY}")
    )
    assert code == 2 and KEY not in err and "bad" in err
    assert json.loads(out) == {"command": "sites", "errors": ["bad ***"], "exit": 2}


def test_main_unexpected_exception_is_3_and_redacted(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(output, "KEY", KEY)

    def boom(a):
        raise TypeError(f"oops {KEY}")

    code, out, err = run_main(monkeypatch, capsys, ["sites", "--json"], boom)
    assert code == 3 and KEY not in err and KEY not in out
    assert (
        json.loads(out)["errors"] == ["TypeError: oops ***"]
        and json.loads(out)["exit"] == 3
    )


def test_main_ctrl_c_and_plain_mode(cfg, monkeypatch, capsys):
    cfg("")

    def stop(a):
        raise KeyboardInterrupt

    code, out, _ = run_main(monkeypatch, capsys, ["sites", "--json"], stop)
    assert code == 130 and json.loads(out)["exit"] == 130

    code, out, err = run_main(
        monkeypatch, capsys, ["sites"], lambda a: output.die("nope")
    )
    assert (code, out, err) == (2, "", "nope\n")  # no JSON without --json


def test_main_bad_config_json(monkeypatch, capsys, tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("bogus = 1\n")
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(f))
    code, out, _ = run_main(monkeypatch, capsys, ["sites", "--json"], lambda a: 0)
    assert code == 2 and json.loads(out)["exit"] == 2


# ---------------------------------------------------------------- I, N
def test_help_says_3_beats_1():
    assert "3 wins over 1" in cli.EPILOG


def test_main_survives_a_console_that_cannot_encode(cfg, monkeypatch):
    cfg("")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    monkeypatch.setattr(sys, "argv", ["indexwatch", "sites"])
    monkeypatch.setattr(sync, "cmd_sites", lambda a: print("caf\u00e9 \u4e2d"))

    with pytest.raises(SystemExit) as e:
        cli.main()

    sys.stdout.flush()
    assert e.value.code == 0 and raw.getvalue() == b"caf? ?\n"


def test_usage_error_with_json_prints_the_error_document(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["indexwatch", "bing", "nosuch", "--json"])
    with pytest.raises(SystemExit) as e:
        cli.main()

    cap = capsys.readouterr()
    doc = json.loads(cap.out)
    assert (
        e.value.code == 2
        and doc["exit"] == 2
        and doc["command"] == "bing"
        and doc["errors"]
    )

    monkeypatch.setattr(sys, "argv", ["indexwatch", "bing", "nosuch"])
    with pytest.raises(SystemExit):
        cli.main()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "argv",
    [
        ["submit"],
    ],
)
def test_commands_that_need_sites_or_engines_exit_2_with_nothing(
    bare_env, monkeypatch, capsys, argv
):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network")
    )

    code, out, err = run_cli(monkeypatch, capsys, *argv, "--json")
    doc = json.loads(out)
    assert code == 2 and doc["exit"] == 2 and doc["errors"]
    assert "Traceback" not in err and err.strip()


@pytest.mark.parametrize(
    "argv, word",
    [
        (["bing", "status"], "Bing is not connected"),
        (["bing", "submit"], "Bing is not connected"),
        (["google", "perf"], "Google is not connected"),
    ],
)
def test_engine_commands_exit_2_when_their_engine_is_missing(
    bare_env, monkeypatch, capsys, argv, word
):
    code, out, err = run_cli(monkeypatch, capsys, *argv, "--json")
    assert code == 2 and word in err
    assert json.loads(out)["exit"] == 2


def test_main_installs_the_redirect_handler(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(urllib.request, "_opener", None)
    run_main(monkeypatch, capsys, ["sites"], lambda a: 0)
    handlers = urllib.request._opener.handlers
    assert any(isinstance(x, web.WebRedirects) for x in handlers)


def test_no_arguments_shows_the_status_when_there_is_a_snapshot(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync_json(monkeypatch, capsys)
    no_network(monkeypatch)

    code, home, _ = run_cli(monkeypatch, capsys)
    assert code == 0
    assert home == run_cli(monkeypatch, capsys, "status")[1]

    code, out, _ = run_cli(monkeypatch, capsys, "--json")
    d = json.loads(out)
    assert code == 0 and d["command"] == "status" and d["snapshot"]["id"] == 1


def test_no_arguments_without_a_snapshot_says_how_to_start(
    bare_env, cfg, monkeypatch, capsys, tmp_path
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    no_network(monkeypatch)

    code, out, _ = run_cli(monkeypatch, capsys)
    assert code == 0

    order = (
        "indexwatch check example.com",
        "indexwatch connect bing",
        "indexwatch connect google",
        "indexwatch doctor",
        "indexwatch sync",
    )

    steps = [out.find(x) for x in order]
    assert min(steps) >= 0 and steps == sorted(
        steps
    )  # in the order a new user takes them
    assert "BING_API_KEY" in out and "property" not in out

    code, out, _ = run_cli(monkeypatch, capsys, "--json")
    assert code == 0 and json.loads(out)["snapshot"] is None


@pytest.mark.parametrize(
    "argv",
    [["visibility"], ["report"], ["audit"], ["lastmod"], ["google", "index"]],
)
def test_the_old_commands_are_gone(monkeypatch, capsys, argv):
    code, _, err = run_cli(monkeypatch, capsys, *argv)
    assert code == 2 and "invalid choice" in err


def test_read_commands_create_nothing(bare_env, cfg, monkeypatch, capsys, tmp_path):
    """No directory, file or schema; a missing database is no snapshot yet."""
    conf(cfg, tmp_path)
    monkeypatch.setattr(cli, "has_terminal", lambda: False)

    for argv in (("status",), ("changes",), ("issues",), ("sites",), (), ("ui",)):
        code, out, _ = run_cli(monkeypatch, capsys, *argv)
        assert code == 0 and not (tmp_path / "data").exists(), argv

    assert "no snapshot yet" in run_cli(monkeypatch, capsys, "status")[1]


def test_read_commands_work_on_a_read_only_data_directory(
    bare_env, cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {}}})
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": {}}},
        {"a.dev": [("page-status", "error", "a.dev/")]},
    )

    folder = tmp_path / "data"
    before = sorted(x.name for x in folder.iterdir())
    folder.chmod(0o500)
    try:
        for argv, code in (
            (("status",), 0),
            (("changes",), 1),
            (("issues",), 1),
            (("sites",), 0),
        ):
            got, out, err = run_cli(monkeypatch, capsys, *argv)
            assert got == code and out and "cannot" not in err, argv
        assert sorted(x.name for x in folder.iterdir()) == before
    finally:
        folder.chmod(0o700)


# ---------------------------------------------------------------- the commands that texts name
# Words that follow "indexwatch" in prose, not in a command.
PROSE = {"is", "has", "needs", "reads", "uses", "knows", "cannot", "history"}
COMMAND = re.compile(
    r"\b(?:indexwatch|searchvis) ((?:(?!\b(?:indexwatch|searchvis)\b)[^\n])*)"
)
END = ".,;:)`'\""  # what may close a command in a sentence


def subparsers_of(parser):
    """{name: parser} of the commands below a parser, {} for a command with none."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def command_problems(text, top):
    """What is wrong with the commands and flags `text` names after "indexwatch": a command the parser does not
    have, or a flag the command does not take. The command ends at the first word that is none of those."""
    problems = []
    text = re.sub(r"\[/?[a-z]*\]", "", text)  # rich style tags: [strong], [/]
    for found in COMMAND.finditer(text):
        node = top
        for word in found.group(1).split():
            bare, choices = word.rstrip(END), subparsers_of(node)
            if bare.startswith("--"):
                if bare.split("=")[0] not in {
                    o for a in node._actions for o in a.option_strings
                }:
                    problems.append(f"{found.group(0)!r}: {node.prog} has no {bare}")
            elif choices:
                names = bare.split("|")
                if not all(re.fullmatch(r"[a-z][a-z-]*", n) for n in names) or (
                    node is top and bare in PROSE
                ):
                    break  # an argument, or a sentence about indexwatch

                if not set(names) <= set(choices):
                    problems.append(
                        f"{found.group(0)!r}: {node.prog} has no command {bare}"
                    )
                    break

                node = choices[names[0]]
            elif not re.fullmatch(r"[\w.|=<>/-]+", bare):
                break

            if bare != word:
                break

    return problems


def test_the_checker_finds_commands_and_flags_that_do_not_exist():
    top, _ = cli.build_parser()
    assert command_problems("run indexwatch bing submit --apply --force", top) == []
    assert command_problems("indexwatch connect bing|google", top) == []
    assert command_problems("indexwatch is writing the history", top) == []
    assert command_problems("[strong]indexwatch connect bing --replace[/]", top) == []
    assert (
        command_problems("indexwatch connect bing, or indexwatch sync --fresh", top)
        == []
    )

    assert len(command_problems("run indexwatch bing submit-sitemaps", top)) == 1
    assert len(command_problems("run indexwatch bing submit --urls --nope", top)) == 1
    assert len(command_problems("run indexwatch submit --only bing", top)) == 1
    assert len(command_problems("run indexwatch resubmit", top)) == 1


def test_every_text_in_the_code_names_only_commands_and_flags_the_parser_has():
    top, _ = cli.build_parser()
    problems, gone = (
        [],
        {old for old, _ in store.OLD_COMMANDS},
    )  # these name commands that are gone

    for path in sorted(pathlib.Path(cli.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value not in gone
            ):
                problems += [
                    f"{path.name}:{node.lineno}: {p}"
                    for p in command_problems(node.value, top)
                ]
    assert not problems, problems


def test_old_spellings_are_gone_and_their_current_forms_are_real():
    top, _ = cli.build_parser()
    for old, current in store.OLD_COMMANDS:
        assert command_problems(f"run {current} --json", top) == [], current
        if old.startswith("indexwatch "):  # a command the parser has dropped
            assert command_problems(f"run {old} --json", top), old


def test_a_stored_action_names_its_commands_as_they_are_now(monkeypatch, tmp_path):
    monkeypatch.setattr(
        store,
        "OLD_COMMANDS",
        (
            ("searchvis", "indexwatch"),
            ("indexwatch bing urls", "indexwatch bing submit --urls"),
        ),
    )

    conn = store.open_db(tmp_path / "data")
    snap, _ = store.open_snapshot(conn, "2026-11-14T09:30:00Z")
    old = "run searchvis bing urls --apply, then indexwatch bing urls --apply"
    store.replace_findings(
        conn,
        snap,
        "a.dev",
        [output.fnd("page-status", "error", "Page", "a.dev/", "x", old)],
    )

    [found] = store.get_findings(conn, snap, "a.dev")
    conn.close()

    assert found["action"] == (
        "run indexwatch bing submit --urls --apply, then indexwatch bing submit --urls --apply"
    )


def test_every_count_flag_rejects_a_value_below_its_minimum():
    _, parsers = cli.build_parser()
    actions = [
        (prog, a)
        for prog, parser in parsers.items()
        for a in parser._actions
        if a.option_strings
    ]

    # a count has a minimum, so it is never a bare int, whatever its default is
    assert not [(prog, a.option_strings) for prog, a in actions if a.type is int]

    counted = [
        (prog, a)
        for prog, a in actions
        if getattr(a.type, "__qualname__", "").startswith("whole_number")
    ]

    assert {a.option_strings[0] for _, a in counted} >= {
        "--limit",
        "--days",
        "--top",
        "--stale-days",
        "--reserve",
    }

    for prog, a in counted:
        for bad in ("-1", "x", "1.5", ""):
            with pytest.raises(argparse.ArgumentTypeError):
                a.type(bad)
        if a.default is not None:
            assert a.type(str(a.default)) == a.default, (prog, a.option_strings)


@pytest.mark.parametrize(
    "argv, text",
    [
        (("check", "a.dev", "--limit", "-1"), "--limit"),
        (("google", "perf", "--days", "0"), "--days"),
        (("google", "perf", "--top", "0"), "--top"),
        (("submit", "--stale-days", "-1"), "--stale-days"),
        (("bing", "submit", "--stale-days", "-1"), "--stale-days"),
        (("bing", "submit", "--reserve", "-1"), "--reserve"),
    ],
)
def test_a_count_below_its_minimum_is_a_usage_error(monkeypatch, capsys, argv, text):
    code, _, err = run_cli(monkeypatch, capsys, *argv)
    assert code == 2 and text in err and "whole number" in err


@pytest.mark.parametrize(
    "stored, current",
    [
        ("run searchvis bing submit --apply", "run indexwatch bing submit --apply"),
        ("run searchvis visibility --json", "run indexwatch status --json"),
        ("then indexwatch report.", "then indexwatch issues."),
        ("run indexwatch google index", "run indexwatch sync"),
        ("run indexwatch audit example.com", "run indexwatch check example.com"),
        ("the indexwatch reports are shown", "the indexwatch reports are shown"),
        ("indexwatch status", "indexwatch status"),
    ],
)
def test_the_commands_of_the_old_script_are_named_as_they_are_now(stored, current):
    assert store.current_action(stored) == current


# ---------------------------------------------------------------- import, issues --all, and the docs
def test_the_epilog_has_import_import_refresh_and_issues_all():
    lines = {x.strip().split("  ")[0]: x for x in cli.EPILOG.splitlines() if x.strip()}

    for command in (
        "indexwatch import",
        "indexwatch import --refresh",
        "indexwatch issues --all",
    ):
        assert command in lines, command

    assert "Indexing > Pages" in lines["indexwatch import"]
    assert "fixed" in lines["indexwatch import --refresh"]
    assert "every finding" in lines["indexwatch issues --all"]
    assert "import --refresh with URLs still bad" in cli.EPILOG
    assert "NO_COLOR=1" in cli.EPILOG


def test_import_and_issues_take_the_flags_the_texts_name(monkeypatch, capsys):
    top, parsers = cli.build_parser()
    imp, issues = parsers["indexwatch import"], parsers["indexwatch issues"]
    flags = lambda p: {o for a in p._actions for o in a.option_strings}  # noqa: E731

    assert {"--refresh", "--property"} <= flags(imp)
    assert {"--all", "--site"} <= flags(issues)
    assert not {"--refresh", "--property", "--all"} & flags(parsers["indexwatch status"])

    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--help")
    assert code == 0 and "--all" in out and "root cause" in out
    assert "max_age_days" in run_cli(monkeypatch, capsys, "import", "--help")[1]


DOCS = pathlib.Path(__file__).parent.parent


@pytest.mark.parametrize("name", ["README.md"])
def test_the_docs_name_only_commands_and_flags_the_parser_has(name):
    """The commands in code spans, indented blocks and fenced blocks of the README are real."""
    top, _ = cli.build_parser()
    text = (DOCS / name).read_text(encoding="utf-8")
    fenced = re.findall(r"^```[a-z]*\n(.*?)^```", text, flags=re.M | re.S)

    code = (
        re.findall(r"`([^`\n]+)`", text)
        + [x.strip() for x in text.splitlines() if x.startswith("    ")]
        + [x.strip() for block in fenced for x in block.splitlines()]
    )

    assert any(x.startswith("indexwatch import") for x in code)
    problems = [p for x in code for p in command_problems(x, top)]
    assert not problems, problems
