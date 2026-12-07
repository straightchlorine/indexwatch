"""What the terminal UI shows, without Textual: the data read from the history, and the rows, cells and text of each view."""

import json
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass, field

from rich.cells import cell_len
from rich.text import Span, Text

from indexwatch import config, diagnosis, output, snapshots, store, urltools

NARROW = 110  # below this many columns the less important columns are dropped
NOT_CHECKED = "not checked"
NOT_CONNECTED = "not connected"

# Fixed values, not names: the person's terminal theme remaps named colours. Used by the header, the frame and tui.py.
COLORS = {
    "label": "#ff9f43",  # the labels of the info block, the logo, the active crumb, the sort arrow
    "key": "#4aa3ff",  # a key in the hints and in the help
    "frame": "#4a90d9",  # the border of the main frame and of the help
    "name": "#5fd7ff",  # the view in the frame title
    "count": "#ffdfaf",  # the number of rows in the frame title
    "subject": "#ff5fd7",  # the site or the page in the frame title
    "cursor": "#5fd7ff",  # the row under the cursor
    "command": "#5fd7ff",  # the border of the command line
    "filter": "#2e8b57",  # the border of the filter line
    "chip": "#4682b4",  # a crumb that is not the view on screen
    "warn": "#ffaf5f",
    "error": "#ff5f5f",
    "good": "#5fd75f",
    "ok_bg": "#2e7d32",  # the background of "sync finished"
    "fail_bg": "#c62828",  # the background of "sync failed"
    "muted": "#8a8a8a",
}
COLORS["chip_active"] = COLORS["label"]

HINTS = {  # view: [(key, what it does)]
    "sites": [
        ("enter", "open"),
        ("/", "filter"),
        (":", "view"),
        ("r", "sync"),
        ("?", "help"),
        ("q", "quit"),
    ],
    "pages": [
        ("enter", "open"),
        ("esc", "back"),
        ("/", "filter"),
        ("G/B/I/U", "sort"),
        ("?", "help"),
    ],
    "page": [
        ("esc", "back"),
        ("o", "open"),
        ("g", "Google"),
        ("b", "Bing"),
        ("?", "help"),
    ],
    "changes": [
        ("enter", "open page"),
        ("esc", "back"),
        ("/", "filter"),
        ("o", "open"),
        ("?", "help"),
    ],
    "issues": [
        ("enter", "open"),
        ("esc", "back"),
        ("/", "filter"),
        ("o", "open"),
        ("?", "help"),
    ],
}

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
    # errors, warnings and infos of all findings
    counts: dict = field(default_factory=dict)
    groups: list = field(
        default_factory=list
    )  # the groups of `issues`, each with its members
    answers: dict = field(
        default_factory=dict
    )  # page url -> the stored Google answer of its last lookup
    by_place: dict = field(default_factory=lambda: defaultdict(list))
    changed: set = field(default_factory=set)
    places: dict = field(default_factory=dict)

    def url_of(self, place):
        """The page of the snapshot that a finding's place names, or None."""
        return self.places.get(place)


def load():
    """The data for the UI, or None when there is no finished snapshot."""
    conn = config.open_store_ro()
    try:
        snap, newer = snapshots.latest_snapshot(conn)
        if snap is None:
            return None

        done = store.finished_snapshots(conn)
        status = snapshots.status_doc(conn, snap, newer)
        changes = snapshots.changes_doc(conn, done[1], snap) if len(done) > 1 else None

        pages = defaultdict(list)
        for p in store.pages(conn, snap["id"]):
            pages[p["host"]].append(p)

        sites = store.sites(conn, snap["id"])
        doc = snapshots.issues_doc(
            conn, snap, done[1] if len(done) > 1 else None, sites, members=True
        )

        answers = store.answers(
            conn,
            [
                (p["url"], p["g_checked"])
                for ps in pages.values()
                for p in ps
                if p["g_checked"]
            ],
        )
    finally:
        conn.close()

    d = Data(
        snap,
        newer,
        status,
        changes,
        sites,
        pages,
        doc["findings"],
        {p["url"]: p for ps in pages.values() for p in ps},
        # the total row counts as the site rows do: the findings no root cause explains, plus those of no site
        {
            s: sum(x["severity"] == s and not x.get("under") for x in doc["findings"])
            for s in doc["counts"]
        },
        doc["groups"],
        answers,
    )

    d.places = {urltools.bare(u): u for u in d.by_url}
    for f in d.findings:
        d.by_place[f["where"]].append(f)

    for s in changes["sites"] if changes else []:
        d.changed.update(
            e["url"] for k, _, _ in snapshots.KINDS for e in s[k] if "url" in e
        )

    return d


