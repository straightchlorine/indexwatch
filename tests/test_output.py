"""The output contract: redacting secrets, the console that does not wrap, and the registry of finding codes."""

import ast
import io
import itertools
import json
import re
from pathlib import Path

import pytest
from helpers import KEY, T3, conf, put_snapshot, run_cli
from rich.default_styles import DEFAULT_STYLES
from rich.style import Style

from indexwatch import audit, output

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_redact(monkeypatch):
    monkeypatch.setattr(output, "KEY", KEY)
    pem = "-----BEGIN PRIVATE KEY-----\nabc\ndef\n-----END PRIVATE KEY-----"
    text = f"key {KEY} url https://x/y?apikey=other&q=1 {pem} done"
    out = output.redact(text)
    assert KEY not in out and "other" not in out and "abc" not in out
    assert "q=1" in out and "done" in out


def test_redact_runs_before_truncation(monkeypatch):
    monkeypatch.setattr(output, "KEY", KEY)
    for n in range(14, 30):  # whichever cut falls inside the key
        text = output.msg(ValueError("x" * 8 + KEY), n)
        assert "k3y" not in text and len(text) <= n


def test_stderr_console_does_not_wrap():
    assert output.err.soft_wrap is True


def test_every_finding_has_a_code():
    used = {
        code
        for path in Path(output.__file__).parent.glob("*.py")
        for code in re.findall(r'fnd\(\s*"([a-z-]+)"', path.read_text(encoding="utf-8"))
    }
    assert used and used <= set(output.CODES)
    assert all(re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", c) for c in output.CODES)


def codes_named_in(tree):
    """(the finding codes the module names, the calls of fnd() whose code it could not read). A code is a literal,
    or a name or an f-string made of names that tuples bind to literals: `code, severity = "x", "info"`, or
    `for key, code in TABLE` with TABLE a literal of the module."""
    tables = {  # the literals bound to a name at the top of the module
        t.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    }
    bound = {}  # name -> the strings it takes at a position of a tuple

    def bind(target, rows):
        for i, name in enumerate(target.elts):
            for row in rows:
                if (
                    isinstance(name, ast.Name)
                    and isinstance(row, ast.Tuple)
                    and len(row.elts) == len(target.elts)
                    and isinstance(row.elts[i], ast.Constant)
                    and isinstance(row.elts[i].value, str)
                ):
                    bound.setdefault(name.id, set()).add(row.elts[i].value)

    def read(arg):
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return {arg.value}
        if isinstance(arg, ast.Name):
            return bound.get(arg.id, set())
        if isinstance(arg, ast.JoinedStr):
            parts = [
                read(v.value) if isinstance(v, ast.FormattedValue) else read(v)
                for v in arg.values
            ]
            return (
                {"".join(p) for p in itertools.product(*parts)} if all(parts) else set()
            )
        return set()

    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
            if isinstance(node.targets[0], ast.Tuple):
                bind(node.targets[0], [node.value])
        elif isinstance(node, ast.For | ast.comprehension) and isinstance(
            node.target, ast.Tuple
        ):
            rows = (
                tables.get(node.iter.id)
                if isinstance(node.iter, ast.Name)
                else node.iter
            )
            if isinstance(rows, ast.Tuple | ast.List):
                bind(node.target, rows.elts)
    found, unread = set(), []
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", "")) == "fnd"
        ):
            codes = read(node.args[0])
            found |= codes
            if not codes:
                unread.append(ast.unparse(node.args[0]))
    return found, sorted(unread)


def test_every_code_the_source_names_is_registered():
    """Also the codes that are built in a variable: a renamed one must fail here, not only when a test runs it."""
    used, unread = set(), []
    for path in Path(output.__file__).parent.glob("*.py"):
        found, bad = codes_named_in(ast.parse(path.read_text(encoding="utf-8")))
        used |= found
        unread += [(path.name, x) for x in bad]
    # the lastmod codes are the keys of audit.LASTMOD_FINDINGS, which a loop over the sitemap rows uses
    assert unread == [("audit.py", "code")]
    used |= set(audit.LASTMOD_FINDINGS)
    assert used <= set(output.CODES), used - set(output.CODES)
    # the guard sees the codes of both kinds, so it is not passing because it sees none
    assert {"bing-sitemap-stale", "bing-dns-failures", "google-fetch-failed"} <= used
    assert {"title-duplicate", "description-duplicate", "page-status"} <= used


