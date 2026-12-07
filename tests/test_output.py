"""The output contract: redacting secrets, the console that does not wrap, and the registry of finding codes."""

import ast
import io
import itertools
import json
import re
import urllib.error
from pathlib import Path

import pytest
from helpers import KEY, T3, conf, put_snapshot, run_cli
from rich.console import Console
from rich.default_styles import DEFAULT_STYLES
from rich.style import Style

from indexwatch import audit, diagnosis, output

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


def test_msg_drops_escape_sequences_of_a_remote_reason():
    e = urllib.error.URLError("\x1b]0;X\x07bad")

    assert "\x1b" not in output.msg(e) and "\x07" not in output.msg(e)


def test_finish_prints_no_escape_from_a_failure_line(monkeypatch, capsys):
    monkeypatch.setattr(output, "FAILS", ["fetch a.dev: \x1b]0;X\x07boom"])
    code, out, err = run_cli(monkeypatch, capsys, "issues")

    assert code == 3 and "boom" in err
    assert "\x1b" not in err and "\x07" not in err


def test_stderr_console_does_not_wrap():
    assert output.err.soft_wrap is True


# The codes that hold a digit, each a tag name rather than a number. Codes are stored and matched across runs, so
# renaming one would cut the history of whoever has it.
NUMBERED = {"h1-count"}


def test_codes_are_kebab_case_slugs():
    assert all(
        re.fullmatch(r"[a-z]+(-[a-z]+)*", c) for c in set(output.CODES) - NUMBERED
    ), "a code is a kebab-case slug without numbers"
    assert NUMBERED <= set(output.CODES), (
        "drop a name from NUMBERED once its code is gone"
    )


def module_tables(tree):
    """{name: the literal bound to it at the top of the module}."""
    return {
        t.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
    }


def tuple_bindings(nodes, tables):
    """{name: the strings it takes at a position of a tuple}, from `a, b = "x", "y"` and from
    `for a, b in ROWS` or a comprehension over a literal or a table of the module."""
    bound = {}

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

    return bound


def codes_at(arg, bound):
    """The codes an argument of fnd() can take: a literal, a bound name, an f-string of those, or either branch
    of a conditional."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return {arg.value}
    if isinstance(arg, ast.Name):
        return bound.get(arg.id, set())

    if isinstance(arg, ast.IfExp):
        return codes_at(arg.body, bound) | codes_at(arg.orelse, bound)

    if isinstance(arg, ast.JoinedStr):
        parts = [
            codes_at(v.value if isinstance(v, ast.FormattedValue) else v, bound)
            for v in arg.values
        ]
        return {"".join(p) for p in itertools.product(*parts)} if all(parts) else set()

    return set()


def codes_named_in(tree):
    """(the finding codes the module names, the calls of fnd() whose code it could not read). A code is a literal,
    or a name or an f-string made of names that tuples bind to literals: `code, severity = "x", "info"`, or
    `for key, code in TABLE` with TABLE a literal of the module. Either branch of a conditional counts."""
    nodes = list(ast.walk(tree))
    bound = tuple_bindings(nodes, module_tables(tree))

    found, unread = set(), []
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", "")) == "fnd"
        ):
            codes = codes_at(node.args[0], bound)
            found |= codes
            if not codes:
                unread.append(ast.unparse(node.args[0]))

    return found, sorted(unread)


def test_every_code_the_source_names_is_registered():
    """Also the codes that are built in a variable: a renamed one must fail here, not only when a test runs it.
    Because every code is a registered literal, no code can carry site data."""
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
        'fnd("five-f" if sev else "six-g")\n'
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
        "five-f",
        "six-g",
    }

    assert unread == ["f'{nothing}-x'", "other"]


# ---------------------------------------------------------------- the palette
HARD_COLOURS = re.compile(
    r"\[(?:bold |dim )*(?:red|green|yellow|blue|cyan|magenta)\b"
    r"|(?<!\w)\[(?:bold|dim)\]"
    r"""|style=["'](?:bold |dim )*(?:red|green|yellow|blue|cyan|magenta|bold|dim)\b"""
    r"""|["'](?:bold |dim )*(?:red|green|yellow|blue|cyan|magenta)["']"""  # a colour in a string constant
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
    assert HARD_COLOURS.search(
        "f\"[{'green' if ok else 'yellow'}]x[/]\""
    )  # a colour chosen in an f-string
    assert not HARD_COLOURS.search('the "greenfield" and red tape')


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


def test_an_empty_no_color_is_no_request_for_plain_output(monkeypatch):
    con = forced(monkeypatch, NO_COLOR="")
    con.print("[error]x[/]")
    assert "\x1b[31mx" in con.file.getvalue()


def test_the_findings_table_names_a_severity_by_its_label(monkeypatch):
    con = forced(monkeypatch, NO_COLOR="1")
    fs = [
        output.fnd("page-status", s, "Page", f"a.dev/{s}", "text", "act")
        for s in ("error", "warning", "info")
    ]

    con.print(output.findings_table(fs))
    text = con.file.getvalue()
    assert "ERR " in text and "ERRO" not in text
    assert "WARN" in text and "INFO" in text


def test_with_a_site_the_table_drops_its_host_and_dims_a_closing_note(monkeypatch):
    con = forced(monkeypatch)
    fs = [
        output.fnd("page-status", "info", "Page", "a.dev", "home (a note)", "act"),
        output.fnd("page-status", "info", "Page", "a.dev/work", "text", "act"),
        output.fnd("page-status", "info", "Page", "b.dev/p", "text", "act"),
    ]

    con.print(output.findings_table(fs, site="a.dev"))
    text = con.file.getvalue()
    assert "| /work " in text and "| (site) " in text and "b.dev/p" in text
    assert "a.dev/" not in text
    assert (
        "\x1b[2m (a note)" in text and "\x1b[2mhome" not in text
    )  # only the note is dim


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
    assert code == 1 and "  /x" in out and "\x1b" not in out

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
        ("Reason  with   spaces\n", "Reason with spaces"),
        ("already plain", "already plain"),
        ("\ufeffwith a BOM", "with a BOM"),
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


UNKNOWN, CRAWLED = "URL is unknown to Google", "Crawled - currently not indexed"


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
            "google-not-indexed",
            "warning",
            "Google",
            "shop.example.dev/",
            UNKNOWN,
            "y",
        ),
        output.fnd(
            "google-not-indexed",
            "warning",
            "Google",
            "shop.example.dev/about/",
            UNKNOWN,
            "y",
        ),
        output.fnd(
            "google-not-indexed",
            "warning",
            "Google",
            "shop.example.dev/rules/",
            UNKNOWN,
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
        root("google-query-duplicates", "a.dev: ?size=", ["a.dev/t/X", "a.dev/t/Y"]),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/t/X", CRAWLED, "y"),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/t/Y", CRAWLED, "y"),
        output.fnd("shell", "warning", "Page", "a.dev/t/Y", "x", "y"),
    ]

    output.absorb(fs)
    assert [f.get("under") for f in fs[2:]] == [
        "app-shell a.dev: Title",
        "google-query-duplicates a.dev: ?size=",
        None,  # shell is not absorbed by a query duplicate
    ]