def history(url):
    """[(when, text)] for one page, newest first: the first snapshot it appeared in, and every
    snapshot in which it differed from the one before."""
    conn = config.open_store_ro()
    try:
        done = list(reversed(store.finished_snapshots(conn)))
        rows, found = store.page_history(conn, url)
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
                **snapshots.diff_pages({url: before}, {url: now}),
                **snapshots.diff_findings(found.get(prev, []), found.get(s["id"], [])),
            }
            what = "; ".join(
                f"{label} {detail(k, e)}".strip()
                for k, label, _ in snapshots.KINDS
                for e in d[k]
            )

        seen = seen or bool(now)
        if what:
            lines.append((store.minute(s["finished"]), what))
        prev = s["id"]

    return lines[::-1]


def detail(kind, e):
    """The text of one change entry without the label and without the URL."""
    if kind.startswith("findings_"):
        return f"{e['severity']} {e['code']}"
    if kind == "canonical_changed":
        # the old and the new canonical are URLs: decode them before clipping, or the clip can cut an escape in half
        a, b = (
            snapshots.clip(output.readable(urltools.bare(e[v]))) for v in ("old", "new")
        )
        return f"{a} -> {b}"

    text = Text.from_markup(snapshots.change_text(kind, e)).plain
    bare = urltools.bare(e["url"])

    return text.removeprefix(output.readable(bare)).removeprefix(bare).strip()


def path_of(url):
    """The path and query of a URL as a person reads it: "/t/1984%E2%80%9385" shows as "/t/1984–85"."""
    p = urllib.parse.urlsplit(url)
    return output.readable((p.path or "/") + (f"?{p.query}" if p.query else ""))


def take(chars, n):
    """The first characters of `chars` that fit in n terminal cells."""
    out, used = [], 0
    for c in chars:
        used += cell_len(c)
        if used > n:
            break
        out.append(c)

    return "".join(out)


