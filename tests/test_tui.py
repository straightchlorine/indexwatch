"""The terminal UI, driven with Textual's Pilot on a small database built through the store functions."""

import contextlib
import json
import os
import queue
import re
import sqlite3
import subprocess
import sys
import webbrowser

import pytest
from helpers import indexed, run_cli
from rich.cells import cell_len
from rich.text import Text as RichText
from textual.widgets import DataTable

from indexwatch import cli, output, store, tui, tui_data

LINK = (
    "https://search.google.com/search-console/inspect?resource_id=sc-domain%3Aa.dev&id=x"
)
LONG = "/docs/" + "x" * 80 + "/index.html"
REAL_POPEN = subprocess.Popen
DATES = {1: "2026-11-01", 2: "2026-11-08", 3: "2026-11-14", 4: "2026-11-15"}


def page(**over):
    row = {
        "g_indexed": 1,
        "g_state": "Submitted and indexed",
        "g_crawled": "2026-11-05T10:00:00Z",
        "g_link": None,
        "g_checked": "2026-11-13",
        "b_known": 1,
        "b_seen": "2026-10-01",
        "b_crawled": "2026-11-06",
        "b_checked": "2026-11-13",
        "g_impressions": 5,
        "b_impressions": 1,
        "status": 200,
        "title": "T" * 55,
        "description": "d" * 120,
        "canonical": None,
        "h1": 1,
        "words": 400,
        "a_checked": "2026-11-14",
    }
    return {**row, **over}


def snapshot(conn, n, sites):
    """One finished snapshot: sites = {host: (pages {path: columns}, site data, findings)}."""
    when = DATES[n] + "T08:30:00Z"
    snap, _ = store.open_snapshot(conn, when)
    for host, (pages, data, finds) in sites.items():
        store.set_pages(conn, snap, host, {f"https://{host}{p}": None for p in pages})
        for p, values in pages.items():
            store.update_page(conn, snap, f"https://{host}{p}", **values)
        store.put_site(conn, snap, host, {"pages": len(pages), **data})
        store.replace_findings(conn, snap, host, finds)

    store.finish_snapshot(conn, snap, when)
    return snap


def find(code, severity, where, text="something"):
    source = "Google" if code.startswith("google") else "Page"
    return output.fnd(code, severity, source, where, text, "fix it")


DATA = {
    "google": {"traffic": {"through": "2026-11-12"}},
    "bing": {"through": {"traffic": "2026-11-13"}},
    "not_connected": [],
}


def make_db(folder, upto=3, bing=True):
    """Three snapshots of a.dev and b.dev (empty.dev joins in the third); returns the folder."""
    conn = store.open_db(folder)
    data = DATA if bing else {**DATA, "bing": {}, "not_connected": ["bing"]}

    off = (
        {}
        if bing
        else {
            "b_known": None,
            "b_seen": None,
            "b_crawled": None,
            "b_checked": None,
            "b_impressions": None,
        }
    )

    def pg(**values):  # a page row; with Bing not connected it has no Bing values
        return page(**{**values, **off})

    title = find("title-length", "warning", "a.dev/install/")
    a1 = {
        "/": pg(),
        "/a": pg(title="A", g_link=LINK),
        "/install/": pg(),
        "/old": pg(),
    }
    snapshot(conn, 1, {"a.dev": (a1, data, [title]), "b.dev": ({"/": pg()}, data, [])})

    a2 = {
        "/": pg(),
        "/a": pg(title="A page"),
        "/install/": pg(),
        LONG: pg(),
    }
    b2 = {"/": pg(), "/old": pg()}
    if upto > 1:
        snapshot(conn, 2, {"a.dev": (a2, data, [title]), "b.dev": (b2, data, [])})

    a3 = {
        "/": pg(g_impressions=50),
        "/a": pg(
            title="A page",
            g_indexed=0,
            g_state="Crawled - currently not indexed",
            g_impressions=3,
            b_impressions=1,
        ),
        "/install/": pg(g_impressions=20, g_link=LINK, b_impressions=4, b_known=0),
        "/new": page(
            g_indexed=None,
            g_state=None,
            g_crawled=None,
            g_checked=None,
            b_known=None,
            b_seen=None,
            b_crawled=None,
            b_checked=None,
            g_impressions=None,
            b_impressions=None,
            title=None,
            description=None,
        ),
        LONG: pg(),
    }

    f3 = [
        find(
            "google-not-indexed", "error", "a.dev/a", "Crawled - currently not indexed"
        ),
        find("title-length", "warning", "a.dev/new"),
        title,
    ]

    sites = {
        "a.dev": (a3, data, f3),
        "b.dev": (
            {"/": pg(g_impressions=7, b_impressions=2)},
            data,
            [find("lastmod-missing", "info", "b.dev")],
        ),
        "empty.dev": ({}, data, []),
    }

    if upto > 2:
        snapshot(conn, 3, sites)

    conn.close()
    return folder


@pytest.fixture
def db(cfg, tmp_path):
    folder = tmp_path / "data"
    cfg(f'data_dir = "{folder}"\n')
    return make_db(folder)


@pytest.fixture
def web(monkeypatch):
    """The URLs webbrowser.open was asked for."""
    urls = []
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: urls.append(url) or True)
    return urls


def shown(app, sel):
    return str(app.query_one(sel).render())


def plain(markup):
    """The text of a border title or subtitle, which Textual hands back as markup. Rich reads it: Textual 2.0's own
    parser knows no "\\[" escape, and the app sets a Rich Text that is never parsed."""
    return RichText.from_markup(markup or "").plain


def note(app):
    """The note of the selected row, or of an empty view: the subtitle of the frame."""
    return plain(app.query_one("#frame").border_subtitle)


def title(app):
    """The title in the top border of the frame, as drawn (the line of the last rounded corner on the screen)."""
    top = [x for x in screen_lines(app) if x.startswith("╭")][-1]
    return top.strip("╭╮─ ")


def crumbs(app):
    """The names on the chips of the crumbs line."""
    return re.findall(r"<([^<>]*)>", shown(app, "#crumbs"))


def titles(app):
    """The headers of the table."""
    return [c.label.plain for c in app.query_one("#table").columns.values()]


def rows(app):
    t = app.query_one("#table", DataTable)
    return [[c.plain for c in t.get_row_at(i)] for i in range(t.row_count)]


def keys(rs, i=0):
    return [r[i] for r in rs]


def cursor(app):
    return app.selected_row().key


async def settle(pilot, done):
    for _ in range(100):
        if done():
            return
        await pilot.pause(0.02)
    raise AssertionError("timed out")


def app_of(size=(120, 40)):
    return tui.IndexwatchApp(tui_data.load()), {"size": size}


def paths(app):
    return keys(rows(app))


def screen_lines(app):
    return [s.text for s in app.screen._compositor.render_strips()]


async def press(pilot, *names):
    await pilot.press(*names)
    await pilot.pause()


async def type_in(pilot, command, text):
    await press(pilot, command, *text)


