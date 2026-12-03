"""The terminal UI, driven with Textual's Pilot on a small database built through the store functions."""

import json
import queue
import subprocess
import sys

import pytest
from test_cli import run_cli
from textual.widgets import DataTable

from indexwatch import cli, store, tui

LINK = (
    "https://search.google.com/search-console/inspect?resource_id=sc-domain%3Aa.dev&id=x"
)
LONG = "/docs/" + "x" * 80 + "/index.html"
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
    return cli.fnd(code, severity, source, where, text, "fix it")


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
            [find("sitemap-lastmod", "info", "b.dev")],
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
    return tui.IndexwatchApp(tui.load()), {"size": size}


def paths(app):
    return keys(rows(app))


def screen_lines(app):
    return [s.text for s in app.screen._compositor.render_strips()]


async def press(pilot, *names):
    await pilot.press(*names)
    await pilot.pause()


async def type_in(pilot, command, text):
    await press(pilot, command, *text)


# ---------------------------------------------------------------- the views
@pytest.mark.asyncio
async def test_sites_view_rows_and_header(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        assert [c.label.plain for c in app.query_one("#table").columns.values()] == [
            "site",
            "pages",
            "Google indexed",
            "Bing known",
            "Google impr",
            "Bing impr",
            "changes since previous",
            "err/warn",
        ]
        assert rows(app) == [
            [
                "a.dev",
                "5",
                "3/4+1?",
                "3/4+1?",
                "78",
                "7",
                "2 lost, 1 new, 2 other",
                "1/2",
            ],
            ["b.dev", "1", "1/1", "1/1", "7", "2", "2 other", "0/0"],
            ["empty.dev", "0", "-", "-", "-", "-", "new site", "0/0"],
            [
                "total",
                "6",
                "4/5+1?",
                "4/5+1?",
                "85",
                "9",
                "2 lost, 1 new, 4 other",
                "1/2",
            ],
        ]
        first, second = shown(app, "#head").splitlines()
        assert first == "indexwatch  sites"
        assert second.startswith("snapshot 3 taken 2026-11-14 08:30 UTC (")
        assert second.endswith(
            "Google traffic to 2026-11-12, Bing traffic to 2026-11-13"
        )
        assert "Enter open" in shown(app, "#foot")


@pytest.mark.asyncio
async def test_pages_sort_filter_and_page_history(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await press(pilot, "enter")  # a.dev
        assert shown(app, "#head").startswith("indexwatch  sites > a.dev")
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
        await press(pilot, "slash", *"CRAWLED")
        assert paths(app) == ["/a"]
        await press(pilot, "enter")  # keeps it
        assert (
            paths(app) == ["/a"] and app.top["filter"] == "CRAWLED" and app.mode is None
        )
        await press(pilot, "escape")  # clears it
        assert len(paths(app)) == 5 and app.top["filter"] == ""
        await press(pilot, "slash", *"zzz")
        assert paths(app) == [] and "nothing matches the filter 'zzz'" in shown(
            app, "#note"
        )
        await press(pilot, "escape")  # closes the line and clears the filter
        assert len(paths(app)) == 5 and not app.query_one("#line").display
        # into a page
        assert cursor(app) == "https://a.dev/a"  # the cursor stayed on the row
        await press(pilot, "enter")
        assert shown(app, "#head").startswith("indexwatch  sites > a.dev > /a")
        body = shown(app, "#body")
        assert "state         not indexed: Crawled - currently not indexed" in body
        assert "known since   2026-10-01" in body and "canonical     none" in body
        assert (
            "title         6 characters" in body
            and "h1            1 on the page" in body
        )
        assert "error   google-not-indexed  Crawled - currently not indexed" in body
        assert body.index("History") < body.index("first seen")
        assert tui.history("https://a.dev/a") == [
            (
                "2026-11-14 08:30",
                "Google lost (Crawled - currently not indexed); new finding error google-not-indexed",
            ),
            ("2026-11-08 08:30", "title A -> A page"),
            ("2026-11-01 08:30", "first seen"),
        ]
        await press(pilot, "escape")
        assert shown(app, "#head").startswith("indexwatch  sites > a.dev\n")
        assert cursor(app) == "https://a.dev/a"  # where you were
        await press(pilot, "escape")
        assert shown(app, "#head").startswith("indexwatch  sites\n")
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
        assert tui.history("https://a.dev/new") == [("2026-11-14 08:30", "first seen")]
        assert tui.history("https://b.dev/old")[0] == (
            "2026-11-14 08:30",
            "removed from the sitemap",
        )


@pytest.mark.asyncio
async def test_changes_view_and_enter(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")
        assert shown(app, "#head").startswith(
            "indexwatch  sites > changes (snapshot 2 to 3)"
        )
        assert rows(app) == [
            ["Google lost", "a.dev", "/a", "(Crawled - currently not indexed)"],
            ["Bing lost", "a.dev", "/install/", ""],
            ["removed", "b.dev", "/old", ""],
            ["new finding", "a.dev", "a.dev/a", "error google-not-indexed"],
            ["new finding", "a.dev", "a.dev/new", "warning title-length"],
            ["new finding", "b.dev", "b.dev", "info sitemap-lastmod"],
            ["added", "a.dev", "/new", "Google not checked, Bing not checked"],
        ]
        await press(pilot, "down", "down", "enter")  # a page that is gone
        assert shown(app, "#head").startswith("indexwatch  sites > changes")
        assert "not a page of the latest snapshot" in shown(app, "#msg")
        await press(pilot, "up", "up", "enter")
        assert shown(app, "#head").startswith(
            "indexwatch  sites > changes (snapshot 2 to 3) > /a"
        )
        await press(pilot, "escape")
        assert shown(app, "#head").startswith("indexwatch  sites > changes")
        await type_in(pilot, "colon", "sites")
        await press(pilot, "enter")
        assert shown(app, "#head").startswith("indexwatch  sites\n")


@pytest.mark.asyncio
async def test_issues_view_and_enter(db):
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await type_in(pilot, "colon", "issues")
        await press(pilot, "enter")
        assert [r[:3] for r in rows(app)] == [
            ["error", "google-not-indexed", "a.dev/a"],
            ["warning", "title-length", "a.dev/install/"],
            ["warning", "title-length", "a.dev/new"],
            ["info", "sitemap-lastmod", "b.dev"],
        ]
        assert "fix it" in shown(app, "#note")  # the full finding and the action
        await press(pilot, "enter")
        assert shown(app, "#head").startswith("indexwatch  sites > issues > /a")
        await press(
            pilot, "escape", "down", "down", "down", "enter"
        )  # a site, not a page
        assert shown(app, "#head").startswith("indexwatch  sites > issues\n")
        assert "not a page of the latest snapshot" in shown(app, "#msg")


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
            "Enter" in help_text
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
        assert proc.args == [sys.executable, "-m", "indexwatch", "sync", "--json"]
        assert proc.kw["stdin"] == subprocess.DEVNULL
        await press(pilot, "r")  # one at a time
        assert len(procs) == 1 and "already running" in shown(app, "#msg")
        proc.lines.put("Google: inspected 10 pages\n")
        await settle(pilot, lambda: "Google: inspected 10 pages" in shown(app, "#head"))
        assert (
            shown(app, "#head")
            .splitlines()[0]
            .endswith("sync: Google: inspected 10 pages")
        )
        conn = store.open_db(tmp_path / "data")  # what the child would have written
        snapshot(conn, 4, {"a.dev": ({"/": page()}, DATA, [])})
        conn.close()
        proc.finish(1, {"changes": {"counts": {"total": 3}}})
        await settle(pilot, lambda: app.proc is None)
        await settle(pilot, lambda: "snapshot 4 taken 2026-11-15" in shown(app, "#head"))
        assert "sync finished: 3 changes" in shown(app, "#msg")
        assert "sync:" not in shown(app, "#head")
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
        assert rows(app)[0][-2] == "" and rows(app)[-1][-2] == ""  # no changes column
        assert "only one snapshot so far" in shown(app, "#note")
        await type_in(pilot, "colon", "changes")
        await press(pilot, "enter")
        assert rows(
            app
        ) == [] and "only one snapshot so far: nothing to compare" in shown(app, "#note")
        await press(pilot, "escape")
        await press(pilot, "enter")
        assert app.top["kind"] == "pages" and all(r[-1] == "" for r in rows(app))


@pytest.mark.asyncio
async def test_an_engine_that_is_not_connected(cfg, tmp_path):
    cfg(f'data_dir = "{make_db(tmp_path / "data", bing=False)}"\n')
    app, kw = app_of()
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        site = rows(app)[0]
        assert site[3] == "not connected" and site[5] == "not connected"
        assert site[2] == "3/4+1?"
        assert "Bing not connected" in shown(app, "#head")
        await press(pilot, "enter")
        assert rows(app)[0][3] == "not connected"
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
        assert "a sync was interrupted (snapshot 4)" in shown(app, "#head")


@pytest.mark.asyncio
async def test_a_site_with_no_pages_and_a_long_url_at_80_columns(db):
    app, kw = app_of((80, 24))
    async with app.run_test(**kw) as pilot:
        await pilot.pause()
        titles = [c.label.plain for c in app.query_one("#table").columns.values()]
        assert titles == [
            "site",
            "pages",
            "Google indexed",
            "Bing known",
            "changes since previous",
            "err/warn",
        ]
        assert max(len(x) for x in screen_lines(app)) <= 80
        await press(pilot, "down", "down", "enter")  # empty.dev
        assert rows(app) == [] and "this site has no pages" in shown(app, "#note")
        await press(pilot, "escape", "up", "up", "enter")  # a.dev
        assert [c.label.plain for c in app.query_one("#table").columns.values()] == [
            "path",
            "Google",
            "Bing",
            "G impr",
            "finds",
            "chg",
        ]
        long = rows(app)[2][0]
        assert (
            long.startswith("/docs/") and long.endswith("/index.html") and "..." in long
        )
        assert max(len(x) for x in screen_lines(app)) <= 80
        await press(pilot, "down", "down")
        assert LONG in shown(app, "#note")  # the full URL, for the selected row
        assert shown(app, "#note").startswith("https://a.dev" + LONG[:20])


def test_cut_keeps_both_ends_of_a_path():
    assert tui.cut("abcdef", 10) == "abcdef"
    assert tui.cut("abcdefghijkl", 8) == "abcde..."
    out = tui.cut("/docs/abcdefghij/index.html", 14, True)
    assert (
        len(out) <= 14
        and out.startswith("/docs")
        and out.endswith("html")
        and "..." in out
    )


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
    assert code == 0 and out.startswith("snapshot 3 taken 2026-11-14 08:30 UTC")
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


# ---------------------------------------------------------------- the reviewed defects
@pytest.mark.asyncio
async def test_a_sync_that_cannot_start_is_said_in_the_footer(db, monkeypatch):
    """Item 9."""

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
    """Item 12: no escape sequences, no line longer than the screen."""
    app, kw = app_of((100, 30))
    async with app.run_test(**kw) as pilot:
        await press(pilot, "r")
        procs[0].lines.put("\x1b]0;PWNED\x07\x1b[31mred\x1b[0m\r" + "z" * 4000 + "\n")
        await settle(pilot, lambda: "zzzz" in shown(app, "#head"))
        head = shown(app, "#head").splitlines()
        assert len(head) == 2 and len(head[0]) <= 100
        assert "\x1b" not in head[0] and "\x07" not in head[0] and "\r" not in head[0]
        assert head[0].endswith("...")
        assert not any("\x1b" in line for line in screen_lines(app))


@pytest.mark.asyncio
async def test_o_on_a_row_of_no_site_opens_nothing(cfg, tmp_path, web):
    """Item 13: a finding that belongs to no site has an empty host."""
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
    """Item 4 for the UI: its loading and the page history."""
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    assert tui.load() is None and tui.history("https://a.dev/") == []
    assert not (tmp_path / "data").exists()
    folder = make_db(tmp_path / "ro")
    cfg(f'data_dir = "{folder}"\n')
    before = sorted(x.name for x in folder.iterdir())
    folder.chmod(0o500)
    try:
        assert tui.load() is not None and tui.history("https://a.dev/a")
        assert sorted(x.name for x in folder.iterdir()) == before
    finally:
        folder.chmod(0o700)
