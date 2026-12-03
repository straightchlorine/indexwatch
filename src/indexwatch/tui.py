"""The terminal UI: the stored snapshots, one table at a time.

Imported only when the UI starts. It reads the history database through the functions that
`status`, `changes` and `issues` use, and writes nothing; `r` starts `indexwatch sync` as a child process.
"""

import json
import subprocess
import sys
import tempfile
import urllib.parse
import webbrowser
from collections import defaultdict
from dataclasses import dataclass, field

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import DataTable, Input, Static

from indexwatch import cli, store

BING_WEBMASTER = "https://www.bing.com/webmasters"
NARROW = 110  # below this many columns the less important columns are dropped
NOT_CHECKED = "not checked"
NOT_CONNECTED = "not connected"
VIEWS = ("sites", "changes", "issues")
SORTS = {  # key: (label, sort key, reversed on the first press)
    "G": ("Google", lambda p: {0: 0, None: 1, 1: 2}[p["g_indexed"]], False),
    "B": ("Bing", lambda p: {0: 0, None: 1, 1: 2}[p["b_known"]], False),
    "I": (
        "impressions",
        lambda p: -1 if p["g_impressions"] is None else p["g_impressions"],
        True,
    ),
    "U": ("URL", lambda p: p["url"], False),
}
HINTS = {
    "sites": "Enter open  / filter  : view  o site  b Bing  r sync  ? help  q quit",
    "pages": "Enter open  Esc back  / filter  G B I U sort  o open  g Google  b Bing  r sync  ? help  q quit",
    "page": "Esc back  o open  g Google  b Bing  r sync  : view  ? help  q quit",
    "changes": "Enter open page  Esc back  / filter  : view  o open  g Google  b Bing  r sync  ? help  q quit",
    "issues": "Enter open page  Esc back  / filter  : view  o open  g Google  b Bing  r sync  ? help  q quit",
}
HELP = """\
Keys
  Enter     open the selected row            Esc    back (first clears a filter or the command line)
  /         filter the rows as you type      :      command line: sites, changes, issues, q, quit
  G B I U   pages: sort by Google, Bing, impressions, URL; again reverses
  o         open the page (or the site's home page) in the browser
  g         open the page's Google Search Console link     b   open Bing Webmaster Tools
  r         start a sync in the background   ?      this help          q   quit

Columns
  Google indexed, Bing known   n/total: pages Google has indexed or Bing knows, of those looked up.
                               +k? means k pages not looked up yet. The state is as of the last
                               crawl date, not today.
  Google impr, Bing impr       impressions in the last 28 days (Google: final data only)
  changes                      since the previous snapshot: lost = no longer indexed or known,
                               new = added to the sitemap, other = everything else; - = none
  findings                     errors/warnings found by the page audit and the engines
  chg                          * = something about the page changed since the previous snapshot
  not checked                  the engine was never asked about this page
  not connected                the engine has no credentials: indexwatch connect bing|google

Press Esc, ? or q to close.
"""


@dataclass
class Data:
    """What one reload reads: the latest finished snapshot and what the commands compute from it."""

    snap: dict
    newer: int | None
    status: dict
    changes: dict | None
    sites: dict
    pages: dict
    findings: list
    by_url: dict
    by_place: dict = field(default_factory=lambda: defaultdict(list))
    changed: set = field(default_factory=set)
    places: dict = field(default_factory=dict)

    def url_of(self, place):
        """The page of the snapshot that a finding's place names, or None."""
        return self.places.get(place)


def load():
    """The data for the UI, or None when there is no finished snapshot."""
    conn = cli.open_store_ro()
    try:
        snap, newer = cli.latest_snapshot(conn)
        if snap is None:
            return None
        done = [s for s in store.snapshots(conn) if s["finished"]]
        status = cli.status_doc(conn, snap, newer)
        changes = cli.changes_doc(conn, done[1], snap) if len(done) > 1 else None
        found = store.get_findings(conn, snap["id"]) + cli.not_connected_findings(
            status["not_connected"]
        )
        pages = defaultdict(list)
        for p in store.pages(conn, snap["id"]):
            pages[p["host"]].append(p)
        sites = store.sites(conn, snap["id"])
    finally:
        conn.close()
    d = Data(
        snap,
        newer,
        status,
        changes,
        sites,
        pages,
        cli.findings_doc(found)["findings"],
        {p["url"]: p for ps in pages.values() for p in ps},
    )
    d.places = {cli.bare(u): u for u in d.by_url}
    for f in d.findings:
        d.by_place[f["where"]].append(f)
    for s in changes["sites"] if changes else []:
        d.changed.update(e["url"] for k, _, _ in cli.KINDS for e in s[k] if "url" in e)
    return d


