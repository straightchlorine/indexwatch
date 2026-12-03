"""List sync: planning speed, file format kept on write, URL identity, failed writes."""

import argparse
import json
import os
import pathlib
import stat

import pytest
from helpers import fake_net, run_list_sync, sev

from indexwatch import config, engines, output, submit, url_list, web

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_plan_is_linear_for_stale_lines_and_adds(monkeypatch):
    n = 4000
    lines = [f"https://a.dev/stale{i}" for i in range(n)]
    sitemap = [f"https://b.dev/p{i}" for i in range(n)]
    keys = []
    real = url_list.list_key
    monkeypatch.setattr(url_list, "list_key", lambda u: keys.append(u) or real(u))

    p = plan(lines, sitemap)
    assert len(keys) <= 6 * n  # a pass over each list, not a pass per line
    assert len(p["add"]) == n and len(p["stale"]) == n
    assert p["lines"][:n] == lines


def test_sync_keeps_crlf_bom_and_odd_notes(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    old = b"\xef\xbb\xbfhttps://a.dev/1 note\xc2\x85y\x0cz\r\nhttps://a.dev/2\r\n"
    f.write_bytes(old)
    sm = ["https://a.dev/1", "https://a.dev/2", "https://a.dev/3"]

    assert run_list_sync(monkeypatch, f, sm, apply=True) == 0
    assert f.read_bytes() == old + b"https://a.dev/3\r\n"
    assert (tmp_path / "l.txt.bak").read_bytes() == old


def test_sync_keeps_lf_files_without_bom(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_bytes(b"https://a.dev/1\n")

    assert (
        run_list_sync(monkeypatch, f, ["https://a.dev/1", "https://a.dev/2"], apply=True)
        == 0
    )
    assert f.read_bytes() == b"https://a.dev/1\nhttps://a.dev/2\n"


@pytest.mark.parametrize(
    ("line", "sitemap_url"),
    [
        ("https://example.com/a", "https://Example.com/a"),
        ("https://e.com/%7efoo", "https://e.com/%7Efoo"),
        ("HTTPS://e.com/a", "https://e.com/a"),
    ],
)
def test_plan_matches_urls_that_differ_in_case_only(line, sitemap_url):
    p = plan([line], [sitemap_url])
    assert p["add"] == [] and p["stale"] == [] and p["lines"] == [line]


def test_plan_removes_case_variant_duplicates_but_keeps_original_text():
    p = plan(["https://E.com/a note", "https://e.com/a"], [])
    assert [r["reason"] for r in p["remove"]] == ["duplicate"]
    assert p["lines"] == ["https://E.com/a note"]


def test_failed_write_removes_tmp_and_keeps_bak_of_old_list(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("https://a.dev/1\n")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        run_list_sync(monkeypatch, f, ["https://a.dev/1", "https://a.dev/2"], apply=True)

    assert not list(tmp_path.glob("*.tmp"))
    assert f.read_text() == "https://a.dev/1\n"


def test_failed_tmp_write_leaves_existing_bak_alone(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("https://a.dev/1\n")
    (tmp_path / "l.txt.bak").write_text("older")

    def boom(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(pathlib.Path, "write_bytes", boom)
    with pytest.raises(OSError):
        run_list_sync(monkeypatch, f, ["https://a.dev/1", "https://a.dev/2"], apply=True)

    assert (tmp_path / "l.txt.bak").read_text() == "older"


def test_a_line_with_an_empty_fragment_is_a_fragment():
    p = plan(["https://a.dev/p#", "https://a.dev/p"], ["https://a.dev/p"])
    assert p["remove"] == [{"line": "https://a.dev/p#", "reason": "fragment"}]
    assert p["lines"] == ["https://a.dev/p"] and p["add"] == [] and p["stale"] == []


def test_plan_add_and_position():
    p = plan(
        ["https://a.dev/1", "https://b.dev/1", "https://a.dev/2"],
        ["https://a.dev/1", "https://a.dev/3", "https://b.dev/1", "https://c.dev/1"],
    )
    assert p["add"] == ["https://a.dev/3", "https://c.dev/1"]

    assert p["lines"] == [
        "https://a.dev/1",
        "https://b.dev/1",
        "https://a.dev/2",
        "https://a.dev/3",
        "https://c.dev/1",
    ]  # after the last a.dev line, new host at the end
    assert p["remove"] == [] and p["stale"] == ["https://a.dev/2"]


def test_plan_root_forms_are_equal():
    for have, sm in (
        ("https://x.dev/", "https://x.dev"),
        ("https://x.dev", "https://x.dev/"),
    ):
        p = plan([have], [sm])
        assert p == {"add": [], "remove": [], "stale": [], "lines": [have]}

    p = plan(["https://x.dev/", "https://x.dev"], ["https://x.dev/"])
    assert (
        p["remove"] == [{"line": "https://x.dev", "reason": "duplicate"}]
        and p["add"] == []
    )

    p = plan(["https://a.dev/en"], ["https://a.dev/en/"])
    assert p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]


def test_plan_annotated_line():
    line = "https://a.dev/1 <- from here"
    p = plan([line, "https://a.dev/old"], ["https://a.dev/1"])
    assert p["add"] == [] and p["remove"] == [] and p["stale"] == ["https://a.dev/old"]
    assert p["lines"] == [line, "https://a.dev/old"]


def test_plan_fragment_and_duplicate():
    p = plan(
        ["https://a.dev/1", "https://a.dev/#top", "https://a.dev/1"], ["https://a.dev/1"]
    )
    assert p["remove"] == [
        {"line": "https://a.dev/#top", "reason": "fragment"},
        {"line": "https://a.dev/1", "reason": "duplicate"},
    ]
    assert p["lines"] == ["https://a.dev/1"] and p["add"] == []


def test_plan_slash_variant_both_directions():
    # list has /en, sitemap has /en/: drop the list line, add the sitemap form
    p = plan(
        ["https://a.dev/en", "https://a.dev/z"], ["https://a.dev/en/", "https://a.dev/z"]
    )
    assert p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]
    assert p["lines"] == ["https://a.dev/z", "https://a.dev/en/"]

    # list has /en/, sitemap has /en: same the other way
    p = plan(["https://a.dev/en/"], ["https://a.dev/en"])
    assert p["remove"] == [
        {"line": "https://a.dev/en/", "reason": "slash variant"}
    ] and p["add"] == ["https://a.dev/en"]

    # both forms listed, the sitemap one is kept whichever comes first
    p = plan(["https://a.dev/en", "https://a.dev/en/"], ["https://a.dev/en/"])
    assert (
        p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]
        and p["add"] == []
    )

    p = plan(["https://a.dev/en/", "https://a.dev/en"], ["https://a.dev/en"])
    assert p["remove"] == [{"line": "https://a.dev/en/", "reason": "slash variant"}]

    # neither form in a sitemap: the first occurrence stays (and is stale)
    p = plan(["https://a.dev/q/", "https://a.dev/q"], [])
    assert p["remove"] == [{"line": "https://a.dev/q", "reason": "slash variant"}] and p[
        "stale"
    ] == ["https://a.dev/q/"]


def test_plan_stale_kept_and_layout_preserved():
    p = plan(
        ["# note", "https://a.dev/on-purpose", "", "https://a.dev/1"],
        ["https://a.dev/1"],
    )
    assert (
        p["stale"] == ["https://a.dev/on-purpose"]
        and p["remove"] == []
        and p["add"] == []
    )
    assert p["lines"] == ["# note", "https://a.dev/on-purpose", "", "https://a.dev/1"]


def test_plan_nothing_to_do():
    p = plan(
        ["https://a.dev/1", "https://a.dev/2"], ["https://a.dev/2", "https://a.dev/1"]
    )
    assert p == {
        "add": [],
        "remove": [],
        "stale": [],
        "lines": ["https://a.dev/1", "https://a.dev/2"],
    }


def test_list_sync_apply(cfg, monkeypatch, tmp_path, capsys):
    cfg("")
    f = tmp_path / "list.txt"
    old = "https://a.dev/1\nhttps://b.dev/#x\nhttps://a.dev/keep\n"
    f.write_text(old)
    sm = ["https://a.dev/1", "https://a.dev/2"]

    assert run_list_sync(monkeypatch, f, sm) == 1  # dry run with work to do
    assert f.read_text() == old and not (tmp_path / "list.txt.bak").exists()

    doc = json.loads(capsys.readouterr().out)
    assert (
        doc["command"] == "list sync"
        and doc["add"] == ["https://a.dev/2"]
        and doc["exit"] == 1
    )

    assert run_list_sync(monkeypatch, f, sm, apply=True) == 0
    assert (tmp_path / "list.txt.bak").read_text() == old
    assert (
        f.read_text() == "https://a.dev/1\nhttps://a.dev/keep\nhttps://a.dev/2\n"
    )  # fragment gone, stale kept, add after the last a.dev line
    capsys.readouterr()

    assert run_list_sync(monkeypatch, f, sm, apply=True) == 0  # no-op
    assert f.read_text() == "https://a.dev/1\nhttps://a.dev/keep\nhttps://a.dev/2\n"
    assert run_list_sync(monkeypatch, f, sm) == 0
    assert not list(tmp_path.glob("*.tmp"))


def list_sync_text(monkeypatch, capsys, f, sitemap, failed=(), apply=False):
    monkeypatch.setattr(submit, "sitemap_scan", lambda: (sitemap, list(failed)))
    a = argparse.Namespace(list=str(f), apply=apply, json=False, cmd="list", sub="sync")
    code = submit.cmd_list_sync(a)
    return code, capsys.readouterr().out


def test_list_sync_text_dry_run_lists_every_change_and_the_failed_sitemap(
    cfg, monkeypatch, tmp_path, capsys
):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text(
        "https://a.dev/1\nhttps://b.dev/#x\nhttps://a.dev/keep\nhttps://a.dev/1\n"
    )

    code, out = list_sync_text(
        monkeypatch,
        capsys,
        f,
        ["https://a.dev/1", "https://a.dev/2"],
        failed=["https://c.dev/s.xml"],
    )

    assert code == 3
    assert out == (
        f"DRY RUN nothing is written; add --apply - {f}\n"
        "\n"
        "ADD    https://a.dev/2\n"
        "REMOVE https://b.dev/#x  (fragment)\n"
        "REMOVE https://a.dev/1  (duplicate)\n"
        "STALE  https://a.dev/keep  (not in any sitemap; kept)\n"
        "\n"
        "1 to add, 2 to remove, 1 stale (never removed)\n"
        "could not fetch sitemap https://c.dev/s.xml: the add list may be incomplete\n"
    )


def test_list_sync_text_apply_says_where_the_old_list_went(
    cfg, monkeypatch, tmp_path, capsys
):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")

    code, out = list_sync_text(
        monkeypatch, capsys, f, ["https://a.dev/1", "https://a.dev/2"], apply=True
    )

    assert code == 0
    assert out == (
        f"APPLY - {f}\n"
        "\n"
        "ADD    https://a.dev/2\n"
        "\n"
        "1 to add, 0 to remove, 0 stale (never removed)\n"
        f"written, previous content in {f}.bak\n"
    )


def test_list_sync_text_apply_with_a_failed_sitemap_says_nothing_was_written(
    cfg, monkeypatch, tmp_path, capsys
):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")

    code, out = list_sync_text(
        monkeypatch,
        capsys,
        f,
        ["https://a.dev/2"],
        failed=["https://c.dev/s.xml"],
        apply=True,
    )

    assert code == 3
    assert out.endswith(
        "could not fetch sitemap https://c.dev/s.xml: the add list may be incomplete, nothing written\n"
    )
    assert "written, previous" not in out


def test_list_sync_failed_sitemap_exits_3_and_writes_nothing(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")

    assert (
        run_list_sync(
            monkeypatch, f, [], failed=["https://a.dev/sitemap.xml"], apply=True
        )
        == 3
    )
    assert (
        f.read_text() == "https://a.dev/1\n" and not (tmp_path / "list.txt.bak").exists()
    )


def test_list_findings(cfg, tmp_path):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text(
        "https://a.dev/1\nhttps://a.dev/#t\nhttps://a.dev/1\nhttps://a.dev/old\n"
    )
    got = url_list.list_findings(f, ["https://a.dev/1", "https://a.dev/2"], [])
    assert [(x["severity"], x["source"]) for x in got] == [("warning", "List")] * 2 + [
        ("info", "List")
    ] * 2

    assert [x["finding"] for x in got] == [
        "1 list line is a fragment URL",
        "1 list line is a duplicate or slash variant",
        "1 sitemap URL missing from the Bing list",
        "1 list line not in any sitemap",
    ]
    assert all("indexwatch list sync" in x["action"] for x in got)

    missing = url_list.list_findings(tmp_path / "nope.txt", [], [])
    assert sev(missing) == [("info", "Bing URL list not found")]


def test_list_sync_apply_through_symlink_keeps_link_and_mode(cfg, monkeypatch, tmp_path):
    cfg("")
    target = tmp_path / "real.txt"
    target.write_text("https://a.dev/1")  # no trailing newline
    os.chmod(target, 0o640)
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    assert (
        run_list_sync(
            monkeypatch, link, ["https://a.dev/1", "https://a.dev/2"], apply=True
        )
        == 0
    )
    assert link.is_symlink()
    assert target.read_text() == "https://a.dev/1\nhttps://a.dev/2\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert (tmp_path / "real.txt.bak").read_text() == "https://a.dev/1"


def test_read_list_missing_exits_2(cfg, tmp_path, capsys):
    cfg("")
    with pytest.raises(SystemExit) as e:
        url_list.read_list(tmp_path / "nope.txt")
    assert e.value.code == 2 and "nope.txt" in capsys.readouterr().err


def test_sitemap_scan_records_failed_sitemap_in_fails(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(engines, "all_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(web, "sitemaps_of", lambda s: ["https://a.dev/s.xml"])
    fake_net(monkeypatch, {})

    assert submit.sitemap_scan() == ([], ["https://a.dev/s.xml"])
    submit.sitemap_scan()
    assert output.FAILS == ["sitemap https://a.dev/s.xml: HTTP 404"]


def test_list_sync_failed_sitemap_with_plan_writes_nothing(
    cfg, monkeypatch, tmp_path, capsys
):
    cfg("")
    monkeypatch.setattr(
        engines, "all_sites", lambda: ["https://a.dev/", "https://b.dev/"]
    )
    monkeypatch.setattr(web, "sitemaps_of", lambda s: [s + "s.xml"])
    fake_net(
        monkeypatch,
        {"https://a.dev/s.xml": (200, {}, "<url><loc>https://a.dev/2</loc></url>")},
    )  # b.dev answers 404

    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")
    a = argparse.Namespace(list=str(f), apply=True, json=True, cmd="list", sub="sync")
    assert submit.cmd_list_sync(a) == 3

    doc = json.loads(capsys.readouterr().out)
    assert doc["add"] == ["https://a.dev/2"] and doc["written"] is False
    assert doc["errors"] == ["sitemap https://b.dev/s.xml: HTTP 404"]
    assert (
        f.read_text() == "https://a.dev/1\n" and not (tmp_path / "list.txt.bak").exists()
    )


def test_read_list_splits_note_and_skips_comments(cfg, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text(
        "# a comment\nhttps://a.dev/1 <- note\n\n   \n  # indented http://x\nhttp://a.dev/2\nftp://x\n"
    )
    assert url_list.read_list(f) == ["https://a.dev/1", "http://a.dev/2"]


def test_read_list_reads_lines_like_list_sync_does(cfg, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_bytes(
        b"https://a.dev/1 note\xc2\x85https://a.dev/not-a-line\nhttps://a.dev/2\r\n"
    )
    assert url_list.read_list(f) == ["https://a.dev/1", "https://a.dev/2"]


# ---- encodings
def test_bom_in_list_and_env_file(cfg, tmp_path, monkeypatch):
    f = tmp_path / "l.txt"
    f.write_bytes(b"\xef\xbb\xbfhttps://a.dev/1\nhttps://a.dev/2\n")
    cfg("")
    assert url_list.read_list(f) == ["https://a.dev/1", "https://a.dev/2"]

    e = tmp_path / "e.env"
    e.write_bytes(b"\xef\xbb\xbfBING_API_KEY=abc\n")
    cfg(f'env_file = "{e}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert config.bing_key() == "abc"


def test_list_sync_writes_utf8(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("https://a.dev/1 \u017c\n", encoding="utf-8")

    assert (
        run_list_sync(
            monkeypatch, f, ["https://a.dev/1", "https://a.dev/z\u017c"], apply=True
        )
        == 0
    )
    assert f.read_bytes() == "https://a.dev/1 \u017c\nhttps://a.dev/z\u017c\n".encode()


def test_plan_list_and_read_list_agree_on_urls(cfg, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("httpfoo\nhttps://a.dev/1\nhttp-note x\n")
    assert url_list.read_list(f) == ["https://a.dev/1"]

    p = plan(["httpfoo", "http-note x", "https://a.dev/1"], ["https://a.dev/1"])
    assert (
        p["remove"] == []
        and p["stale"] == []
        and p["lines"][:2] == ["httpfoo", "http-note x"]
    )


def plan(lines, sitemap):
    return url_list.plan_list(lines, sitemap)


def test_a_missing_list_says_how_to_create_it(cfg, monkeypatch, tmp_path, capsys):
    cfg("")
    with pytest.raises(SystemExit) as e:
        list_sync_text(monkeypatch, capsys, tmp_path / "nope.txt", [])

    err = capsys.readouterr().err
    assert e.value.code == 2 and f"No URL list at {tmp_path}/nope.txt." in err
    assert (
        "Create it with one URL per line, or point url_list in the config at it." in err
    )