def test_the_states_a_root_explains_are_states_of_the_table():
    for explained in output.ABSORBS.values():
        for states in explained.values():
            assert set(states or ()) <= set(diagnosis.GOOGLE_STATES)


def test_absorb_takes_a_finding_of_a_listed_code_only_in_a_listed_state():
    root_ = root("google-sitemap-unsubmitted", "a.dev/s.xml", ["a.dev/x"] * 2)
    fs = [
        root_,
        output.fnd(
            "google-not-indexed", "error", "Google", "a.dev/x", "Not found (404)", "y"
        ),
    ]

    output.absorb(fs)
    assert "under" not in fs[1]  # the sitemap does not explain a 404

    fs = [
        root("google-sitemap-unsubmitted", "a.dev/s.xml", ["a.dev/x"]),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/x", UNKNOWN, "y"),
    ]
    output.absorb(fs)
    assert fs[1]["under"] == "google-sitemap-unsubmitted a.dev/s.xml"


def test_a_finding_under_a_root_that_is_gone_loses_its_under_and_one_under_a_root_that_is_there_keeps_it():
    there = root("app-shell", "a.dev: Title", [])
    kept = output.fnd(
        "shell", "warning", "Page", "a.dev/a", "x", "y", under="app-shell a.dev: Title"
    )
    gone = output.fnd(
        "shell", "warning", "Page", "a.dev/b", "x", "y", under="app-shell a.dev: Old"
    )

    output.absorb([there, kept, gone])
    assert kept["under"] == "app-shell a.dev: Title" and "under" not in gone


def test_members_on_a_code_that_is_no_root_are_dropped_without_error():
    f = output.fnd("shell", "warning", "Page", "a.dev/a", "x", "y", members=["a.dev/a"])
    assert output.absorb([f]) == [f] and "members" not in f and "under" not in f


@pytest.mark.parametrize(
    "previous, change, want",
    [
        (None, None, ""),
        (0, 3, "new"),
        (4, 0, "same"),
        (4, 2, "+2"),
        (4, -1, "-1"),
        (0, 0, "new"),
    ],
)
def test_the_trend_text_is_one_for_every_view(previous, change, want):
    assert output.trend(previous, change) == want


def test_a_root_with_no_members_and_a_finding_with_no_root_are_left_alone():
    fs = [
        output.fnd(
            "google-host-untracked", "warning", "Google", "wiki.example.dev", "x", "y"
        ),
        output.fnd("google-not-indexed", "warning", "Google", "a.dev/x", "x", "y"),
    ]

    assert output.absorb(fs) == fs and not any("under" in f for f in fs)