async def type_filter(pilot, text):
    """Type into the filter and wait until the table is redrawn for it."""
    await press(pilot, "slash", *text)
    await settle(pilot, lambda: pilot.app.redraw is None)


# ---------------------------------------------------------------- the views
@pytest.mark.asyncio
async def test_sites_view_rows_and_header(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert titles(app) == [
            "SITE",
            "PAGES",
            "G INDEXED",
            "B KNOWN",
            "ERR/WARN",
            "G IMPR",
            "B IMPR",
            "CHANGES SINCE PREVIOUS",
        ]

        assert (
            rows(app)
            == [
                [
                    "a.dev",
                    "5",
                    "3/4+1?",
                    "3/4+1?",
                    "1/2",
                    "78",
                    "7",
                    "2 lost, 1 new, 1 other",  # the warning of the added /new rides on its added row
                ],
                ["b.dev", "1", "1/1", "1/1", "0/0", "7", "2", "2 other"],
                ["empty.dev", "0", "-", "-", "0/0", "-", "-", "new site"],
                [
                    "total",
                    "6",
                    "4/5+1?",
                    "4/5+1?",
                    "1/2",
                    "85",
                    "9",
                    "2 lost, 1 new, 3 other",
                ],
            ]
        )

        snapshot_line, taken, traffic, sites = shown(app, "#info").splitlines()
        assert re.fullmatch(r"Snapshot: +3 \(.+ ago\)", snapshot_line.strip())
        assert re.fullmatch(r"Taken: +2026-11-14 08:30 UTC", taken.strip())
        assert re.fullmatch(r"Traffic: +G 2026-11-12 +B 2026-11-13", traffic.strip())
        assert re.fullmatch(r"Sites: +3 tracked", sites.strip())

        assert "<enter> open" in shown(app, "#hints")
        assert crumbs(app) == ["sites"] and title(app) == "Sites[3]"
        assert "indexwatch" in shown(app, "#logo")


@pytest.mark.asyncio
async def test_pages_sort_filter_and_page_history(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")  # a.dev
        assert crumbs(app) == ["sites", "a.dev"]

        assert rows(app)[0] == [
            "/",
            "indexed",
            "2026-11-05",
            "known",
            "2026-11-06",
            "50",
            "0",
            "",
        ]
        assert paths(app)[:2] == ["/", "/a"] and paths(app)[3:] == ["/install/", "/new"]

        by_url = lambda: [r[0][:3] for r in rows(app)]  # noqa: E731
        await press(pilot, "G")  # not indexed first, then not checked, then indexed
        assert paths(app)[:2] == ["/a", "/new"] and paths(app)[2] == "/"
        await press(pilot, "B")  # unknown to Bing first
        assert paths(app)[:2] == ["/install/", "/new"]
        await press(pilot, "I")  # most impressions first
        assert paths(app)[0] == "/" and paths(app)[-1] == "/new"
        await press(pilot, "I")  # the same key again reverses
        assert paths(app)[0] == "/new" and paths(app)[-1] == "/"

        await press(pilot, "U")
        assert by_url() == ["/", "/a", "/do", "/in", "/ne"]
        await press(pilot, "U")
        assert by_url() == ["/ne", "/in", "/do", "/a", "/"]
        await press(pilot, "U")

        # the filter reads the visible text of the row, in any case, as you type
        await type_filter(pilot, "CRAWLED")
        assert paths(app) == ["/a"]
        await press(pilot, "enter")  # keeps it
        assert (
            paths(app) == ["/a"] and app.top["filter"] == "CRAWLED" and app.mode is None
        )
        await press(pilot, "escape")  # clears it
        assert len(paths(app)) == 5 and app.top["filter"] == ""

        await press(pilot, *["down"] * paths(app).index("/a"))
        await type_filter(pilot, "zzz")
        assert paths(app) == [] and "nothing matches the filter 'zzz'" in note(app)

        await press(pilot, "escape")  # closes the line and clears the filter
        assert len(paths(app)) == 5 and not app.query_one("#line").display

        # into a page
        assert cursor(app) == "https://a.dev/a"  # the cursor stayed on the row
        await press(pilot, "enter")
        assert crumbs(app) == ["sites", "a.dev", "/a"]

        body = shown(app, "#body")
        assert "state         not indexed: Crawled - currently not indexed" in body
        assert "known since   2026-10-01" in body and "canonical     none" in body
        assert (
            "title         6 characters" in body
            and "h1            1 on the page" in body
        )
        assert "error   google-not-indexed  Crawled - currently not indexed" in body
        assert body.index("History") < body.index("first seen")

        assert tui_data.history("https://a.dev/a") == [
            (
                "2026-11-14 08:30",
                "Google lost (crawled); new finding error google-not-indexed",
            ),
            ("2026-11-08 08:30", "title A -> A page"),
            ("2026-11-01 08:30", "first seen"),
        ]

        await press(pilot, "escape")
        assert crumbs(app) == ["sites", "a.dev"]
        assert cursor(app) == "https://a.dev/a"  # where you were
        await press(pilot, "escape")
        assert crumbs(app) == ["sites"]
        assert paths(app)[0] == "a.dev"


@pytest.mark.asyncio
async def test_page_view_says_not_checked_and_not_connected(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(
            pilot, "enter", "down", "down", "down", "down", "enter"
        )  # a.dev /new

        body = shown(app, "#body")
        assert "state         not checked" in body
        assert (
            "last crawl    not checked" in body and "known         not checked" in body
        )
        assert "we checked    not checked" in body
        assert "no, Bing" not in body and "state         no," not in body
        assert "title         none" in body and "HTTP status   200" in body
        assert "title-length" in body

        assert tui_data.history("https://a.dev/new") == [
            ("2026-11-14 08:30", "first seen")
        ]
        assert tui_data.history("https://b.dev/old")[0] == (
            "2026-11-14 08:30",
            "removed from the sitemap",
        )


@pytest.mark.asyncio
async def test_changes_view_and_enter(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")

        assert crumbs(app) == ["sites", "changes (snapshot 2 to 3)"]
        shown_rows = rows(app)
        assert shown_rows[:-1] == [
            ["Google lost", "a.dev", "/a", "(crawled)"],
            ["Bing lost", "a.dev", "/install/", ""],
            ["removed", "b.dev", "/old", ""],
            ["new finding", "a.dev", "a.dev/a", "error google-not-indexed"],
            # the warning of /new joined with the page: it is on the added row, no new finding of its own
            ["new finding", "b.dev", "b.dev", "info lastmod-missing"],
        ]
        kind, host, path, note = shown_rows[-1]
        assert (kind, host, path) == ("added", "a.dev", "/new")
        assert note.startswith("Google not checked, Bing not checked  (WARN: tit")

        await press(pilot, "down", "down", "enter")  # a page that is gone
        assert crumbs(app)[:2] == ["sites", "changes (snapshot 2 to 3)"]
        assert "not a page of the latest snapshot" in shown(app, "#msg")

        await press(pilot, "up", "up", "enter")
        assert crumbs(app) == ["sites", "changes (snapshot 2 to 3)", "/a"]
        await press(pilot, "escape")
        assert crumbs(app)[:2] == ["sites", "changes (snapshot 2 to 3)"]

        await type_in(pilot, "colon", "sites")
        await press(pilot, "enter")
        assert crumbs(app) == ["sites"]


@pytest.mark.asyncio
async def test_issues_view_and_enter(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")

        assert rows(app) == [  # the groups, closed
            ["+", "ERR", "a.dev", "Crawled - currently not indexed: /a", "1", "new"],
            [
                "+",
                "WARN",
                "a.dev",
                "title outside 50-60 characters: /install/",
                "1",
                "same",
            ],
            [
                "+",
                "WARN",
                "a.dev",
                "title outside 50-60 characters: /new",
                "1",
                "new",
            ],
            ["+", "INFO", "b.dev", "no lastmod", "1", "new"],
        ]

        assert "fix it" in note(app)  # the group's action
        await press(pilot, "enter")  # open the first group
        assert [r[0] for r in rows(app)] == ["-", "", "+", "+", "+"]
        assert rows(app)[1][3] == "  /a  Crawled - currently not indexed"

        await press(pilot, "down", "enter")
        assert crumbs(app) == ["sites", "issues", "/a"]

        await press(pilot, "escape", "up", "enter")  # close the group again
        assert [r[0] for r in rows(app)] == ["+"] * 4

        await press(pilot, "down", "down", "down", "enter", "down", "enter")
        assert "not a page of the latest snapshot" in shown(
            app, "#msg"
        )  # the site b.dev
        assert crumbs(app) == ["sites", "issues"]


@pytest.mark.asyncio
async def test_command_line_and_help(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "nope")
        await press(pilot, "enter")
        assert "unknown command 'nope'" in shown(app, "#msg")

        await press(pilot, "colon", "escape")  # Esc closes the command line first
        assert app.mode is None and not app.query_one("#line").display

        await press(pilot, "question_mark")
        assert isinstance(app.screen, tui.HelpScreen)
        help_text = str(app.screen.query_one("Static").render())
        assert (
            "<enter>" in help_text
            and "Columns" in help_text
            and "not connected" in help_text
        )

        await press(pilot, "slash")  # nothing behind the help reacts
        assert app.mode is None
        await press(pilot, "escape")
        assert not isinstance(app.screen, tui.HelpScreen)

        exits = []
        app.exit = lambda *a, **k: exits.append(1)
        await type_in(pilot, "colon", "quit")
        await press(pilot, "enter")
        assert exits == [1]
        await press(pilot, "q")
        assert exits == [1, 1]


# ---------------------------------------------------------------- the browser
@pytest.mark.asyncio
async def test_o_g_and_b_open_the_browser(db, web):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")  # the site's home page
        assert web == ["https://a.dev/"]
        await press(pilot, "g")  # no page selected
        assert web == ["https://a.dev/"] and "select a page first" in shown(app, "#msg")

        await press(pilot, "b")
        assert web[-1] == "https://www.bing.com/webmasters"
        await press(pilot, "enter", "down", "o")  # /a
        assert web[-1] == "https://a.dev/a"

        await press(pilot, "g")  # /a has no stored link
        assert len(web) == 3 and "no Google link is stored for this page" in shown(
            app, "#msg"
        )

        await press(pilot, "down", "down", "g")  # /install/
        assert web[-1] == LINK
        await press(pilot, "enter", "o")  # from the page itself
        assert web[-1] == "https://a.dev/install/"
        await press(pilot, "g")
        assert web[-1] == LINK and len(web) == 6


# ---------------------------------------------------------------- sync
class FakeProc:
    """subprocess.Popen without a process: stderr lines come from a queue until finish()."""

    made: list = []

    def __init__(self, args, **kw):
        self.args, self.kw = args, kw
        self.lines = queue.Queue()
        self.stderr = iter(self.lines.get, None)
        self.returncode = None
        self.terminated = False
        FakeProc.made.append(self)

    def finish(self, code, doc=None):
        if doc is not None:
            self.kw["stdout"].write(json.dumps(doc))
        self.returncode = code
        self.lines.put(None)

    def poll(self):
        return self.returncode

    def wait(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.finish(-15)


@pytest.fixture
def procs(monkeypatch):
    FakeProc.made = []
    monkeypatch.setattr(subprocess, "Popen", FakeProc)
    yield FakeProc.made
    for (
        proc
    ) in FakeProc.made:  # a thread waiting for stderr would keep pytest from exiting
        if proc.returncode is None:
            proc.finish(0)


@pytest.mark.asyncio
async def test_r_runs_one_sync_shows_progress_and_reloads(db, procs, tmp_path):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        (proc,) = procs
        assert "-P" in proc.args[:3] and proc.args[-2:] == ["sync", "--json"]
        assert proc.kw["stdin"] == subprocess.DEVNULL

        await press(pilot, "r")  # one at a time
        assert len(procs) == 1 and "already running" in shown(app, "#msg")

        proc.lines.put("Google: 10 pages\n")
        await settle(pilot, lambda: "Google: 10 pages" in shown(app, "#logo"))
        assert shown(app, "#logo").splitlines()[4].strip() == "Google: 10 pages"

        conn = store.open_db(tmp_path / "data")  # what the child would have written
        snapshot(conn, 4, {"a.dev": ({"/": page()}, DATA, [])})
        conn.close()

        proc.finish(1, {"changes": {"counts": {"total": 3}}})
        await settle(pilot, lambda: app.proc is None)
        await settle(pilot, lambda: "2026-11-15" in shown(app, "#info"))
        assert "sync finished: 3 changes" in shown(app, "#msg")
        assert shown(app, "#logo").splitlines()[4].strip() == "sync finished"
        assert keys(rows(app)) == ["a.dev", "total"]

        await press(pilot, "r")  # and a new one may start
        assert len(procs) == 2


@pytest.mark.asyncio
async def test_a_failed_sync_says_the_code_and_the_first_error(db, procs):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        procs[0].finish(3, {"errors": ["Bing: GetUrlInfo failed", "second"]})
        await settle(pilot, lambda: app.proc is None)
        await pilot.pause()
        assert "sync failed (exit 3): Bing: GetUrlInfo failed" in shown(app, "#msg")


@pytest.mark.asyncio
async def test_quitting_terminates_the_sync(db, procs):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        await press(pilot, "q")
    assert procs[0].terminated


# ---------------------------------------------------------------- odd states
@pytest.mark.asyncio
async def test_one_snapshot_only(cfg, tmp_path):
    cfg(f'data_dir = "{make_db(tmp_path / "data", upto=1)}"\n')
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert rows(app)[0][-1] == "" and rows(app)[-1][-1] == ""  # no changes column
        assert "only one snapshot so far" in note(app)

        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")
        assert rows(
            app
        ) == [] and "only one snapshot so far: nothing to compare" in note(app)

        await press(pilot, "escape")
        await press(pilot, "enter")
        assert app.top["kind"] == "pages" and all(r[-1] == "" for r in rows(app))


@pytest.mark.asyncio
async def test_an_engine_that_is_not_connected(cfg, tmp_path):
    cfg(f'data_dir = "{make_db(tmp_path / "data", bing=False)}"\n')
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert "B KNOWN" not in titles(app) and "B IMPR" not in titles(app)
        site = rows(app)[0]
        assert site[2] == "3/4+1?"
        assert re.search(r"Bing: +not connected", shown(app, "#info"))

        await press(pilot, "enter")
        assert "BING" not in titles(app) and "GOOGLE" in titles(app)

        await press(pilot, "enter")
        assert "state         not connected" in shown(app, "#body")


@pytest.mark.asyncio
async def test_the_interrupted_sync_is_in_the_header(db, tmp_path):
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-15T09:00:00Z')")
    conn.commit()
    conn.close()

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert re.search(
            r"Sync: +interrupted \(snapshot 4\), press r", shown(app, "#info")
        )


@pytest.mark.asyncio
async def test_a_sync_running_elsewhere_is_not_called_interrupted(db, tmp_path):
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-15T09:00:00Z')")
    conn.commit()
    conn.close()

    held = store.lock_sync(tmp_path / "data")
    try:
        app, kw = app_of()
        async with app.run_test(**kw) as pilot:
            await pilot.pause()
            info = shown(app, "#info")
            assert re.search(r"Sync: +running \(snapshot 4\)", info)
            assert "interrupted" not in info
    finally:
        held.close()


@pytest.mark.asyncio
async def test_a_site_with_no_pages_and_a_long_url_at_80_columns(db):
    app, kw = app_of((80, 24))
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert titles(app) == [
            "SITE",
            "PAGES",
            "G INDEXED",
            "B KNOWN",
            "ERR/WARN",
            "CHANGES",
        ]
        assert max(len(x) for x in screen_lines(app)) <= 80

        await press(pilot, "down", "down", "enter")  # empty.dev
        assert rows(app) == [] and "this site has no pages" in note(app)

        await press(pilot, "escape", "up", "up", "enter")  # a.dev
        assert titles(app) == [
            "PATH ↑",
            "GOOGLE",
            "BING",
            "G IMPR",
            "FINDS",
            "CHANGED",
        ]

        long = rows(app)[2][0]
        assert long.startswith("/docs/") and long.endswith("ndex.html") and "..." in long
        assert max(len(x) for x in screen_lines(app)) <= 80

        await press(pilot, "down", "down")
        assert LONG in note(app)  # the full URL, for the selected row
        assert note(app).startswith("https://a.dev" + LONG[:20])


# ---------------------------------------------------------------- starting it
def test_ui_and_no_arguments_with_no_snapshot(cfg, tmp_path, monkeypatch, capsys):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    for argv in (("ui",), ()):
        code, out, _ = run_cli(monkeypatch, capsys, *argv)
        assert code == 0 and "indexwatch has no snapshot yet. Four steps" in out

    monkeypatch.setattr(
        cli, "has_terminal", lambda: True
    )  # a terminal changes nothing here
    code, out, _ = run_cli(monkeypatch, capsys)
    assert code == 0 and "has no snapshot yet" in out

    code, out, _ = run_cli(monkeypatch, capsys, "ui")
    assert code == 0 and "has no snapshot yet" in out


def test_no_arguments_with_no_terminal_prints_status(db, monkeypatch, capsys):
    code, out, _ = run_cli(monkeypatch, capsys)
    assert code == 0 and out.startswith("Snapshot 3, 2026-11-14 08:30 UTC")
    assert "a.dev" in out
    code, out, err = run_cli(monkeypatch, capsys, "ui")
    assert code == 2 and "needs a terminal" in err


def test_no_arguments_on_a_terminal_starts_the_ui(db, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(cli, "has_terminal", lambda: True)
    monkeypatch.setattr(tui, "run", lambda: started.append(1) or 0)

    assert run_cli(monkeypatch, capsys)[0] == 0
    assert run_cli(monkeypatch, capsys, "ui")[0] == 0
    assert started == [1, 1]

    code, out, _ = run_cli(monkeypatch, capsys, "--json")  # --json asks for the document
    assert code == 0 and json.loads(out)["command"] == "status" and started == [1, 1]


def test_other_commands_do_not_import_textual(db, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\n')

    code = (
        "import sys\n"
        "from indexwatch import cli\n"
        "assert 'textual' not in sys.modules, 'import'\n"
        "for argv in (['status'], [], ['issues'], ['changes']):\n"
        "    sys.argv = ['indexwatch', *argv]\n"
        "    try:\n"
        "        cli.main()\n"
        "    except SystemExit:\n"
        "        pass\n"
        "print('textual' in sys.modules)\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env={**__import__("os").environ, "INDEXWATCH_CONFIG": str(config)},
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().endswith("False")


# ---------------------------------------------------------------- failures and odd data
@pytest.mark.asyncio
async def test_a_sync_that_cannot_start_is_said_in_the_footer(db, monkeypatch):
    """A sync that cannot start is reported in the footer and does not crash the UI."""

    def refuse(*a, **k):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(subprocess, "Popen", refuse)

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        assert "cannot start the sync" in shown(app, "#msg") and app.proc is None
        assert app.return_code is None  # still running, not a crash


def test_run_returns_the_return_code_of_the_app(db, monkeypatch):
    monkeypatch.setattr(
        tui.IndexwatchApp, "run", lambda self, **k: setattr(self, "_return_code", 7)
    )
    assert tui.run() == 7

    monkeypatch.setattr(tui.IndexwatchApp, "run", lambda self, **k: None)
    assert tui.run() == 0


@pytest.mark.asyncio
async def test_the_childs_last_line_is_cleaned_and_cut_to_the_width(db, procs):
    """No escape sequences, no line longer than the screen."""
    app, kw = app_of((100, 30))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        procs[0].lines.put("\x1b]0;PWNED\x07\x1b[31mred\x1b[0m\r" + "z" * 4000 + "\n")
        await settle(pilot, lambda: "..." in shown(app, "#logo"))

        status = shown(app, "#logo").splitlines()[4]
        assert cell_len(status) <= tui.LOGO_WIDTH and status.endswith("...")
        assert "\x1b" not in status and "\x07" not in status and "\r" not in status
        assert not any("\x1b" in line for line in screen_lines(app))


@pytest.mark.asyncio
async def test_o_on_a_row_of_no_site_opens_nothing(cfg, tmp_path, web):
    """A finding that belongs to no site has an empty host."""
    folder = tmp_path / "data"
    cfg(f'data_dir = "{folder}"\n')

    conn = store.open_db(folder)
    sites = {"a.dev": ({"/": page()}, DATA, [])}
    snapshot(conn, 1, sites)
    snap2 = snapshot(conn, 2, sites)

    store.replace_findings(
        conn, snap2, "", [find("sitemap-missing", "warning", "(list)")]
    )
    conn.commit()
    conn.close()

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")
        assert app.selected_row().host == ""
        await press(pilot, "o")
        assert web == [] and "belongs to no site" in shown(app, "#msg")


def test_the_ui_data_loads_without_creating_or_writing(cfg, tmp_path):
    """Loading the UI and the page history does not require the directory, file or schema to exist."""
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    assert tui_data.load() is None and tui_data.history("https://a.dev/") == []
    assert not (tmp_path / "data").exists()

    folder = make_db(tmp_path / "ro")
    cfg(f'data_dir = "{folder}"\n')
    before = sorted(x.name for x in folder.iterdir())
    folder.chmod(0o500)
    try:
        assert tui_data.load() is not None and tui_data.history("https://a.dev/a")
        assert sorted(x.name for x in folder.iterdir()) == before
    finally:
        folder.chmod(0o700)


# ---------------------------------------------------------------- sync child
@pytest.mark.asyncio
async def test_the_sync_child_does_not_run_code_from_the_current_directory(
    db, procs, tmp_path, monkeypatch
):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")

    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    argv = procs[0].args[:-2] + ["--version"]

    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "html.py").write_text("raise SystemExit(7)\n")

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run(argv, cwd=planted, env=env, capture_output=True, text=True)
    assert done.returncode == 0 and "indexwatch" in done.stdout


@pytest.mark.asyncio
async def test_o_says_so_when_no_browser_was_started(db, monkeypatch):
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: False)
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert shown(app, "#msg") == "no browser found: https://a.dev/"


def console_browser(monkeypatch, web, name="w3m", kind=webbrowser.GenericBrowser):
    """webbrowser.get() answers a text-mode browser; the UI's suspend() and the browser's open() are recorded in
    `web` (the URLs and the steps, in order)."""
    browser = kind(name)
    browser.open = lambda url, *a, **k: web.append(f"{name} {url}") or True
    monkeypatch.setattr("webbrowser.get", lambda *a, **k: browser)

    @contextlib.contextmanager
    def suspend(self):
        web.append("suspend")
        yield
        web.append("resume")

    monkeypatch.setattr(tui.IndexwatchApp, "suspend", suspend)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["w3m", "lynx", "links", "elinks"])
async def test_a_text_mode_browser_gets_the_terminal_while_the_ui_is_suspended(
    db, web, monkeypatch, name
):
    console_browser(monkeypatch, web, name)
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert web == ["suspend", f"{name} https://a.dev/", "resume"]
        assert shown(app, "#msg") == "opened https://a.dev/"


@pytest.mark.asyncio
async def test_a_browser_in_a_window_is_started_without_suspending_the_ui(
    db, web, monkeypatch
):
    monkeypatch.setattr(
        "webbrowser.get", lambda *a, **k: webbrowser.BackgroundBrowser("firefox")
    )
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert web == ["https://a.dev/"]


@pytest.mark.asyncio
async def test_a_text_mode_browser_that_cannot_be_waited_for_is_not_started(
    db, web, monkeypatch
):
    console_browser(monkeypatch, web, "lynx", webbrowser.BackgroundBrowser)
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert web == []
        assert shown(app, "#msg") == "lynx would draw over this screen: https://a.dev/"


@pytest.mark.asyncio
async def test_a_text_mode_browser_is_not_started_where_the_ui_cannot_be_suspended(
    db, web, monkeypatch
):
    console_browser(monkeypatch, web)

    @contextlib.contextmanager
    def cannot(self):
        raise tui.SuspendNotSupported("no")
        yield

    monkeypatch.setattr(tui.IndexwatchApp, "suspend", cannot)

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert web == []
        assert shown(app, "#msg") == "w3m cannot run here: https://a.dev/"


@pytest.mark.asyncio
async def test_o_says_so_when_webbrowser_knows_no_browser_at_all(db, monkeypatch):
    def none(*args, **kwargs):
        raise webbrowser.Error("could not locate runnable browser")

    monkeypatch.setattr("webbrowser.get", none)
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: False)

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "o")
        assert shown(app, "#msg") == "no browser found: https://a.dev/"


@pytest.mark.asyncio
async def test_a_sync_whose_output_cannot_be_read_does_not_stay_running(
    db, procs, monkeypatch
):
    class Broken(FakeProc):
        def __init__(self, args, **kw):
            super().__init__(args, **kw)
            self.stderr = self.unreadable()

        def unreadable(self):
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid")
            yield

    monkeypatch.setattr(subprocess, "Popen", Broken)

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        await settle(pilot, lambda: app.proc is None)
        assert "sync failed" in shown(app, "#msg") and not app.progress
        await press(pilot, "r")
        assert len(procs) == 2  # a new sync may start


@pytest.mark.asyncio
async def test_the_child_output_is_decoded_leniently(db, procs):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        assert procs[0].kw["errors"] == "replace"


@pytest.mark.asyncio
async def test_a_database_error_while_reloading_keeps_the_old_data(db, monkeypatch):
    def broken():
        raise sqlite3.OperationalError("database is locked")

    app, kw = app_of()
    async with app.run_test(**kw):
        monkeypatch.setattr(tui_data, "load", broken)
        app.reload()
        assert "cannot be read" in shown(app, "#msg")
        assert keys(rows(app)) == ["a.dev", "b.dev", "empty.dev", "total"]


@pytest.mark.asyncio
async def test_a_sync_that_ends_with_exit_3_after_storing_the_snapshot(db, procs):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        doc = {
            "changes": {"counts": {"total": 7}},
            "errors": ["Bing: GetUrlInfo failed"],
        }
        procs[0].finish(3, doc)

        await settle(pilot, lambda: app.proc is None)
        await pilot.pause()
        assert (
            shown(app, "#msg")
            == "sync finished with errors: 7 changes: Bing: GetUrlInfo failed"
        )


# ---------------------------------------------------------------- filter
@pytest.mark.asyncio
async def test_typing_a_filter_draws_the_table_once(db, monkeypatch):
    drawn = []
    real = tui.IndexwatchApp.fill
    monkeypatch.setattr(
        tui.IndexwatchApp, "fill", lambda self: drawn.append(1) or real(self)
    )

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        drawn.clear()
        await press(pilot, "slash", *"crawled")
        assert drawn == [] and app.top["filter"] == "crawled"  # nothing yet
        await settle(pilot, lambda: paths(app) == ["/a"])
        assert drawn == [1]


# ---------------------------------------------------------------- layout
def lone_site(cfg, tmp_path, pages, finds=()):
    """One finished snapshot of a.dev with `pages`; `finds` are stored under no site."""
    folder = tmp_path / "data"
    cfg(f'data_dir = "{folder}"\n')
    conn = store.open_db(folder)

    snap = snapshot(conn, 1, {"a.dev": (pages, DATA, [])})
    if finds:
        store.replace_findings(conn, snap, "", list(finds))

    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_a_path_wider_in_cells_than_in_characters_is_cut_with_dots(cfg, tmp_path):
    lone_site(cfg, tmp_path, {"/emoji/" + "\U0001f600" * 44 + "end": page()})
    app, kw = app_of((100, 30))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        path = rows(app)[0][0]
        assert "..." in path and path.endswith("end")
        assert any("..." in line and "/emoji/" in line for line in screen_lines(app))


@pytest.mark.asyncio
async def test_stored_text_with_control_characters_is_clean_on_screen(cfg, tmp_path):
    bad = "/p\x1b]0;PWNED\x07\x1b[31mred"
    lone_site(cfg, tmp_path, {bad: page(title="T\x1b[2Jitle", g_state="s\x1b[1mx")})
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        assert all("\x1b" not in c and "\x07" not in c for r in rows(app) for c in r)
        assert "\x1b" not in note(app)

        await press(pilot, "enter")
        assert "\x1b" not in shown(app, "#body") + shown(app, "#crumbs")
        assert not any("\x1b" in line for line in screen_lines(app))


@pytest.mark.asyncio
async def test_clearing_a_filter_returns_to_the_row_it_hid(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter", "down", "down", "down")
        before = cursor(app)
        await type_filter(pilot, "/a")
        assert before.endswith("/install/") and before not in app.rows
        await press(pilot, "escape")
        assert len(paths(app)) == 5 and cursor(app) == before


@pytest.mark.asyncio
async def test_the_layout_follows_the_new_size_at_once(db):
    app, kw = app_of((140, 40))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")

        assert "GOOGLE CRAWL" in titles(app)

        await pilot.resize_terminal(80, 40)
        await pilot.pause()
        assert "GOOGLE CRAWL" not in titles(app) and "G IMPR" in titles(app)

        await pilot.resize_terminal(140, 40)
        await pilot.pause()
        assert "GOOGLE CRAWL" in titles(app) and "G IMPR" in titles(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(80, 24), (110, 30), (120, 40)])
async def test_the_error_and_warning_counts_fit_on_the_sites_view(db, size):
    app, kw = app_of(size)
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        head = next(x for x in screen_lines(app) if "PAGES" in x)
        assert "ERR/WARN" in head

        names = titles(app)
        assert names.index("ERR/WARN") < names.index(
            next(n for n in names if n.startswith("CHANGES"))
        )
        assert names.index("ERR/WARN") == 4  # before the columns that data can widen


@pytest.mark.asyncio
async def test_the_help_fits_80_columns_scrolls_and_q_closes_it(db):
    assert max(cell_len(x) for x in tui.HELP.splitlines()) <= 74

    app, kw = app_of((80, 24))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "question_mark")
        assert app.screen.query("VerticalScroll")
        screen = "\n".join(screen_lines(app))
        for line in tui.HELP.replace("[b]", "").replace("[/b]", "").splitlines()[:12]:
            assert line.strip() in screen

        await press(pilot, "q")
        assert not isinstance(app.screen, tui.HelpScreen)


@pytest.mark.asyncio
async def test_home_and_end_move_the_row_cursor(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        table = app.query_one("#table")
        await press(pilot, "enter", "end")
        assert table.cursor_row == table.row_count - 1 > 0
        await press(pilot, "home")
        assert table.cursor_row == 0


@pytest.mark.asyncio
async def test_the_sites_total_counts_the_findings_the_issues_view_lists(cfg, tmp_path):
    lone_site(
        cfg,
        tmp_path,
        {"/": page()},
        [
            find("sitemap-missing", "warning", "(list)"),
            find("list-stale", "info", "(list)"),
        ],
    )

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        assert rows(app)[-1][4] == "0/1"

        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")
        listed = [r[1] for r in rows(app)]
        assert listed.count("WARN") == 1 and "INFO" in listed


# ---------------------------------------------------------------- grouped issues
@pytest.mark.asyncio
async def test_a_filter_opens_every_group_and_clearing_it_closes_them_again(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")
        assert len(rows(app)) == 4 and app.top["open"] == set()

        await type_filter(pilot, "/new")
        assert [r[0] for r in rows(app)] == [
            "-",
            "",
        ]  # the group and the member that has the text
        assert rows(app)[0][3] == "title outside 50-60 characters: /new"
        assert rows(app)[1][3] == "  /new  something"

        await press(pilot, "escape")
        assert len(rows(app)) == 4 and [r[0] for r in rows(app)] == ["+"] * 4

        await type_filter(
            pilot, "lastmod"
        )  # the text is in a group's own row: all its members stay
        assert [r[0] for r in rows(app)] == ["-", ""]

        await type_filter(pilot, "zzz")
        assert rows(app) == [] and "nothing matches the filter" in app.empty


def test_only_the_open_groups_get_rows_for_their_members(db, monkeypatch):
    data = tui_data.load()
    built = []
    real = tui_data.member_row
    monkeypatch.setattr(
        tui_data, "member_row", lambda *a: built.append(a[3]) or real(*a)
    )

    cols, closed, _ = tui_data.issues_rows(data, False, set())
    assert [r.head for r in closed] == [True] * 4 and built == [] and len(cols) == 6
    _, one, _ = tui_data.issues_rows(data, False, {"g2"})
    assert len(one) == 5 and len(built) == 1

    _, every, _ = tui_data.issues_rows(data, False, None)
    assert len(every) == 8


def test_a_group_of_hundreds_costs_no_member_rows_until_it_is_opened(
    cfg, tmp_path, monkeypatch
):
    many = [find("title-length", "warning", f"a.dev/t/{n}") for n in range(600)]
    lone_site(cfg, tmp_path, {"/": page()}, many)

    data = tui_data.load()
    (group,) = data.groups
    assert (group["pattern"], group["count"]) == ("/t/{n}", 600)

    built = []
    real = tui_data.member_row
    monkeypatch.setattr(tui_data, "member_row", lambda *a: built.append(1) or real(*a))

    _, closed, _ = tui_data.issues_rows(data, False, set())
    assert built == [] and len(closed) == 1
    _, opened, _ = tui_data.issues_rows(data, False, {group["id"]})
    assert len(built) == 600 and len(opened) == 601


PROP = "sc-domain:a.dev"
REPORT_LINK = (
    "https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev"
)
CRAWLED = "Crawled - currently not indexed"


def reported_site(cfg, tmp_path):
    """a.dev with a root finding that explains two findings, a Search Console overview (a critical and a
    non-critical reason), and a drill-down of one reason whose URLs were asked about since the import."""
    folder = tmp_path / "data"
    cfg(f'data_dir = "{folder}"\n')
    conn = store.open_db(folder)

    root = output.fnd(
        "google-sitemap-unsubmitted",
        "error",
        "Google",
        "a.dev/s.xml",
        "sitemap is not in Search Console",
        "indexwatch submit --apply",
    )

    under = "google-sitemap-unsubmitted a.dev/s.xml"
    kids = [
        output.fnd(
            "google-not-indexed",
            "warning",
            "Google",
            f"a.dev/{n}",
            CRAWLED,
            "link to it",
            under=under,
        )
        for n in ("a", "b")
    ]

    snap = snapshot(
        conn,
        1,
        {
            "a.dev": (
                {"/": page(), "/a": page(), "/b": page()},
                {**DATA, "google": {**DATA["google"], "property": PROP}},
                [root, *kids],
            )
        },
    )

    chart = {"columns": ["Date", "Not indexed"], "rows": [["2026-11-20", 7]]}
    meta = {"property": PROP, "through": "2026-11-20", "chart": chart}
    store.add_report(
        conn,
        {
            **meta,
            "kind": "overview",
            "digest": "o",
            "file": "o",
            "exported": "2026-11-21",
            "imported": "2026-11-21T10:00:00Z",
        },
        [
            {
                "reason": CRAWLED,
                "source": "Google systems",
                "validation": "Failed",
                "pages": 12,
                "critical": 1,
            },
            {
                "reason": "Soft 404",
                "source": "Website",
                "validation": "Passed",
                "pages": 3,
                "critical": 0,
            },
        ],
        [],
    )

    urls = ["https://a.dev/a", "https://a.dev/gone", "https://a.dev/later"]
    store.add_report(
        conn,
        {
            **meta,
            "kind": "drilldown",
            "reason": CRAWLED,
            "digest": "d",
            "file": "d",
            "exported": "2026-11-22",
            "imported": "2026-11-22T10:00:00Z",
        },
        [
            {
                "reason": CRAWLED,
                "source": None,
                "validation": "Failed",
                "pages": 3,
                "critical": 1,
            }
        ],
        [(u, "2026-11-20") for u in urls],
    )

    store.note_urls(
        conn, PROP, [(u, "a.dev", "import", None) for u in urls], "2026-11-22"
    )

    for u, state, verdict in (
        (urls[0], "Submitted and indexed", "PASS"),
        (urls[1], CRAWLED, "NEUTRAL"),
    ):
        store.url_checked(conn, PROP, u, "2026-11-23")
        store.save_answer(
            conn, u, "2026-11-23", PROP, indexed(u, state, verdict)["inspectionResult"]
        )

    conn.commit()
    conn.close()
    return snap


@pytest.mark.asyncio
async def test_report_groups_are_listed_after_the_findings_and_their_urls_are_their_children(
    cfg, tmp_path, web
):
    reported_site(cfg, tmp_path)

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")

        got = rows(app)
        assert [r[:3] for r in got] == [
            ["+", "ERR", "a.dev"],  # the root cause; its two findings are inside it
            ["+", "WARN", PROP],
            ["+", "INFO", PROP],  # validated: nothing to do
        ]
        assert got[1][3:] == [f"{CRAWLED} (Failed)", "12", ""]
        assert got[2][3:] == ["Soft 404 (Passed)", "3", ""]

        await press(pilot, "down", "enter")  # open the critical reason
        assert [r[0] for r in rows(app)] == ["+", "-", "", "", "", "+"]
        assert [r[3] for r in rows(app)[2:5]] == [
            "  a.dev/a  fixed: Submitted and indexed",
            f"  a.dev/gone  still: {CRAWLED}",
            "  a.dev/later  not inspected since the import",
        ]

        await press(pilot, "g")  # a group row: its Search Console page
        assert web == [REPORT_LINK]

        await press(
            pilot, "down", "down", "enter"
        )  # a URL that is no page of the snapshot
        assert "not a page of the latest snapshot" in shown(app, "#msg")

        await press(pilot, "up", "enter")  # a page of the snapshot
        assert crumbs(app) == ["sites", "issues", "/a"]
        await press(pilot, "escape", "up", "enter")  # close the group
        assert [r[0] for r in rows(app)] == ["+"] * 3


@pytest.mark.asyncio
async def test_the_findings_a_root_cause_explains_are_under_it_when_it_is_open(
    cfg, tmp_path
):
    reported_site(cfg, tmp_path)
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")
        assert len(rows(app)) == 3  # the explained group is not a row of its own
        assert rows(app)[0][3] == "a sitemap the site lists is not in Search Console"

        await press(pilot, "enter")
        got = rows(app)
        assert [r[0] for r in got] == ["-", "", "+", "+", "+"]
        assert got[1][3] == "  /s.xml  sitemap is not in Search Console"
        assert got[2][3] == f"  {CRAWLED}: /{{slug}}" and got[2][4] == "2"
        assert app.rows["g2"].head and app.rows["g2"].group == "g2"

        await press(pilot, "down", "down", "enter")  # open the explained group
        assert [r[0] for r in rows(app)] == ["-", "", "-", "", "", "+", "+"]


@pytest.mark.asyncio
async def test_the_page_view_has_what_google_answered(cfg, tmp_path, web):
    lone_site(cfg, tmp_path, {"/a": page(g_link=None), "/b": page(g_link=None)})

    conn = store.open_db(tmp_path / "data")
    answer = indexed("https://a.dev/a")["inspectionResult"]
    idx = answer["indexStatusResult"]
    idx.update(
        sitemap=["https://a.dev/s.xml"],
        referringUrls=[f"https://a.dev/r{n}" for n in range(5)],
        crawledAs="MOBILE",
        userCanonical="https://a.dev/a?x=1",
        googleCanonical="https://a.dev/a",
    )

    store.save_answer(conn, "https://a.dev/a", "2026-11-13", PROP, answer)
    conn.commit()
    conn.close()

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter", "enter")  # /a
        body = shown(app, "#body")

        assert f"console link  {answer['inspectionResultLink']}" in body
        assert "you declared  https://a.dev/a?x=1" in body
        assert (
            "crawled as    Mobile" in body
            and "sitemaps      https://a.dev/s.xml" in body
        )
        assert (
            "referred by   https://a.dev/r0, https://a.dev/r1, https://a.dev/r2 (and 2 more)"
            in body
        )

        await press(pilot, "g")
        assert web == [answer["inspectionResultLink"]]

        await press(pilot, "escape", "down", "enter")  # /b has no stored answer
        body = shown(app, "#body")
        assert "console link" not in body and "referred by" not in body
        assert "we checked    2026-11-13" in body


@pytest.mark.asyncio
async def test_the_page_view_has_the_detail_and_the_fix_of_a_finding(cfg, tmp_path):
    f = output.fnd(
        "google-not-indexed",
        "warning",
        "Google",
        "a.dev/a",
        CRAWLED,
        "link to it from the home page",
        detail="3 pages link here",
    )

    folder = tmp_path / "data"
    cfg(f'data_dir = "{folder}"\n')
    conn = store.open_db(folder)
    snapshot(conn, 1, {"a.dev": ({"/a": page()}, DATA, [f])})
    conn.close()

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter", "enter")
        body = shown(app, "#body")
        assert (
            f"warning google-not-indexed  {CRAWLED}\n    3 pages link here\n    fix: link to it from the home page\n"
            in body
        )


@pytest.mark.asyncio
async def test_header_warnings_and_hints_fit_80_columns(db, tmp_path):
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-15T09:00:00Z')")
    conn.commit()
    conn.close()

    app, kw = app_of((80, 24))
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        lines = shown(app, "#info").splitlines()
        assert len(lines) == 5 and "press r" in lines[4]
        assert lines[2].lstrip().startswith("Traffic:")
        assert all(cell_len(x) <= 80 for x in lines)

        assert not app.query_one("#logo").display
        header = "\n".join(screen_lines(app)[:5])
        assert "press r" in header and "<q> quit" in header

        for kind, hints in tui_data.HINTS.items():
            text = tui_data.hint_text(kind, 80 - 4 - 46).plain
            words = " ".join(text.split())  # the keys of a column are padded
            assert all(f"<{k}> {label}" in words for k, label in hints), kind


# ---------------------------------------------------------------- the k9s-style frame
@pytest.mark.asyncio
async def test_the_title_counts_the_rows_after_the_filter_and_shows_the_filter(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        assert title(app) == "Pages(a.dev)[5]"

        await type_filter(pilot, "crawled")
        assert title(app) == "Pages(a.dev)[1] </crawled>"

        await press(pilot, "escape")
        assert title(app) == "Pages(a.dev)[5]"

        await press(pilot, "enter", "enter", "escape", "escape")

        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")
        assert (
            title(app) == "Changes[6]"
        )  # six rows: the finding of the added page is on its row
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")
        assert title(app) == "Issues[4 groups]"


@pytest.mark.asyncio
async def test_the_crumbs_are_one_chip_for_each_open_view_and_the_last_is_active(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter", "enter")
        assert crumbs(app) == ["sites", "a.dev", "/"]

        line = tui_data.crumb_text(app.stack, app.data)
        colors = [str(x.style).rsplit(" ", 1)[-1] for x in line.spans]
        assert colors == [tui_data.COLORS["chip"]] * 2 + [tui_data.COLORS["chip_active"]]
        assert all(str(x.style).startswith("bold black on ") for x in line.spans)

        await press(pilot, "escape")
        assert crumbs(app) == ["sites", "a.dev"]


@pytest.mark.asyncio
async def test_the_sorted_column_has_an_arrow_that_follows_the_key(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        assert [t for t in titles(app) if "↑" in t or "↓" in t] == ["PATH ↑"]

        await press(pilot, "U")
        assert [t for t in titles(app) if "↑" in t or "↓" in t] == ["PATH ↓"]

        await press(pilot, "G")
        assert [t for t in titles(app) if "↑" in t or "↓" in t] == ["GOOGLE ↑"]

        await press(pilot, "I")  # impressions start with the most
        assert [t for t in titles(app) if "↑" in t or "↓" in t] == ["G IMPR ↓"]

        await press(pilot, "escape")
        assert not [t for t in titles(app) if "↑" in t or "↓" in t]


@pytest.mark.asyncio
async def test_the_note_is_in_the_bottom_border_of_the_frame(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter", "down")
        assert note(app) == "https://a.dev/a"
        assert any(
            x.startswith("╰") and "https://a.dev/a" in x for x in screen_lines(app)
        )


@pytest.mark.asyncio
async def test_below_100_columns_the_logo_is_gone_and_the_flash_line_shows_the_progress(
    db, procs
):
    app, kw = app_of((99, 30))
    async with app.run_test(**kw) as pilot:
        assert not app.query_one("#logo").display

        await press(pilot, "r")
        procs[0].lines.put("Google: inspected 10 pages\n")
        await settle(pilot, lambda: "Google: inspected 10 pages" in shown(app, "#msg"))
        assert shown(app, "#msg") == "sync started  sync: Google: inspected 10 pages"

        await pilot.resize_terminal(100, 30)
        await pilot.pause()
        assert app.query_one("#logo").display
        assert "sync:" not in shown(app, "#msg")
        assert "Google: inspected 10 pages"[:19] in shown(app, "#logo")


@pytest.mark.asyncio
async def test_the_sync_status_is_green_when_it_finished_and_red_when_it_failed(
    db, procs
):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        procs[0].finish(0, {"changes": {"counts": {"total": 1}}})
        await settle(pilot, lambda: app.proc is None)
        await pilot.pause()

        assert app.result == (
            "sync finished",
            f"bold white on {tui_data.COLORS['ok_bg']}",
        )
        assert shown(app, "#logo").splitlines()[4] == " sync finished "

        await press(pilot, "r")
        assert app.result is None  # a new sync starts from nothing
        procs[1].finish(2, {"errors": ["boom"]})
        await settle(pilot, lambda: app.proc is None)
        await pilot.pause()

        assert app.result == (
            "sync failed",
            f"bold white on {tui_data.COLORS['fail_bg']}",
        )
        assert shown(app, "#logo").splitlines()[4] == " sync failed "


@pytest.mark.asyncio
async def test_the_command_line_and_the_filter_open_a_prompt_that_closes_again(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        prompt = app.query_one("#prompt")
        assert not prompt.display

        await press(pilot, "colon")
        assert prompt.display and not prompt.has_class("filter")
        assert shown(app, "#mark") == "> "

        await press(pilot, "escape", "slash")
        assert prompt.display and prompt.has_class("filter")
        assert shown(app, "#mark") == "/ "

        await press(pilot, "escape")
        assert not prompt.display and not app.query_one("#line").display


@pytest.mark.asyncio
async def test_the_cursor_row_is_black_on_cyan_and_there_are_no_stripes(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        table = app.query_one("#table", DataTable)
        assert not table.zebra_stripes

        cursor_style = table.get_component_rich_style("datatable--cursor")
        assert cursor_style.bgcolor.name == "#5fd7ff"
        assert cursor_style.color.name in ("#000000", "black") and cursor_style.bold


@pytest.mark.asyncio
async def test_the_help_has_a_titled_frame_and_its_keys_in_bold_blue(db):
    app, kw = app_of((80, 24))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "question_mark")
        assert any(x.startswith("╭") and "Help" in x for x in screen_lines(app))

        text = tui.help_text()
        keyed = {
            text.plain[s.start : s.end] for s in text.spans if "4aa3ff" in str(s.style)
        }
        assert {"<enter>", "<esc>", "</>", "<:>", "<G/B/I/U>", "<q>"} <= keyed


ENCODED = "/t/1984%E2%80%9385_NFL%2541"
READABLE = (
    "/t/1984–85_NFL%41"  # one decode: the literal %25 becomes %, not a second escape
)


@pytest.mark.asyncio
async def test_an_encoded_url_is_read_decoded_on_screen_and_opened_encoded(
    cfg, tmp_path, web
):
    where = f"https://a.dev{ENCODED}"
    lone_site(
        cfg,
        tmp_path,
        {"/": page(), ENCODED: page()},
        [find("title-length", "warning", where)],
    )

    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")
        assert READABLE in keys(rows(app))
        assert not any("%E2" in c for r in rows(app) for c in r)

        await type_filter(pilot, "NFL%41")  # the filter reads the decoded text
        assert keys(rows(app)) == [READABLE]
        await press(pilot, "enter")  # keeps the filter
        assert note(app) == f"https://a.dev{READABLE}"
        await press(pilot, "o")
        assert web[-1] == where  # the browser gets the real URL

        await press(pilot, "enter")
        assert crumbs(app)[-1] == READABLE
        assert shown(app, "#body").startswith(f"https://a.dev{READABLE}")

        await press(pilot, "escape", "escape")
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter", "enter")
        assert any(READABLE in r[3] for r in rows(app)) and not any(
            "%E2" in c for r in rows(app) for c in r
        )