def history(url):
    """[(when, text)] for one page, newest first: the first snapshot it appeared in, and every
    snapshot in which it differed from the one before."""
    conn = cli.open_store_ro()
    try:
        done = [s for s in reversed(store.snapshots(conn)) if s["finished"]]
        rows = {
            r["snapshot_id"]: dict(r)
            for r in conn.execute("SELECT * FROM page WHERE url=?", (url,))
        }
        found = defaultdict(list)
        for r in conn.execute(
            "SELECT snapshot_id, code, severity, source, place AS 'where', finding, action "
            "FROM finding WHERE place=?",
            (cli.bare(url),),
        ):
            found[r["snapshot_id"]].append(dict(r))
    finally:
        conn.close()
    lines, prev, seen = [], None, False
    for s in done:
        now, before = rows.get(s["id"]), rows.get(prev)
        what = None
        if now and not before:
            what = "added to the sitemap" if seen else "first seen"
        elif before and not now:
            what = "removed from the sitemap"
        elif now and before:
            d = {
                **cli.diff_pages({url: before}, {url: now}),
                **cli.diff_findings(found[prev], found[s["id"]]),
            }
            what = "; ".join(
                f"{label} {detail(k, e)}".strip()
                for k, label, _ in cli.KINDS
                for e in d[k]
            )
        seen = seen or bool(now)
        if what:
            lines.append((s["finished"][:16].replace("T", " "), what))
        prev = s["id"]
    return lines[::-1]


def detail(kind, e):
    """The text of one change entry without the label and without the URL."""
    if kind.startswith("findings_"):
        return f"{e['severity']} {e['code']}"
    text = Text.from_markup(cli.change_text(kind, e)).plain
    return text.removeprefix(cli.bare(e["url"])).strip()


def path_of(url):
    p = urllib.parse.urlsplit(url)
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