def cut(text, n, middle=False):
    """The text shortened with "..." to at most n terminal cells; `middle` keeps both ends."""
    if cell_len(text) <= n:
        return text
    if not middle:
        return take(text, max(n - 3, 0)) + "..."
    n = max(n - 3, 2)
    return take(text, n - n // 2) + "..." + take(reversed(text), n // 2)[::-1]


def txt(value, right=False, style=""):
    """A table cell: one line, without the control characters that stored text may hold."""
    return Text(
        output.printable(str(value)),
        style=style,
        justify="right" if right else "default",
        no_wrap=True,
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
    group: str | None = (
        None  # in the issues view: the id of the group the row heads or belongs to
    )
    head: bool = False  # the row heads its group: Enter opens or closes it
    link: str | None = None  # the Search Console page of the row, for g

    def __post_init__(self):
        self.note = output.printable(self.note)


# ---------------------------------------------------------------- the rows of each view
# Each view returns (columns, rows, note): columns = [(title, right-aligned, width cap or None)],
# note = what to say under the table when there are no rows.
def view_rows(data, frame, narrow):
    """The rows of the view that the frame of the UI is showing."""
    kind = frame["kind"]
    if kind == "sites":
        return sites_rows(data, narrow)
    if kind == "pages":
        return pages_rows(data, frame["arg"], frame["sort"], narrow)
    if kind == "changes":
        return changes_rows(data, narrow)
    return issues_rows(data, narrow, frame["open"] if not frame["filter"] else None)


def sites_rows(data, narrow):
    changes = data.changes
    per = {s["host"]: s for s in changes["sites"]} if changes else {}

    all_rows = [*data.status["sites"], data.status["total"]]
    hide = {
        e
        for e in ("google", "bing")
        if all(e in row_not_connected(data, r) for r in all_rows)
    }

    cols = [("site", False, None), ("pages", True, 8)]
    cols += [
        (output.tag(e, w), False, 32)
        for e, w in (("google", "indexed"), ("bing", "known"))
        if e not in hide
    ]
    cols.append(("err/warn", True, 9))

    if not narrow:
        cols += [
            (output.tag(e, "impr"), True, 14)
            for e in ("google", "bing")
            if e not in hide
        ]

    cols.append(("changes" if narrow else "changes since previous", False, None))

    rows = [site_row(data, r, per, narrow, hide) for r in all_rows]

    note = "" if rows[:-1] else "no sites in this snapshot"
    if changes is None and not note:
        note = (
            "only one snapshot so far: the changes column fills in after the next sync"
        )

    return cols, rows, note


def row_not_connected(data, r):
    """The engines without credentials for a row of the status: the whole account for the total."""
    if r is data.status["total"]:
        return data.status["not_connected"]
    return data.sites.get(r["host"], {}).get("not_connected", [])


def zero_dim(n, right=True):
    """A count as a cell, dim when it is 0."""
    return txt(n, right, output.STYLE["muted"] if n == 0 else "")


def site_row(data, r, per, narrow, hide=()):
    """The row of a site of the status, or of its total; `hide` names the engines whose columns are not drawn."""
    total = r is data.status["total"]
    host = r["host"]
    nc = row_not_connected(data, r)
    f = data.counts if total else r["findings"]
    engines = [e for e in ("google", "bing") if e not in hide]

    cells = [
        txt("total" if total else host, style=output.STYLE["strong"] if total else ""),
        txt(r["pages"], True),
        *(engine_cell(r, e, nc) for e in engines),
        err_warn_cell(f["error"], f["warning"]),
    ]

    if not narrow:
        cells += [impressions_cell(r, e, nc) for e in engines]
    cells.append(
        txt(site_changes(data.changes, per, host, total) if data.changes else "")
    )

    return Row(
        "total" if total else host,
        cells,
        None if total else ("pages", host),
        host=None if total else host,
        pinned=total,
    )


def err_warn_cell(errors, warnings):
    """errors/warnings, each part dim when it is 0."""
    cell = Text(justify="right", no_wrap=True)
    for n, sep in ((errors, "/"), (warnings, "")):
        cell.append(str(n), style=output.STYLE["muted"] if n == 0 else "")
        cell.append(sep)
    return cell


def engine_cell(r, e, nc):
    markup = snapshots.coverage(r, e)
    if not markup:
        return txt(NOT_CONNECTED if e in nc else "-", style=output.STYLE["muted"])

    cell = Text.from_markup(markup, justify="default")

    # Textual has no console theme: the palette's names become its values
    cell.spans = [
        Span(s.start, s.end, output.STYLE.get(str(s.style), s.style)) for s in cell.spans
    ]
    return cell


def impressions_cell(r, e, nc):
    v = r[f"{e}_impressions"]
    return txt(NOT_CONNECTED if v is None and e in nc else "-" if v is None else v, True)


def site_changes(changes, per, host, total):
    """What changed for the site since the previous snapshot, or for all sites when `total`."""
    if total:
        c = changes["counts"]
        return changes_text(
            changes,
            host,
            c["google_lost"] + c["bing_lost"],
            c["pages_added"],
            c["total"],
        )

    s = per.get(host)
    if s is None:
        return changes_text(changes, host, 0, 0, 0)

    lost = len(s["google_lost"]) + len(s["bing_lost"])
    return changes_text(changes, host, lost, len(s["pages_added"]), s["count"])


def changes_text(changes, host, lost, new, total):
    if host in changes["new_sites"]:
        return "new site"
    bits = ((lost, "lost"), (new, "new"), (total - lost - new, "other"))
    return ", ".join(f"{n} {w}" for n, w in bits if n) or "-"


def pages_rows(data, host, sort, narrow):
    nc = data.sites.get(host, {}).get("not_connected", [])
    letter, rev = sort
    pages = sorted(
        data.pages.get(host, []),
        key=lambda p: (SORTS[letter][1](p), p["url"]),
        reverse=rev,
    )

    google, bing = "google" not in nc, "bing" not in nc

    cols = [("path", False, None)]
    if google:
        cols.append(("Google", False, 16 if narrow else 22))
        if not narrow:
            cols.append(("Google crawl", False, 12))
    if bing:
        cols.append(("Bing", False, 13))
        if not narrow:
            cols.append(("Bing crawl", False, 12))

    if google:
        cols.append((output.tag("google", "impr"), True, 12))
    cols += [("finds", True, 5), ("changed", False, 7)]

    rows = []
    for p in pages:
        cells = [txt(path_of(p["url"]))]
        if google:
            cells.append(
                state_cell(
                    p,
                    "g_indexed",
                    "indexed",
                    diagnosis.short_state(p["g_state"])
                    if p["g_state"]
                    else "not indexed",
                    "google",
                    nc,
                )
            )
            if not narrow:
                cells.append(day_cell(p["g_crawled"]))
        if bing:
            cells.append(state_cell(p, "b_known", "known", "unknown", "bing", nc))
            if not narrow:
                cells.append(day_cell(p["b_crawled"]))

        n = len(data.by_place.get(urltools.bare(p["url"]), []))
        impr = p["g_impressions"]
        if google:
            cells.append(txt("-" if impr is None else impr, True))
        cells += [
            zero_dim(n),
            txt("yes" if p["url"] in data.changed else ""),
        ]

        rows.append(
            Row(
                p["url"],
                cells,
                ("page", p["url"]),
                p["url"],
                host,
                note=output.readable(p["url"]),
            )
        )

    return cols, rows, "" if rows else "this site has no pages in the latest snapshot"


def state_cell(p, key, yes, no, engine, nc):
    v = p[key]
    if v is None:
        return txt(
            NOT_CONNECTED if engine in nc else NOT_CHECKED, style=output.STYLE["muted"]
        )
    return txt(yes if v else no, style=output.STYLE["good" if v else "unsure"])


def day_cell(v):
    return txt(v[:10] if v else "-")


def changes_rows(data, narrow):
    c = data.changes
    if c is None:
        return (
            [],
            [],
            "only one snapshot so far: nothing to compare with yet. Run indexwatch sync again in a day or two.",
        )

    cols = [
        ("kind", False, 14),
        ("site", False, 14 if narrow else 24),
        ("page", False, None),
        ("detail", False, 28 if narrow else 50),
    ]

    found = []
    for s in c["sites"]:
        for rank, (k, label, color) in enumerate(snapshots.KINDS):
            found += [(rank, len(found), s["host"], k, label, color, e) for e in s[k]]

    rows = []
    for i, (_, _, host, k, label, color, e) in enumerate(
        sorted(found, key=lambda x: x[:2])
    ):
        if k.startswith("findings_"):
            url, page = data.url_of(e["where"]), output.readable(e["where"])
        else:
            url, page = e["url"], path_of(e["url"])

        full = detail(k, e)
        target = ("page", url) if url in data.by_url else None

        rows.append(
            Row(
                str(i),
                [
                    txt(label, style=output.STYLE[color]),
                    txt(host or "-"),
                    txt(page),
                    txt(full),
                ],
                target,
                url if target else None,
                host,
                note=f"{label}: {output.readable(e.get('url') or e['where'])}  {full}",
            )
        )

    done = f"nothing changed between snapshots {c['from']['id']} and {c['to']['id']}"
    return cols, rows, "" if rows else done


def issues_rows(data, narrow, opened=None):
    """The issues view: a row for each group (+ closed, - open), and under an open group a row for each of its
    members, then the groups its root cause explains. `opened` is the set of open group ids, None for all of
    them (a filter is typed). Only the groups that are open get member rows built."""
    cols = [
        ("", False, 1),
        ("sev", False, 4),
        ("site", False, 14 if narrow else None),
        ("group", False, None),
        ("count", True, 6),
        ("change", False, 6),
    ]

    kids = defaultdict(list)
    for g in data.groups:
        if g["under"]:
            kids[g["under"]].append(g)

    rows = []

    def add(g, indent):
        open_ = opened is None or g["id"] in opened
        rows.append(group_row(g, open_, indent))
        if open_:
            for i, m in enumerate(g.get("members") or g["examples"]):
                rows.append(member_row(data, g, i, m, indent))
            for k in kids.get(g["id"], []):
                add(k, indent + "  ")

    for g in data.groups:
        if not g["under"]:
            add(g, "")

    return cols, rows, "" if rows else "nothing to report"


def group_row(g, open_, indent):
    """The row of a group: its reason (or what the code is) and URL pattern, its count and how it changed."""
    label = g["reason"] or output.CODES.get(g["code"], g["code"])
    if g["pattern"]:
        label += f": {g['pattern']}"
    elif g["kind"] == "report" and g["validation"]:
        label += f" ({g['validation']})"

    return Row(
        g["id"],
        [
            txt("-" if open_ else "+"),
            txt(output.LABELS[g["severity"]], style=output.STYLE[g["severity"]]),
            txt(g["site"] or "-"),
            txt(f"{indent}{label}"),
            txt(g["count"], True),
            txt(output.trend(g["previous"], g["change"])),
        ],
        host=g["site"] or None,
        note=f"{label}: {output.count_text(g)}"
        + (f"  ->  fix: {g['action']}" if g["action"] else ""),
        group=g["id"],
        head=True,
        link=g["link"],
    )


def member_row(data, g, i, m, indent):
    """The row of one member of a group: where it is and what is said about it; Enter opens its page."""
    url = data.url_of(urltools.bare(m["where"]))

    # a report's URLs have a scheme; short_place decodes the escapes already
    where = output.short_place(urltools.bare(m["where"]), g["site"])

    return Row(
        f"{g['id']}:{i}",
        [
            txt(""),
            txt(output.LABELS[g["severity"]], style=output.STYLE[g["severity"]]),
            txt(""),
            txt(f"{indent}  {where}" + (f"  {m['detail']}" if m["detail"] else "")),
            txt(""),
            txt(""),
        ],
        ("page", url) if url else None,
        url,
        note=f"{m['detail'] or output.readable(m['where'])}  ->  {g['action']}",
        group=g["id"],
        link=m["link"],
    )


def filter_rows(rows, text, empty):
    """(the rows that contain the filter text, the note): pinned rows always stay. In a grouped view a group
    stays with all its rows when its own row has the text, and its row stays when one of its rows has."""
    needle = text.casefold()
    if not needle:
        return rows, empty

    def has(r):
        return needle in "  ".join(c.plain for c in r.cells).casefold()

    named = {r.group for r in rows if r.head and has(r)}
    holding = {r.group for r in rows if r.group and has(r)}

    rows = [
        r
        for r in rows
        if r.pinned or has(r) or r.group in named or (r.head and r.group in holding)
    ]

    if not [r for r in rows if not r.pinned]:
        empty = f"nothing matches the filter '{text}'"

    return rows, empty


def fit_cells(cols, rows, columns):
    """The cells of the rows, cut to the width of their column. A column without a cap is flexible: the last one gets
    what the others leave (not less than its header, or 12 cells when it is not the last column), and is cut in the
    middle with "...". An earlier one keeps its longest text, up to 40 cells. Any other text that must be cut loses
    its end to "…"."""
    count = len(cols)
    flexible = [i for i, (_, _, cap) in enumerate(cols) if cap is None]

    heads = [
        Text.from_markup(title).cell_len for title, _, _ in cols
    ]  # a title is markup (an engine tag)
    natural = [
        max([heads[i], *(cell_len(r.cells[i].plain) for r in rows)])
        for i in range(count)
    ]
    widths = [
        natural[i] if cap is None else min(cap, natural[i])
        for i, (_, _, cap) in enumerate(cols)
    ]

    if flexible:
        last, early = flexible[-1], flexible[:-1]
        room = (
            columns
            - 2 * count
            - 2
            - sum(w for i, w in enumerate(widths) if i not in flexible)
        )

        floor = heads[last] if last == count - 1 else max(12, heads[last])
        budget = room - floor
        for i in early:
            widths[i] = min(natural[i], 40, max(heads[i], budget))
            budget -= widths[i]

        widths[last] = max(floor, room - sum(widths[i] for i in early))

    def fit(i, c):
        if cell_len(c.plain) <= widths[i]:
            return c

        text = c.plain
        if flexible and i == flexible[-1]:
            cut_text = cut(text, widths[i], True)
        else:
            cut_text = take(text, max(widths[i] - 1, 0)) + "…"

        return txt(cut_text, c.justify == "right", c.style)

    return [[fit(i, c) for i, c in enumerate(r.cells)] for r in rows]


# ---------------------------------------------------------------- the page view, the header, a finished sync
def page_text(data, url):
    """The page view: the Google, Bing and audit facts of one page, its findings and its history."""
    p = data.by_url[url]
    nc = data.sites.get(p["host"], {}).get("not_connected", [])
    out = Text()

    out.append(f"{output.readable(url)}\n", style=output.STYLE["strong"])
    title = (p["title"] or "(no title)") if p["a_checked"] else NOT_CHECKED
    out.append(f"{output.printable(title)}\n\n", style=output.STYLE["muted"])

    out.append("Google\n", style=output.STYLE["strong"])
    g = p["g_indexed"]
    if g is None and "google" in nc:
        page_line(out, "state", NOT_CONNECTED, output.STYLE["muted"])
    else:
        google_lines(out, p, url, console_link(data, p), data.answers.get(url))

    out.append("Bing\n", style=output.STYLE["strong"])
    if p["b_known"] is None and "bing" in nc:
        page_line(out, "state", NOT_CONNECTED, output.STYLE["muted"])
    else:
        bing_lines(out, p)

    out.append("The page\n", style=output.STYLE["strong"])
    audit_lines(out, p)

    found = data.by_place.get(urltools.bare(url), [])
    out.append(f"Findings ({len(found)})\n", style=output.STYLE["strong"])
    for x in found:
        out.append(f"  {x['severity']:<8}", style=output.STYLE[x["severity"]])
        out.append(output.printable(f"{x['code']}  {x['finding']}") + "\n")

        if x.get("detail") and x["detail"] != x["finding"]:
            out.append(output.printable(f"    {x['detail']}") + "\n")

        out.append(
            output.printable(f"    fix: {x['action']}") + "\n",
            style=output.STYLE["muted"],
        )

    out.append("History\n", style=output.STYLE["strong"])
    for when, what in history(url):
        out.append(f"  {when}  {output.printable(what)}\n")

    return out


def page_line(out, label, value="", style=""):
    out.append(f"  {label:<14}")
    out.append(f"{output.printable(value)}\n", style=style)


def checked_day(value, when):
    """A value read when `when` says; never checked is not "no"."""
    return NOT_CHECKED if when is None else (value or "-")[:10]


def console_link(data, p):
    """The Search Console page of a page: from its stored answer, else the link kept with its row, else None."""
    answer = data.answers.get(p["url"]) or {}
    return answer.get("inspectionResultLink") or p["g_link"]


def google_lines(out, p, url, link, answer=None):
    """The Google facts of a page: its columns, then what the stored answer of the last lookup adds: Search
    Console's page for the URL, the canonicals, how Google crawled it, the sitemaps and the pages that link."""
    g = p["g_indexed"]
    if g is None:
        page_line(out, "state", NOT_CHECKED, output.STYLE["muted"])
    elif g:
        page_line(
            out,
            "state",
            f"indexed ({p['g_state'] or 'no state given'})",
            output.STYLE["good"],
        )
    else:
        page_line(
            out,
            "state",
            f"not indexed: {p['g_state'] or 'no state given'}",
            output.STYLE["unsure"],
        )

    page_line(out, "last crawl", checked_day(p["g_crawled"], p["g_checked"]))
    if p["g_canonical"] and p["g_canonical"] != url:
        page_line(out, "Google chose", output.readable(p["g_canonical"]))

    page_line(out, "we checked", p["g_checked"] or NOT_CHECKED)
    idx = (answer or {}).get("indexStatusResult") or {}

    if link:
        page_line(out, "console link", link)
    if idx.get("userCanonical"):
        page_line(out, "you declared", output.readable(idx["userCanonical"]))
    if idx.get("crawledAs"):
        page_line(out, "crawled as", idx["crawledAs"].capitalize())

    page_list(out, "sitemaps", idx.get("sitemap"))
    page_list(out, "referred by", idx.get("referringUrls"))


def page_list(out, label, values, shown=3):
    """A line for a list of what Google names: the first few, and how many more there are."""
    if values:
        more = f" (and {len(values) - shown} more)" if len(values) > shown else ""
        page_line(
            out, label, ", ".join(output.readable(v) for v in values[:shown]) + more
        )


def bing_lines(out, p):
    b = p["b_known"]
    if b is None:
        page_line(out, "known", NOT_CHECKED, output.STYLE["muted"])
    elif b:
        page_line(out, "known since", p["b_seen"] or "-", output.STYLE["good"])
    else:
        page_line(
            out, "known", "no, Bing does not know this page", output.STYLE["unsure"]
        )

    page_line(out, "last crawl", checked_day(p["b_crawled"], p["b_checked"]))
    page_line(out, "we checked", p["b_checked"] or NOT_CHECKED)


def audit_lines(out, p):
    def checked(value, shown=None):
        if p["a_checked"] is None:
            return NOT_CHECKED
        return "none" if value in (None, "") else shown or str(value)

    t, de, h1 = p["title"], p["description"], p["h1"]
    page_line(out, "HTTP status", checked(p["status"]))
    page_line(out, "title", checked(t, f"{len(t or '')} characters"))
    page_line(out, "description", checked(de, f"{len(de or '')} characters"))
    page_line(
        out, "canonical", checked(p["canonical"], output.readable(p["canonical"] or ""))
    )
    page_line(out, "h1", checked(h1, f"{h1} on the page"))
    page_line(out, "words", checked(p["words"]))
    page_line(out, "we checked", p["a_checked"] or NOT_CHECKED)


def crumb_names(stack, data):
    """The names of the views that are open, outermost first: one chip each in the crumbs line."""
    names = []
    for f in stack:
        if f["kind"] == "pages":
            names.append(f["arg"])
        elif f["kind"] == "page":
            names.append(cut(path_of(f["arg"]), 40, True))
        elif f["kind"] == "changes" and data.changes:
            c = data.changes
            names.append(f"changes (snapshot {c['from']['id']} to {c['to']['id']})")
        else:
            names.append(f["kind"])

    return [output.printable(n) for n in names]


def crumbs(stack, data):
    """The path of the views that are open, as text."""
    return " > ".join(crumb_names(stack, data))


def crumb_text(stack, data):
    """The crumbs line: a chip for each open view, the last one (the view on screen) in the active colour."""
    names, line = crumb_names(stack, data), Text(no_wrap=True)
    for i, name in enumerate(names):
        color = COLORS["chip_active" if i == len(names) - 1 else "chip"]
        line.append(f" <{name}> ", style=f"bold black on {color}")
        line.append(" ")

    return line


def warning_rows(data):
    """[(label, value)] of what is wrong with the data on screen: engines without credentials, a sync that left a snapshot open."""
    rows = [(n.capitalize(), NOT_CONNECTED) for n in data.status["not_connected"]]
    if data.newer:
        rows.append(
            (
                "Sync",
                f"running (snapshot {data.newer})"
                if data.status["sync_running"]
                else f"interrupted (snapshot {data.newer}), press r",
            )
        )

    return rows


def info_rows(data):
    """[(label, value text)] of the info block: the snapshot, when it was taken, the traffic dates, the sites, then
    the warnings. They share the five rows of the header: with more than one warning, the last row holds them all."""
    s, t = data.snap, data.status
    traffic = Text()
    for i, (engine, letter) in enumerate((("google", "G"), ("bing", "B"))):
        traffic.append(f"{'  ' if i else ''}{letter}", style=output.TAG_STYLES[engine])
        traffic.append(f" {t['through'][engine] or '-'}")

    rows = [
        ("Snapshot", Text(f"{s['id']} ({snapshots.ago(s['finished'])})")),
        ("Taken", Text(f"{store.minute(s['finished'])} UTC")),
        ("Traffic", traffic),
        ("Sites", Text(f"{len(t['sites'])} tracked")),
    ]

    warnings = warning_rows(data)
    if len(warnings) == 1:
        rows.append((warnings[0][0], Text(warnings[0][1], style=COLORS["warn"])))
    elif warnings:
        joined = "; ".join(f"{label} {value}" for label, value in warnings)
        rows.append(("Warnings", Text(joined, style=COLORS["warn"])))

    return rows


def info_text(data, width):
    """The info block: label and value on each row, the labels in the label colour, the values bold, each row cut to `width`."""
    rows = info_rows(data)
    pad = max(cell_len(label) for label, _ in rows) + 3
    lines = []
    for label, value in rows:
        line = Text(no_wrap=True)
        line.append(f"{label}:".ljust(pad), style=COLORS["label"])
        value.stylize(output.STYLE["strong"], 0, len(value))
        line.append_text(value)
        line.truncate(width, overflow="ellipsis")
        lines.append(line)

    return Text("\n").join(lines)


def info_width(data, columns):
    """The width of the info block: 38, wider for a long warning (up to 46), and narrower on a small terminal."""
    rows = info_rows(data)
    pad = max(cell_len(label) for label, _ in rows) + 3
    wanted = max(cell_len(value.plain) for _, value in rows) + pad
    return max(30, min(max(38, min(wanted, 46)), columns - 28))


def hint_text(kind, width, rows=5, gap=3):
    """The key hints of a view as `<key> label`: down a column of at most `rows` hints, then the next column, the
    keys of a column padded to its widest. Cut to `width`."""
    hints = HINTS[kind]
    columns = [hints[i : i + rows] for i in range(0, len(hints), rows)]
    lines = [Text(no_wrap=True) for _ in range(min(rows, len(hints)))]

    for n, column in enumerate(columns):
        keys = [f"<{k}>" for k, _ in column]
        key_width = max(cell_len(k) for k in keys) + 1
        label_width = max(cell_len(label) for _, label in column)
        last = n == len(columns) - 1

        for line, key, (_, label) in zip(lines, keys, column, strict=False):
            line.append(key.ljust(key_width), style=f"bold {COLORS['key']}")
            line.append(
                label.ljust(0 if last else label_width + gap),
                style=output.STYLE["muted"],
            )

    for line in lines:
        line.truncate(width, overflow="ellipsis")

    return Text("\n").join(lines)


def frame_title(data, frame, rows):
    """The title in the border of the main frame: the view, what it is about and how many rows it shows (the total
    row and the members of a group are not counted), then the filter, in reverse. The frame pads it with a space on
    each side. A Text, not markup: a "[" from a path, a host or the filter stays text in every Textual version."""
    kind, arg = frame["kind"], frame["arg"]
    shown = [r for r in rows if not r.pinned and (r.head or kind != "issues")]
    count = len(shown)

    title = Text()
    title.append(
        {"sites": "Sites", "pages": "Pages", "page": "Page"}.get(kind, kind.title()),
        style=f"bold {COLORS['name']}",
    )

    if kind == "page":
        title.append(f"({output.printable(cut(path_of(arg), 40, True))})")
    elif kind == "pages":
        title.append("(")
        title.append(output.printable(arg), style=f"bold {COLORS['subject']}")
        title.append(")")

    if kind != "page":
        unit = (
            output.plural(count, "group")[len(str(count)) :] if kind == "issues" else ""
        )
        title.append("[")
        title.append(f"{count}{unit}", style=f"bold {COLORS['count']}")
        title.append("]")

    if frame["filter"]:
        title.append(" </")
        title.append(output.printable(frame["filter"]), style="reverse")
        title.append(">")

    return title


def home_url(data, host):
    """The home page of a site: the origin of its first page, else https://host/."""
    first = next(iter(data.pages.get(host, [])), None)
    return (urltools.origin(first["url"]) if first else f"https://{host}") + "/"


def sync_message(code, body):
    """What to tell the person when the sync they started has ended with this exit code and JSON output."""
    try:
        doc = json.loads(body)
    except ValueError:
        doc = {}

    changes = doc.get("changes")
    n = (changes or {}).get("counts", {}).get("total")
    count = "" if n is None else output.plural(n, "change")
    first = cut(output.printable((doc.get("errors") or ["no error message"])[0]), 120)

    if code in (0, 1):
        return ": ".join(x for x in ("sync finished", count) if x)

    # the snapshot is stored; an API call failed
    if code == 3 and changes is not None:
        return ": ".join(x for x in ("sync finished with errors", count, first) if x)

    return f"sync failed (exit {code}): {first}"