def test_the_code_guard_reads_codes_built_in_variables():
    tree = ast.parse(
        'code, sev = "one-a", "info"\n'
        'for key, code, what in ((1, "two-b", 2), (1, "three-c", 2)):\n'
        "    fnd(code, sev)\n"
        'for seen, label in ((1, "title"), (2, "text")):\n'
        '    fnd(f"{label}-dup")\n'
        'fnd(f"{nothing}-x")\n'
        'x = [fnd(c) for k, c in (("a", "four-e"),)]\n'
        'fnd("lit-d")\n'
        "fnd(other)\n"
    )
    found, unread = codes_named_in(tree)
    assert found == {
        "one-a",
        "two-b",
        "three-c",
        "lit-d",
        "title-dup",
        "text-dup",
        "four-e",
    }
    assert unread == ["f'{nothing}-x'", "other"]


# ---------------------------------------------------------------- the palette
HARD_COLOURS = re.compile(
    r"\[(?:bold |dim )*(?:red|green|yellow|blue|cyan|magenta)\b"
    r"|(?<!\w)\[(?:bold|dim)\]"
    r"""|style=["'](?:bold |dim )*(?:red|green|yellow|blue|cyan|magenta|bold|dim)\b"""
)


def forced(monkeypatch, **env):
    """A console that thinks it is a colour terminal, writing into a string."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return output.console(force_terminal=True, file=io.StringIO(), width=120)


def test_no_module_but_output_names_a_colour():
    src = Path(output.__file__).parent
    found = [
        f"{path.name}: {m[0]}"
        for path in sorted(src.glob("*.py"))
        if path.name != "output.py"
        for m in HARD_COLOURS.finditer(path.read_text(encoding="utf-8"))
    ]
    assert not found, found
    assert HARD_COLOURS.search("[bold red]x[/]") and HARD_COLOURS.search('style="red"')
    assert HARD_COLOURS.search("[dim]x[/]") and not HARD_COLOURS.search("r[dim]")


def test_the_palette_is_defined_once_and_the_theme_carries_it():
    assert set(output.STYLE) >= {"error", "warning", "info", "good", "bad", "unsure"}
    assert set(output.STYLE) >= {"muted", "head", "strong", "google", "bing"}
    assert set(output.STYLE) >= {"apply", "dry"}
    assert all(output.THEME.styles[k] == Style.parse(v) for k, v in output.STYLE.items())
    for k in set(output.STYLE) & set(DEFAULT_STYLES):  # Rich's own "strong" is bold too
        assert DEFAULT_STYLES[k] == Style.parse(output.STYLE[k]), k
    assert not hasattr(output, "SEV")


def test_a_palette_name_renders_with_colour_on_a_terminal(monkeypatch):
    con = forced(monkeypatch)
    con.print("[error]x[/] [good]y[/] [muted]z[/]")
    text = con.file.getvalue()
    assert "\x1b[31mx" in text and "\x1b[32my" in text and "\x1b[2mz" in text


def test_no_color_prints_no_escape_at_all(monkeypatch):
    con = forced(monkeypatch, NO_COLOR="1")
    con.print("[error]x[/] [strong]y[/] [apply]z[/]")
    assert con.file.getvalue() == "x y z\n"


def test_a_control_sequence_in_a_finding_is_removed_but_the_palette_stays(monkeypatch):
    con = forced(monkeypatch)
    f = output.fnd(
        "page-status",
        "error",
        "Google",
        "a.dev/p\x1b[2J",
        "bad \x1b]0;PWNED\x07 finding",
        "do \x1b[31mthis",
    )
    con.print(output.findings_table([f]))
    text = con.file.getvalue()
    assert "\x1b[2J" not in text and "PWNED" in text and "\x07" not in text
    assert "\x1b[31m" in text.replace(
        "\x1b[31mthis", ""
    )  # the severity label, not the remote text
    assert "\x1b[35m" in text  # the Google source cell


def test_issues_piped_has_no_escape_and_json_parses(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1}
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": page}},
        {"a.dev": [("page-status", "error", "a.dev/x\x1b[2J")]},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 1 and "a.dev/x" in out and "\x1b" not in out
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    assert json.loads(out)["counts"]["error"] == 1 and "\x1b" not in out


# ---------------------------------------------------------------- plain text, extra keys, root causes
@pytest.mark.parametrize(
    "text, want",
    [
        ("Excluded by ‘noindex’ tag", "Excluded by 'noindex' tag"),
        ("Discovered – currently not indexed", "Discovered - currently not indexed"),
        ("a — b − c", "a - b - c"),
        ("“quoted” ‚still‛", "\"quoted\" 'still'"),
        ("﻿Reason  with   spaces\n", "Reason with spaces"),
        ("already plain", "already plain"),
        (None, ""),
    ],
)
def test_plain_makes_ascii_punctuation_and_collapses_white_space(text, want):
    assert output.plain(text) == want


def test_plain_reads_the_real_export():
    lines = (
        Path(__file__).parent / "fixtures" / "gsc" / "export" / "Critical issues.csv"
    ).read_text(encoding="utf-8")
    assert "‘" in lines and "–" in lines
    got = output.plain(lines)
    assert (
        "Excluded by 'noindex' tag" in got
        and "Discovered - currently not indexed" in got
    )
    assert got.isascii()


def test_fnd_without_extra_keys_has_the_six_keys_and_with_them_more():
    f = output.fnd("shell", "warning", "Page", "a.dev/x", "text", "act")
    assert list(f) == ["code", "severity", "source", "where", "finding", "action"]
    g = output.fnd(
        "shell", "warning", "Page", "a.dev/x", "text", "act", detail="d", count=2
    )
    assert list(g)[:6] == list(f) and g["detail"] == "d" and g["count"] == 2


def test_the_root_cause_codes_are_registered_and_the_absorbed_codes_exist():
    for code in (
        "google-sitemap-unsubmitted",
        "app-shell",
        "google-query-duplicates",
        "google-host-untracked",
        "google-urls-not-indexed",
        "google-indexed-problem",
    ):
        assert code in output.CODES, code
    assert set(output.ABSORBS) <= set(output.CODES)
    assert all(c in output.CODES for codes in output.ABSORBS.values() for c in codes)
    assert set(output.STATE_CODES) <= set(output.CODES)
    assert "google-not-indexed" in output.ABSORBS["google-sitemap-unsubmitted"]


def root(code, where, members):
    return output.fnd(code, "error", "Google", where, "root", "act", members=members)


def test_absorb_marks_the_members_of_a_root_and_drops_members():
    sm = "shop.example.dev/sitemap.xml"
    fs = [
        root(
            "google-sitemap-unsubmitted",
            sm,
            ["shop.example.dev/", "shop.example.dev/about/"],
        ),
        output.fnd(
            "google-not-indexed", "warning", "Google", "shop.example.dev/", "x", "y"
        ),
        output.fnd(
            "google-not-indexed",
            "warning",
            "Google",
            "shop.example.dev/about/",
            "x",
            "y",
        ),
        output.fnd(
            "google-not-indexed",
            "warning",
            "Google",
            "shop.example.dev/rules/",
            "x",
            "y",
        ),
        output.fnd("title-length", "info", "Page", "shop.example.dev/", "x", "y"),
    ]
    out = output.absorb(fs)
    assert out is fs and len(fs) == 5  # nothing is removed
    assert [f.get("under") for f in fs] == [
        None,
        f"google-sitemap-unsubmitted {sm}",
        f"google-sitemap-unsubmitted {sm}",
        None,  # not a member
        None,  # a member's place, but not a code the root explains
    ]
    assert all("members" not in f for f in fs)


def test_absorb_lets_the_first_root_that_names_a_finding_win():
    fs = [
        root("app-shell", "a.dev: Title", ["a.dev/t/X"]),
        root("google-query-duplicates", "a.dev: ?budget=", ["a.dev/t/X", "a.dev/t/Y"]),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/t/X", "x", "y"),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/t/Y", "x", "y"),
        output.fnd("shell", "warning", "Page", "a.dev/t/Y", "x", "y"),
    ]
    output.absorb(fs)
    assert [f.get("under") for f in fs[2:]] == [
        "app-shell a.dev: Title",
        "google-query-duplicates a.dev: ?budget=",
        None,  # shell is not absorbed by a query duplicate
    ]


def test_a_root_with_no_members_and_a_finding_with_no_root_are_left_alone():
    fs = [
        output.fnd(
            "google-host-untracked", "warning", "Google", "wiki.example.dev", "x", "y"
        ),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/x", "x", "y"),
    ]
    assert output.absorb(fs) == fs and not any("under" in f for f in fs)