def test_a_wrapped_group_line_continues_under_its_text(monkeypatch):
    con = output.console(width=60, record=True)
    monkeypatch.setattr(output, "out", con)

    g = {
        "reason": "",
        "code": "title-length",
        "severity": "warning",
        "count": 1,
        "places": 1,
        "kind": "pages",
        "previous": None,
        "change": None,
        "since": None,
        "absorbs": 0,
        "pattern": "",
        "site": "a.dev",
        "link": "",
        "action": "word " * 30,
        "examples": [{"where": "a.dev/x", "detail": "detail " * 20}],
    }

    output.show_group(g, indent="  ")
    lines = con.export_text().splitlines()
    assert len(lines) > 4 and all(len(x) <= 60 for x in lines)
    fix = next(i for i, x in enumerate(lines) if "fix:" in x)
    hang = lines[fix].index("word")
    assert hang > 0 and lines[fix + 1].startswith(" " * hang + "word")

    detail = next(i for i, x in enumerate(lines) if "/x" in x)
    assert lines[detail + 1].startswith("      detail")  # 2 columns in from the item
    assert [x for x in lines if x != x.rstrip()] == []


def test_the_first_column_of_a_table_never_wraps_at_the_piped_width():
    cols = (
        "site",
        "pages",
        "Google indexed",
        "Bing known",
        "Google impr",
        "Google clicks",
        "Bing impr",
        "Bing clicks",
        "err",
        "warn",
        "info",
    )

    t = output.table(*cols, right=cols[1:2] + cols[4:])
    name = "docs.watchdog.example.dev-long"
    t.add_row(name, "12", "10/12", "9/12", "1234", "56", "789", "12", "0", "1", "2")

    con = Console(width=150, record=True)
    con.print(t)
    assert any(x.startswith(f"| {name} ") for x in con.export_text().splitlines())


def test_pace_says_nothing_before_the_first_item_then_rounds_up(monkeypatch):
    monkeypatch.setattr(output.time, "monotonic", lambda: 100.0)
    assert output.pace(100.0, 0, 50) == ""
    assert output.pace(40.0, 10, 20) == " (about 1 min left)"  # 6 s each, 60 s left
    assert output.pace(0.0, 10, 20) == " (about 2 min left)"  # 10 s each, 100 s left
    assert output.time_left(5) == "less than a minute left"


# ---------------------------------------------------------------- live progress, tags and site rules
@pytest.fixture
def terminal(monkeypatch, request):
    """A colour console swapped in for output.err, and its buffer: a real terminal, or with param False the
    colour-forcing pipe that FORCE_COLOR makes."""
    tty = getattr(request, "param", True)
    buf = io.StringIO()
    c = Console(
        file=buf, force_terminal=True, width=60, color_system="standard", soft_wrap=True
    )
    monkeypatch.setattr(output, "err", c)
    monkeypatch.setattr(output.sys.stderr, "isatty", lambda: tty, raising=False)

    return buf


def test_live_progress_status_and_the_status_line_are_given_back(terminal):
    assert output.STATUS is None

    with output.live_progress("x"):
        assert output.STATUS is not None
        output.progress("a")
        with output.status("b") as st:
            st.update("c")
            assert output.STATUS is not None

    assert output.STATUS is None


def test_the_status_line_is_given_back_after_an_exception(terminal):
    with pytest.raises(ValueError):
        with output.live_progress("x"):
            raise ValueError

    assert output.STATUS is None


def test_status_alone_on_a_terminal_escapes_its_text(terminal):
    with output.status("[bold]b\x1b[2J") as st:
        st.update("[bold]c\x1b[2J")

    assert "\x1b[2J" not in terminal.getvalue()


def test_tag_is_the_engine_letter_in_its_brand_colour():
    assert output.tag("google", "indexed") == "[bold #4285f4]G[/] indexed"
    assert output.tag("bing") == "[bold #00b294]B[/]"


def test_site_rule_with_a_host_wider_than_the_console_falls_back_to_the_whole_host(
    monkeypatch,
):
    buf = io.StringIO()
    monkeypatch.setattr(output, "out", Console(file=buf, width=80))
    host = "a" * 100 + ".example.dev"

    output.out.print(output.site_rule(host))

    assert "".join(buf.getvalue().split()) == host


@pytest.mark.parametrize("terminal", [False], indirect=True, ids=["pipe"])
def test_force_color_on_a_pipe_gives_plain_progress_lines(terminal):
    with output.live_progress("start"):
        output.progress("a")
        with output.status("b") as st:
            st.update("c")

    text = terminal.getvalue()
    assert "\r" not in text and "\x1b" not in text
    assert text.split("\n")[:3] == ["start", "a", "b"]
    assert output.STATUS is None


def test_short_decodes_percent_escapes_and_keeps_markup_safe():
    assert (
        output.short("https://a.dev/t/Avengers%3A_Doomsday")
        == "a.dev/t/Avengers:_Doomsday"
    )
    assert output.short("https://a.dev/%5Bb%5D") == r"a.dev/\[b]"