def cut(text, n, middle=False):
    if len(text) <= n:
        return text
    if not middle:
        return text[: max(n - 3, 0)] + "..."
    n = max(n - 3, 2)
    return text[: n - n // 2] + "..." + text[len(text) - n // 2 :]


def txt(value, right=False, style=""):
    return Text(
        str(value), style=style, justify="right" if right else "default", no_wrap=True
    )


@dataclass
class Row:
    key: str
    cells: list
    target: tuple | None = None  # ("pages", host) or ("page", url): what Enter opens
    url: str | None = None  # the page the row stands for
    host: str | None = None
    note: str = ""  # shown under the table while the row is selected
    pinned: bool = False  # not filtered


class HelpScreen(ModalScreen):
    BINDINGS = [
        Binding("escape", "app.pop_screen", "close"),
        Binding("question_mark", "app.pop_screen", "close"),
    ]
    DEFAULT_CSS = "HelpScreen { align: center middle; } HelpScreen Static { width: auto; padding: 1 2; background: $panel; }"

    def compose(self) -> ComposeResult:
        yield Static(Text(HELP))


class IndexwatchApp(App):
    TITLE = "indexwatch"
    CSS = """
    #head { height: auto; padding: 0 1; background: $panel; }
    #table, #page { height: 1fr; }
    #page { padding: 0 1; }
    #note { height: auto; padding: 0 1; color: $text-muted; }
    #line { height: 1; border: none; padding: 0 1; }
    #msg { height: 1; padding: 0 1; }
    #foot { height: auto; padding: 0 1; background: $panel; }
    """
    BINDINGS = [
        Binding("escape", "back", "back"),
        Binding("slash", "filter", "filter"),
        Binding("colon", "command", "command"),
        Binding("question_mark", "help", "help"),
        Binding("q", "quit", "quit"),
        Binding("o", "browse", "open"),
        Binding("g", "google", "Google"),
        Binding("b", "bing", "Bing"),
        Binding("r", "sync", "sync"),
        *(Binding(k, f"sort('{k}')", "sort") for k in SORTS),
    ]

    def __init__(self, data):
        super().__init__()
        self.data = data
        self.stack = [self.frame("sites")]
        self.mode = None  # "filter" or "command" while the input line is open
        self.rows = {}
        self.proc = None
        self.progress = ""
        self.message = ""
        self.empty = ""
        self.quitting = False

    @staticmethod
    def frame(kind, arg=None):
        return {
            "kind": kind,
            "arg": arg,
            "filter": "",
            "sort": ("U", False),
            "cursor": None,
        }

    # ------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        yield Static(id="head")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        with VerticalScroll(id="page"):
            yield Static(id="body")
        yield Static(id="note")
        yield Input(id="line")
        yield Static(id="msg")
        yield Static(id="foot")

    def on_mount(self):
        self.query_one("#line").display = False
        self.fill()

    def on_resize(self, event):
        if self.query("#table"):
            self.fill()

    @property
    def top(self):
        return self.stack[-1]

    def narrow(self):
        return self.size.width < NARROW

    # ------------------------------------------------------------ header and footer
    def crumbs(self):
        names = []
        for f in self.stack:
            if f["kind"] == "pages":
                names.append(f["arg"])
            elif f["kind"] == "page":
                names.append(cut(path_of(f["arg"]), 40, True))
            elif f["kind"] == "changes" and self.data.changes:
                c = self.data.changes
                names.append(f"changes (snapshot {c['from']['id']} to {c['to']['id']})")
            else:
                names.append(f["kind"])
        return " > ".join(names)

    def header(self):
        d, t = self.data, self.data.status
        s = d.snap
        first = Text(f"indexwatch  {self.crumbs()}", style="bold")
        if self.progress:
            room = max(self.size.width - len(first.plain) - len("   sync: ") - 2, 10)
            first.append(f"   sync: {cut(self.progress, room)}", style="cyan")
        line = (
            f"snapshot {s['id']} taken {s['finished'][:16].replace('T', ' ')} UTC "
            f"({cli.ago(s['finished'])}); Google traffic to {t['through']['google'] or '-'}, "
            f"Bing traffic to {t['through']['bing'] or '-'}"
        )
        second = Text(line)
        for n in t["not_connected"]:
            second.append(f"; {n.capitalize()} {NOT_CONNECTED}", style="red")
        if d.newer:
            second.append(
                f"; a sync was interrupted (snapshot {d.newer}): r continues it",
                style="yellow",
            )
        return Text("\n").join([first, second])

    def say(self, message=""):
        self.message = message
        self.query_one("#msg").update(Text(message, style="yellow"))

    def paint(self):
        self.query_one("#head").update(self.header())
        hint = HINTS[self.top["kind"]]
        self.query_one("#foot").update(Text(hint))

    # ------------------------------------------------------------ rows of each view
    def sites_view(self):
        d, narrow = self.data, self.narrow()
        changes = d.changes
        per = {s["host"]: s for s in changes["sites"]} if changes else {}

        def changed(host, lost, new, total):
            if changes is None:
                return ""
            if host in changes["new_sites"]:
                return "new site"
            bits = ((lost, "lost"), (new, "new"), (total - lost - new, "other"))
            return ", ".join(f"{n} {w}" for n, w in bits if n) or "-"

        def changes_of(host, total):
            if total:
                c = changes["counts"]
                return changed(
                    host, c["google_lost"] + c["bing_lost"], c["pages_added"], c["total"]
                )
            s = per.get(host)
            if s is None:
                return changed(host, 0, 0, 0)
            lost = len(s["google_lost"]) + len(s["bing_lost"])
            return changed(host, lost, len(s["pages_added"]), s["count"])

        def engine(r, e, nc):
            key = "indexed" if e == "google" else "known"
            asked = r[f"{e}_looked_up"]
            if not asked:
                return txt(NOT_CONNECTED if e in nc else "-", style="dim")
            return Text.from_markup(
                cli.frac(r[f"{e}_{key}"], asked, r["pages"] - asked), justify="default"
            )

        def impr(r, e, nc):
            v = r[f"{e}_impressions"]
            return txt(
                NOT_CONNECTED if v is None and e in nc else "-" if v is None else v, True
            )

        cols = [
            ("site", False, 30),
            ("pages", True, 8),
            ("Google indexed", False, 22),
            ("Bing known", False, 22),
        ]
        if not narrow:
            cols += [("Google impr", True, 14), ("Bing impr", True, 14)]
        cols += [("changes since previous", False, 24), ("err/warn", True, 9)]
        rows = []
        for r in [*d.status["sites"], d.status["total"]]:
            total = r is d.status["total"]
            host = r["host"]
            nc = (
                d.status["not_connected"]
                if total
                else d.sites.get(host, {}).get("not_connected", [])
            )
            f = r["findings"]
            cells = [
                txt("total" if total else host, style="bold" if total else ""),
                txt(r["pages"], True),
                engine(r, "google", nc),
                engine(r, "bing", nc),
            ]
            if not narrow:
                cells += [impr(r, "google", nc), impr(r, "bing", nc)]
            cells += [
                txt(changes_of(host, total) if changes else ""),
                txt(f"{f['error']}/{f['warning']}", True),
            ]
            rows.append(
                Row(
                    "total" if total else host,
                    cells,
                    None if total else ("pages", host),
                    host=None if total else host,
                    pinned=total,
                )
            )
        note = "" if rows[:-1] else "no sites in this snapshot"
        if changes is None and not note:
            note = "only one snapshot so far: the changes column fills in after the next sync"
        return cols, rows, note

    def pages_view(self, f):
        host, narrow = f["arg"], self.narrow()
        nc = self.data.sites.get(host, {}).get("not_connected", [])
        letter, rev = f["sort"]
        pages = sorted(
            self.data.pages.get(host, []),
            key=lambda p: (SORTS[letter][1](p), p["url"]),
            reverse=rev,
        )

        def state(p, key, yes, no, engine):
            v = p[key]
            if v is None:
                return txt(NOT_CONNECTED if engine in nc else NOT_CHECKED, style="dim")
            return txt(yes if v else no, style="green" if v else "red")

        def day(v):
            return txt(v[:10] if v else "-")

        cols = [("path", False, None), ("Google", False, 16 if narrow else 22)]
        if not narrow:
            cols.append(("Google crawl", False, 12))
        cols.append(("Bing", False, 13))
        if not narrow:
            cols.append(("Bing crawl", False, 12))
        cols += [
            ("G impr" if narrow else "Google impr", True, 12),
            ("finds", True, 5),
            ("chg", False, 3),
        ]
        rows = []
        for p in pages:
            g = state(p, "g_indexed", "indexed", p["g_state"] or "not indexed", "google")
            cells = [txt(path_of(p["url"])), g]
            if not narrow:
                cells.append(day(p["g_crawled"]))
            cells.append(state(p, "b_known", "known", "unknown", "bing"))
            if not narrow:
                cells.append(day(p["b_crawled"]))
            n = len(self.data.by_place.get(cli.bare(p["url"]), []))
            impr = p["g_impressions"]
            cells += [
                txt("-" if impr is None else impr, True),
                txt(n, True),
                txt("*" if p["url"] in self.data.changed else ""),
            ]
            rows.append(
                Row(p["url"], cells, ("page", p["url"]), p["url"], host, note=p["url"])
            )
        return (
            cols,
            rows,
            "" if rows else "this site has no pages in the latest snapshot",
        )

    def changes_view(self):
        c = self.data.changes
        if c is None:
            return (
                [],
                [],
                "only one snapshot so far: nothing to compare with yet. Run indexwatch sync again in a day or two.",
            )
        narrow = self.narrow()
        cols = [
            ("kind", False, 14),
            ("site", False, 14 if narrow else 24),
            ("page", False, None),
            ("detail", False, 28 if narrow else 50),
        ]
        found = []
        for s in c["sites"]:
            for rank, (k, label, color) in enumerate(cli.KINDS):
                found += [
                    (rank, len(found), s["host"], k, label, color, e) for e in s[k]
                ]
        rows = []
        for i, (_, _, host, k, label, color, e) in enumerate(
            sorted(found, key=lambda x: x[:2])
        ):
            if k.startswith("findings_"):
                url, page = self.data.url_of(e["where"]), e["where"]
            else:
                url, page = e["url"], path_of(e["url"])
            full = detail(k, e)
            target = ("page", url) if url in self.data.by_url else None
            rows.append(
                Row(
                    str(i),
                    [txt(label, style=color), txt(host or "-"), txt(page), txt(full)],
                    target,
                    url if target else None,
                    host,
                    note=f"{label}: {e.get('url') or e['where']}  {full}",
                )
            )
        done = f"nothing changed between snapshots {c['from']['id']} and {c['to']['id']}"
        return cols, rows, "" if rows else done

    def issues_view(self):
        narrow = self.narrow()
        cols = [
            ("severity", False, 8),
            ("code", False, 24),
            ("where", False, None),
            ("finding", False, 30 if narrow else 60),
        ]
        rows = []
        for i, x in enumerate(self.data.findings):
            url = self.data.url_of(x["where"])
            target = ("page", url) if url else None
            rows.append(
                Row(
                    str(i),
                    [
                        txt(x["severity"], style=cli.SEV[x["severity"]]),
                        txt(x["code"]),
                        txt(x["where"]),
                        txt(x["finding"]),
                    ],
                    target,
                    url,
                    note=f"{x['finding']}  ->  {x['action']}",
                )
            )
        return cols, rows, "" if rows else "nothing to report"

    # ------------------------------------------------------------ the page view
    def page_text(self, url):
        d = self.data
        p = d.by_url[url]
        nc = d.sites.get(p["host"], {}).get("not_connected", [])
        out = Text()

        def line(label, value="", style=""):
            out.append(f"  {label:<14}")
            out.append(f"{value}\n", style=style)

        def head(text):
            out.append(f"{text}\n", style="bold")

        def day(value, when):  # a value read when `when` says; never checked is not "no"
            return NOT_CHECKED if when is None else (value or "-")[:10]

        def audit(value, shown=None):
            if p["a_checked"] is None:
                return NOT_CHECKED
            return "none" if value in (None, "") else shown or str(value)

        out.append(f"{url}\n", style="bold")
        title = (p["title"] or "(no title)") if p["a_checked"] else NOT_CHECKED
        out.append(f"{title}\n\n", style="dim")
        head("Google")
        g = p["g_indexed"]
        if g is None and "google" in nc:
            line("state", NOT_CONNECTED, "dim")
        else:
            if g is None:
                line("state", NOT_CHECKED, "dim")
            elif g:
                line("state", f"indexed ({p['g_state'] or 'no state given'})", "green")
            else:
                line("state", f"not indexed: {p['g_state'] or 'no state given'}", "red")
            line("last crawl", day(p["g_crawled"], p["g_checked"]))
            if p["g_canonical"] and p["g_canonical"] != url:
                line("Google chose", p["g_canonical"])
            line("we checked", p["g_checked"] or NOT_CHECKED)
        head("Bing")
        b = p["b_known"]
        if b is None and "bing" in nc:
            line("state", NOT_CONNECTED, "dim")
        else:
            if b is None:
                line("known", NOT_CHECKED, "dim")
            elif b:
                line("known since", p["b_seen"] or "-", "green")
            else:
                line("known", "no, Bing does not know this page", "red")
            line("last crawl", day(p["b_crawled"], p["b_checked"]))
            line("we checked", p["b_checked"] or NOT_CHECKED)
        head("The page")
        t, de, h1 = p["title"], p["description"], p["h1"]
        line("HTTP status", audit(p["status"]))
        line("title", audit(t, f"{len(t or '')} characters"))
        line("description", audit(de, f"{len(de or '')} characters"))
        line("canonical", audit(p["canonical"]))
        line("h1", audit(h1, f"{h1} on the page"))
        line("words", audit(p["words"]))
        line("we checked", p["a_checked"] or NOT_CHECKED)
        found = d.by_place.get(cli.bare(url), [])
        head(f"Findings ({len(found)})")
        for x in found:
            out.append(f"  {x['severity']:<8}", style=cli.SEV[x["severity"]])
            out.append(f"{x['code']}  {x['finding']}\n")
        head("History")
        for when, what in history(url):
            out.append(f"  {when}  {what}\n")
        return out

    # ------------------------------------------------------------ drawing
    def fill(self):
        """Draw the top view: the header, the table or the page, the note and the footer."""
        f = self.top
        table, page = self.query_one("#table", DataTable), self.query_one("#page")
        table.display, page.display = f["kind"] != "page", f["kind"] == "page"
        note = self.query_one("#note")
        self.rows = {}
        if f["kind"] == "page":
            self.query_one("#body").update(self.page_text(f["arg"]))
            note.update("")
            self.paint()
            page.focus()
            return
        cols, rows, empty = {
            "sites": self.sites_view,
            "pages": lambda: self.pages_view(f),
            "changes": self.changes_view,
            "issues": self.issues_view,
        }[f["kind"]]()
        needle = f["filter"].casefold()
        if needle:
            rows = [
                r
                for r in rows
                if r.pinned or needle in "  ".join(c.plain for c in r.cells).casefold()
            ]
            if not [r for r in rows if not r.pinned]:
                empty = f"nothing matches the filter '{f['filter']}'"
        self.rows = {r.key: r for r in rows}
        widths = [
            0
            if cap is None
            else min(cap, max([len(title), *(len(r.cells[i].plain) for r in rows)]))
            for i, (title, _, cap) in enumerate(cols)
        ]
        flex = max(12, self.size.width - sum(widths) - 2 * len(cols) - 2)
        caps = [flex if cap is None else cap for _, _, cap in cols]
        shown = [
            [
                c
                if len(c.plain) <= caps[i]
                else txt(
                    cut(c.plain, caps[i], cols[i][2] is None),
                    c.justify == "right",
                    c.style,
                )
                for i, c in enumerate(r.cells)
            ]
            for r in rows
        ]
        table.clear(columns=True)
        for i, (title, right, _) in enumerate(
            cols
        ):  # fixed widths: no measuring at idle
            width = max([len(title), *(len(cells[i].plain) for cells in shown)])
            table.add_column(
                Text(title, justify="right" if right else "default"),
                width=width,
                key=str(i),
            )
        for r, cells in zip(rows, shown, strict=True):
            table.add_row(*cells, key=r.key)
        if f["cursor"] in self.rows:
            table.move_cursor(row=table.get_row_index(f["cursor"]))
        self.empty = empty
        row = self.selected_row()
        note.update(Text(empty or (row.note if row else "")))
        self.paint()
        if self.mode is None:
            table.focus()

    def selected_row(self):
        table = self.query_one("#table", DataTable)
        if self.top["kind"] == "page" or not table.row_count:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return self.rows.get(key)

    def on_data_table_row_highlighted(self, event):
        row = self.rows.get(event.row_key.value)
        if row is not None:
            self.top["cursor"] = row.key
            if not self.empty:
                self.query_one("#note").update(Text(row.note))

    # ------------------------------------------------------------ moving around
    def push(self, kind, arg=None):
        self.stack.append(self.frame(kind, arg))
        self.close_line()
        self.say()
        self.fill()

    def goto(self, kind):
        del self.stack[1:]
        if kind != "sites":
            self.stack.append(self.frame(kind))
        self.close_line()
        self.say()
        self.fill()

    def on_data_table_row_selected(self, event):
        self.action_open(event.row_key.value)

    def action_open(self, key=None):
        row = self.rows.get(key) if key else self.selected_row()
        if row is None or self.top["kind"] == "page":
            return
        if row.target is None:
            if row.pinned:
                return
            self.say("that is not a page of the latest snapshot")
            return
        self.push(*row.target)

    def action_back(self):
        if self.mode:
            self.top["filter"] = "" if self.mode == "filter" else self.top["filter"]
            self.close_line()
            self.fill()
        elif self.top["filter"]:
            self.top["filter"] = ""
            self.fill()
        elif len(self.stack) > 1:
            self.stack.pop()
            self.say()
            self.fill()

    def action_sort(self, key):
        f = self.top
        if f["kind"] != "pages":
            return
        f["sort"] = (key, not f["sort"][1] if f["sort"][0] == key else SORTS[key][2])
        letter, rev = f["sort"]
        self.say(
            f"sorted by {SORTS[letter][0]}{', reversed' if rev != SORTS[letter][2] else ''}"
        )
        self.fill()

    def action_help(self):
        self.push_screen(HelpScreen())

    def check_action(self, action, parameters):
        if isinstance(self.screen, HelpScreen):
            return action in ("quit", "pop_screen")
        return True

    # ------------------------------------------------------------ the filter and the command line
    def open_line(self, mode, value=""):
        if mode == "filter" and self.top["kind"] == "page":
            self.say("nothing to filter here")
            return
        self.mode = mode
        line = self.query_one("#line", Input)
        line.display = True
        line.value = value
        line.placeholder = (
            "filter: Enter keeps it, Esc clears it"
            if mode == "filter"
            else "sites, changes, issues, q"
        )
        line.focus()

    def close_line(self):
        self.mode = None
        line = self.query_one("#line", Input)
        line.display = False
        line.value = ""

    def action_filter(self):
        self.open_line("filter", self.top["filter"])

    def action_command(self):
        self.open_line("command")

    def on_input_changed(self, event):
        if self.mode == "filter":
            self.top["filter"] = event.value
            self.fill()

    def on_input_submitted(self, event):
        mode, text = self.mode, event.value.strip().lstrip(":").strip()
        self.close_line()
        if mode == "filter":
            self.fill()
            return
        if text in VIEWS:
            self.goto(text)
        elif text in ("q", "quit"):
            self.action_quit()
        else:
            self.say(f"unknown command '{text}': try sites, changes, issues or q")
            self.fill()

    # ------------------------------------------------------------ the browser
    def current_page(self):
        f = self.top
        if f["kind"] == "page":
            return self.data.by_url[f["arg"]]
        row = self.selected_row()
        return self.data.by_url.get(row.url) if row and row.url else None

    def action_browse(self):
        p = self.current_page()
        if p:
            return self.browse(p["url"])
        row = self.selected_row()
        host = row.host if row else None
        if host is None:
            self.say("select a site or a page first")
            return
        if not host:
            self.say("this row belongs to no site, so there is nothing to open")
            return
        first = next(iter(self.data.pages.get(host, [])), None)
        self.browse((cli.origin(first["url"]) if first else f"https://{host}") + "/")

    def action_google(self):
        p = self.current_page()
        if p and p["g_link"]:
            self.browse(p["g_link"])
        else:
            self.say(
                "no Google link is stored for this page" if p else "select a page first"
            )

    def action_bing(self):
        self.browse(BING_WEBMASTER)

    def browse(self, url):
        webbrowser.open(url)
        self.say(f"opened {cut(url, 70, True)}")

    # ------------------------------------------------------------ sync
    def action_sync(self):
        if self.proc is not None:
            self.say("a sync is already running")
            return
        out = tempfile.TemporaryFile("w+")
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "indexwatch", "sync", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as e:
            out.close()
            self.say(f"cannot start the sync: {e.strerror or type(e).__name__}")
            return
        self.progress = "starting"
        self.say("sync started")
        self.paint()
        self.run_worker(
            lambda: self.watch(self.proc, out), thread=True, exit_on_error=False
        )

    def watch(self, proc, out):
        """In a thread: keep the last progress line of the child, and report how it ended."""
        try:
            for text in proc.stderr:
                if text.strip() and not self.quitting:
                    self.call_from_thread(self.set_progress, text.strip())
            code = proc.wait()
            out.seek(0)
            if not self.quitting:
                self.call_from_thread(self.synced, code, out.read())
        except RuntimeError:  # the app is already gone
            pass
        finally:
            out.close()

    def set_progress(self, text):
        # the child's line is not trusted: no control characters (ESC included) reach the terminal
        self.progress = "".join(
            c for c in text if c >= " " and not "\x7f" <= c <= "\x9f"
        )
        self.paint()

    def synced(self, code, body):
        try:
            doc = json.loads(body)
        except ValueError:
            doc = {}
        self.proc, self.progress = None, ""
        self.reload()
        if code in (0, 1):
            n = doc.get("changes", {}).get("counts", {}).get("total")
            self.say(
                "sync finished"
                + ("" if n is None else f": {n} change{'s' if n != 1 else ''}")
            )
        else:
            first = (doc.get("errors") or ["no error message"])[0]
            self.say(f"sync failed (exit {code}): {cut(first, 120)}")

    def reload(self):
        try:
            data = load()
        except SystemExit:  # cli.open_store_ro() dies when the database cannot be opened
            self.say("the history database cannot be read; showing the old data")
            return
        if data is None:
            return
        self.data = data
        while len(self.stack) > 1 and not self.still_there(self.top):
            self.stack.pop()
        self.fill()

    def still_there(self, f):
        if f["kind"] == "pages":
            return f["arg"] in self.data.sites
        return f["kind"] != "page" or f["arg"] in self.data.by_url

    def stop_child(self):
        self.quitting = True
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()

    def on_unmount(self):
        self.stop_child()

    def action_quit(self):
        self.stop_child()
        self.exit()


def run():
    """Start the UI on the stored snapshots; the exit code of `indexwatch ui`."""
    app = IndexwatchApp(load())
    try:
        app.run()
    finally:
        app.stop_child()
    return app.return_code or 0
