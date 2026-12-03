"""The output contract: redacting secrets, the console that does not wrap, and the registry of finding codes."""

import ast
import itertools
import re
from pathlib import Path

import pytest
from helpers import KEY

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
