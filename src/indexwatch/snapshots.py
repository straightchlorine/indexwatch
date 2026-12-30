"""The `changes`, `status` and `issues` commands, which read the history database."""

import collections
import datetime
import urllib.parse

from rich.markup import escape

from indexwatch import (
    config,
    diagnosis,
    google_api,
    output,
    report_view,
    store,
    urltools,
    web,
)


def not_connected_findings(names):
    """Return one info finding for each engine in `names` that was not connected."""
    f = []
    if "bing" in names:
        f.append(
            output.fnd(
                "bing-not-connected",
                "info",
                "Bing",
                "-",
                "Bing was not connected: no Bing crawl or sitemap data in this snapshot",
                config.one_line(config.bing_how()),
            )
        )

    if "google" in names:
        f.append(
            output.fnd(
                "google-not-connected",
                "info",
                "Google",
                "-",
                "Google was not connected: no Search Console data in this snapshot",
                config.one_line(config.google_how()),
            )
        )

    return f


# The kinds of change as (key, label, style name), worst news first.
KINDS = (
    ("google_lost", "Google lost", "bad"),
    ("bing_lost", "Bing lost", "bad"),
    ("status_changed", "status", "unsure"),
    ("pages_removed", "removed", "bad"),
    ("findings_appeared", "new finding", "bad"),
    ("google_state_changed", "Google state", "unsure"),
    ("title_changed", "title", "unsure"),
    ("canonical_changed", "canonical", "unsure"),
    ("pages_added", "added", "good"),
    ("google_gained", "Google gained", "good"),
    ("bing_gained", "Bing gained", "good"),
    ("findings_resolved", "resolved", "good"),
)
TRAFFIC = (  # (engine, measure, page column)
    ("google", "impressions", "g_impressions"),
    ("google", "clicks", "g_clicks"),
    ("bing", "impressions", "b_impressions"),
    ("bing", "clicks", "b_clicks"),
)
CONDENSE = (
    3  # findings of one code and URL pattern: more than this many are shown as one line
)
NO_SNAPSHOT = (
    "no snapshot yet. Run: indexwatch sync\n"
    "Nothing connected yet? indexwatch doctor says what to do (indexwatch check SITE needs no account)"
)


def moved(o, n, col):
    """Return True when column `col` changed between rows `o` and `n`.

    Most columns count only when both rows have a value. The audit columns count when both snapshots audited the page,
    because no value (no canonical tag) is a real answer. Title and canonical are skipped for a page that did not answer 200.
    """
    if col in AUDIT_COLUMNS:
        if col != "status" and not (not_failing(o) and not_failing(n)):
            return False
        return bool(o["a_checked"] and n["a_checked"]) and o[col] != n[col]
    return o[col] is not None and n[col] is not None and o[col] != n[col]


AUDIT_COLUMNS = ("status", "title", "canonical")


def not_failing(row):
    """Return True when the page answered 200 or its status is unknown."""
    return row["status"] in (None, 200)


def diff_pages(old, new):
    """Return the page changes between two {url: row} dicts, grouped by kind."""
    d = {k: [] for k, _, _ in KINDS}
    for url in sorted(old.keys() - new.keys()):
        d["pages_removed"].append({"url": url})

    for url, n in new.items():
        o = old.get(url)
        if o is None:
            d["pages_added"].append(
                {
                    "url": url,
                    "google_indexed": n["g_indexed"],
                    "google_state": n["g_state"],
                    "bing_known": n["b_known"],
                }
            )
            continue

        if moved(o, n, "g_indexed"):
            d["google_gained" if n["g_indexed"] else "google_lost"].append(
                {"url": url, "state": n["g_state"]}
            )
        elif moved(o, n, "g_state"):
            d["google_state_changed"].append(
                {"url": url, "old": o["g_state"], "new": n["g_state"]}
            )

        if moved(o, n, "b_known"):
            d["bing_gained" if n["b_known"] else "bing_lost"].append({"url": url})

        for col, kind in (
            ("status", "status_changed"),
            ("title", "title_changed"),
            ("canonical", "canonical_changed"),
        ):
            if moved(o, n, col):
                d[kind].append({"url": url, "old": o[col], "new": n[col]})

    return d


def unpaired(fs, others):
    """Return the findings of `fs` without a partner of the same text in `others`, using each partner once."""
    free, rest = [x["finding"] for x in others], []
    for x in fs:
        if x["finding"] in free:
            free.remove(x["finding"])
        else:
            rest.append(x)

    return rest


def diff_findings(old, new):
    """Return the findings that appeared and that were resolved.

    Findings are grouped by code, place and severity. Within a group, findings with the same text are paired first,
    and the rest are paired by position, so a changing text (a counter) is no difference.
    """

    def keyed(fs):
        found = {}
        for x in fs:
            found.setdefault((x["code"], x["where"], x["severity"]), []).append(
                {k: x[k] for k in ("code", "severity", "where", "finding")}
            )
        return found

    o, n = keyed(old), keyed(new)
    appeared, resolved = [], []
    for k in sorted(o.keys() | n.keys()):
        before, after = o.get(k, []), n.get(k, [])
        before, after = unpaired(before, after), unpaired(after, before)
        appeared += after[len(before) :]
        resolved += before[len(after) :]

    return {"findings_appeared": appeared, "findings_resolved": resolved}


def total(rows, col):
    """Return the sum of a column over the rows that have a value, or None when none has."""
    v = [r[col] for r in rows if r[col] is not None]
    return sum(v) if v else None


def traffic_totals(old, new):
    """Return {engine: {measure: {old, new, diff}}} summed over a site's pages, with None for a side without numbers."""
    t = {"google": {}, "bing": {}}
    for engine, measure, col in TRAFFIC:
        a, b = total(old, col), total(new, col)
        t[engine][measure] = {
            "old": a,
            "new": b,
            "diff": None if a is None or b is None else b - a,
        }

    return t


def is_worse(site):
    """Return True when a site lost indexing, a page stopped answering 200, or a new error or warning appeared."""
    return bool(
        site["google_lost"]
        or site["bing_lost"]
        or any(e["old"] == 200 for e in site["status_changed"])
        or any(f["severity"] in ("error", "warning") for f in site["findings_appeared"])
    )


def empty_changes(old, new, note):
    """Return the changes doc with no sites, for two snapshots that may be missing."""

    def ref(s):
        return s and {"id": s["id"], "finished": s["finished"]}

    return {
        "from": ref(old),
        "to": ref(new),
        "days": None,
        "note": note,
        "sites": [],
        "new_sites": [],
        "gone_sites": [],
        "counts": {"total": 0, "sites": 0, **{k: 0 for k, _, _ in KINDS}},
        "worse": False,
    }


def host_changes(conn, old, new, host, o, n, moves):
    """Return what changed on one host, or None when nothing did and it has no pages.

    `o` and `n` are the pages of the old and new snapshot by URL, and `moves` the page changes of all sites.
    """

    def owner(e):
        """Return the host that has the page now, or the one that had it for a removed page."""
        return (n.get(e["url"]) or o[e["url"]])["host"]

    oh = {u: p for u, p in o.items() if p["host"] == host}
    nh = {u: p for u, p in n.items() if p["host"] == host}

    site = {
        "host": host,
        **{k: [e for e in v if owner(e) == host] for k, v in moves.items()},
        **diff_findings(
            store.get_findings(conn, old["id"], host),
            store.get_findings(conn, new["id"], host),
        ),
        "traffic": traffic_totals(list(oh.values()), list(nh.values())),
    }

    site["count"] = sum(len(site[k]) for k, _, _ in KINDS)
    if not site["count"] and not (oh or nh):
        return None

    return site


def new_site_changes(conn, new, host, moves):
    """Return the errors of a site new to the comparison as appeared findings, or None when it has none."""
    errors = [
        x for x in store.get_findings(conn, new["id"], host) if x["severity"] == "error"
    ]
    if not errors:
        return None

    return {
        "host": host,
        **{k: [] for k in moves},
        **diff_findings([], errors),
        "traffic": traffic_totals([], []),
        "count": len(errors),
    }


def move_page_findings(sites):
    """Move the findings of a page that joined or left the sitemap onto that page's entry.

    A finding whose place is a page added in the same comparison is no news besides the page, and neither is a resolved
    finding of a removed page. Each moved finding leaves `findings_appeared` or `findings_resolved` and is listed under
    the page's `findings` as {code, severity, finding}. Every added or removed entry gets `findings`, empty or not.
    The count of each site is set again.
    """
    entries = {"pages_added": {}, "pages_removed": {}}
    for site in sites:
        for kind, by_place in entries.items():
            for e in site[kind]:
                e["findings"] = []
                by_place[urltools.bare(e["url"])] = e

    for site in sites:
        for kind, page_kind in (
            ("findings_appeared", "pages_added"),
            ("findings_resolved", "pages_removed"),
        ):
            rest = []
            for f in site[kind]:
                if page := entries[page_kind].get(f["where"]):
                    page["findings"].append(
                        {k: f[k] for k in ("code", "severity", "finding")}
                    )
                else:
                    rest.append(f)

            site[kind] = rest

        site["count"] = sum(len(site[k]) for k, _, _ in KINDS)


def add_up(d, sites):
    """Add the sites to the changes doc, in order, and count them."""
    for site in sorted(sites, key=lambda x: (x["host"] == "", x["host"])):
        d["sites"].append(site)
        d["counts"]["total"] += site["count"]
        d["counts"]["sites"] += bool(site["count"])
        for k, _, _ in KINDS:
            d["counts"][k] += len(site[k])
        d["worse"] = d["worse"] or is_worse(site)


def changes_doc(conn, old, new, note=None):
    """Return what changed between two finished snapshots as plain data.

    `old` is None when there is nothing to compare with, and `new` is None when there is no snapshot.
    """
    d = empty_changes(old, new, note)
    if not (old and new):
        return d

    d["days"] = (
        datetime.datetime.strptime(new["finished"], store.STAMP)
        - datetime.datetime.strptime(old["finished"], store.STAMP)
    ).days

    before, after = store.sites(conn, old["id"]), store.sites(conn, new["id"])
    d["new_sites"] = sorted(after.keys() - before.keys())
    d["gone_sites"] = sorted(before.keys() - after.keys())
    both = before.keys() & after.keys()

    o = {p["url"]: p for p in store.pages(conn, old["id"], both)}
    n = {p["url"]: p for p in store.pages(conn, new["id"], both)}

    # Pages are diffed across all sites, so a page that changed host is still one page.
    moves = diff_pages(o, n)
    sites = []
    for host in sorted(both) + [""]:  # "" stands for findings that belong to no site
        sites.append(host_changes(conn, old, new, host, o, n, moves))

    # A site new to the comparison has nothing to compare with, but its errors count as appeared findings.
    for host in d["new_sites"]:
        sites.append(new_site_changes(conn, new, host, moves))

    sites = [site for site in sites if site]
    move_page_findings(sites)
    add_up(d, sites)

    return d


def clip(text, n=40):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def finding_label(severity, code):
    """Return the markup of a finding's severity label and its readable text, as the issues view shows them."""
    return f"[{severity}]{output.LABELS[severity]:<4}[/] {escape(output.CODES.get(code, code))}"


def page_findings_note(findings):
    """Return the dim markup that sums up the findings of an added or removed page, "(ERR: label)" for one and
    "(3 findings)" for more, or "" for none."""
    if not findings:
        return ""

    if len(findings) == 1:
        f = findings[0]
        label = escape(output.CODES.get(f["code"], f["code"]))
        return f"  [muted]({output.LABELS[f['severity']]}: {label})[/]"

    return f"  [muted]({output.plural(len(findings), 'finding')})[/]"


def change_text(kind, e, host=""):
    """Return the part of a change line after the label; a place on `host` is shown without it."""
    if kind.startswith("findings_"):
        text = f"{finding_label(e['severity'], e['code'])}  {escape(output.place_of(e['where'], host))}"
        # findings of one code differ by their own text: "Page with redirect", "Excluded by 'noindex' tag"
        if e["code"] in output.STATE_CODES and e.get("finding"):
            text += f"  [muted]({output.safe(diagnosis.short_state(e['finding']))})[/]"
        return text

    bare = urltools.bare(e["url"])
    text = escape(output.place_of(bare, host) if host else output.readable(bare))
    if kind in ("google_lost", "google_gained"):
        text += f"  ({escape(diagnosis.short_state(e['state']))})"
    elif kind == "pages_added":
        g = {
            1: "indexed",
            0: f"not indexed ({diagnosis.short_state(e['google_state'])})",
        }.get(e["google_indexed"], "not checked")
        b = {1: "known", 0: "unknown"}.get(e["bing_known"], "not checked")
        text += f"  Google {escape(g)}, Bing {b}"
        text += page_findings_note(e.get("findings"))
    elif kind == "pages_removed":
        text += page_findings_note(e.get("findings"))
    elif kind == "google_state_changed":
        a, b = (diagnosis.short_state(v) for v in (e["old"], e["new"]))
        text += f"  {escape(a)} -> {escape(b)}"
    elif "old" in e:
        a, b = (
            clip(urltools.bare(v) if kind == "canonical_changed" else v)
            for v in (e["old"], e["new"])
        )
        text += f"  {escape(a)} -> {escape(b)}"

    return text


SEVERITY_STYLE = {"error": "bad", "warning": "unsure", "info": "muted"}


def change_lines(kind, entries, host=""):
    """Return (severity, text) of each change line of a kind, condensing many findings of one code into one line. The
    severity is None for a change that is not a finding."""
    if not kind.startswith("findings_"):
        return [(None, change_text(kind, e, host)) for e in entries]

    same = {}
    for e in entries:
        same.setdefault((e["code"], e["severity"]), []).append(e)

    lines = []
    for (code, severity), es in same.items():
        found = urltools.url_patterns(
            [e["where"] for e in es if output.PLACE.match(e["where"])]
        )

        by = {}
        for e in es:
            by.setdefault(found.get(e["where"]), []).append(e)

        for pattern, group in by.items():
            if pattern and len(group) > CONDENSE:
                lines.append(
                    (
                        severity,
                        f"{finding_label(severity, code)}  {len(group)} findings like {output.safe(pattern)}",
                    )
                )
            else:
                lines += [(severity, change_text(kind, e, host)) for e in group]

    return lines


def traffic_text(t):
    parts = []
    for engine in ("google", "bing"):
        bits = [  # only what moved: a list of "(same)" hides the one number that did
            f"{m} {v['old']} -> {v['new']} ({v['diff']:+d})"
            for m, v in t[engine].items()
            if v["diff"]
        ]

        if bits:
            parts.append(f"{engine.capitalize()} {', '.join(bits)}")

    return "; ".join(parts)


def traffic_differs(t):
    """Return True when at least one traffic number differs between the two snapshots."""
    return any(v["diff"] for engine in t.values() for v in engine.values())


def since_note(d, since):
    """Return the note on a --since that no snapshot is old enough for, worded with the days asked for."""
    if since is None or not (since.isascii() and since.isdigit()):
        return d["note"]

    return (
        f"no snapshot is {output.plural(int(since), 'day')} older than the latest; "
        f"compared with the oldest, snapshot {d['from']['id']}"
    )


def show_changes(d, since=None, after_sync=False):
    if d["to"] is None:
        output.out.print(NO_SNAPSHOT)
        return

    if d["from"] is None:
        if after_sync:
            output.out.print(
                "This is the first snapshot, so there is nothing to compare with yet."
            )
        else:
            output.out.print(
                f"Only one snapshot so far (finished {store.minute(d['to']['finished'])} UTC): nothing to compare with yet."
            )
        return

    if d["note"]:
        output.out.print(f"[muted]{escape(since_note(d, since))}[/]")

    when = [store.minute(x["finished"]) for x in (d["from"], d["to"])]
    c = d["counts"]

    apart = (
        f"{output.plural(d['days'], 'day')} apart"
        if d["days"]
        else "less than a day apart"
    )
    head = f"changes from {when[0]} to {when[1]} UTC ({apart})"

    if not c["total"]:
        output.out.print(
            f"{head}: "
            + (
                "no page or finding changes, only traffic"
                if any(traffic_differs(s["traffic"]) for s in d["sites"])
                else "nothing changed"
            )
        )
    else:
        output.out.print(
            f"{head}: {output.plural(c['total'], 'change')}"
            + (f" on {c['sites']} sites" if c["sites"] > 1 else "")
        )

    for s in d["sites"]:
        moved_traffic = traffic_differs(s["traffic"])
        if not s["count"] and not moved_traffic:
            continue

        output.out.print()
        output.out.print(output.site_rule(s["host"] or "(no site)"))
        for kind, label, color in KINDS:
            for severity, text in change_lines(kind, s[kind], s["host"]):
                # a new finding is as loud as its severity: a new note is no alarm
                style = (
                    SEVERITY_STYLE[severity]
                    if kind == "findings_appeared" and severity
                    else color
                )
                output.hang(f"  [{style}]{label:<13}[/] ", text)

        if moved_traffic:
            output.hang(
                f"  [muted]{'traffic':<13}[/] ",
                f"[muted]{escape(traffic_text(s['traffic']))}[/]",
            )

    for what, hosts in (
        (
            "new in the later snapshot: {} (only their errors are compared)",
            d["new_sites"],
        ),
        ("no longer in the later snapshot: {}", d["gone_sites"]),
    ):
        if hosts:
            output.out.print(f"[muted]{what.format(escape(', '.join(hosts)))}[/]")


def since_cutoff(text, newest):
    """Return the newest `finished` stamp that matches --since: N days before `newest`, or the end of a date."""
    try:
        if text.isascii() and text.isdigit():
            return (
                datetime.datetime.strptime(newest["finished"], store.STAMP)
                - datetime.timedelta(days=int(text))
            ).strftime(store.STAMP)
        return datetime.date.fromisoformat(text).isoformat() + "T23:59:59Z"
    except (ValueError, OverflowError):
        output.die("--since takes a number of days or a date such as 2026-11-01")


def cmd_changes(a):
    if a.since is not None:
        since_cutoff(
            a.since, {"finished": config.utc_now()}
        )  # a bad --since is a usage error whatever the history holds

    conn = config.open_store_ro()
    try:
        done = store.finished_snapshots(conn)
        old = note = None
        if len(done) > 1:
            older = done[1:]
            if a.since is None:
                old = older[0]
            else:
                cutoff = since_cutoff(a.since, done[0])
                old = next((x for x in older if x["finished"] <= cutoff), None)
                if old is None:
                    old = older[-1]
                    note = (
                        f"no snapshot is as old as {a.since}: compared with the oldest one, "
                        f"snapshot {old['id']}"
                    )

        d = changes_doc(conn, old, done[0] if done else None, note)
    finally:
        conn.close()

    return output.finish(
        a, d, lambda d: show_changes(d, a.since), 1 if d["worse"] else 0
    )


def latest_snapshot(conn):
    """Return the latest finished snapshot and the id of a newer unfinished one, each possibly None."""
    snaps = store.snapshots(conn)
    done = next((x for x in snaps if x["finished"]), None)
    newer = snaps[0] if snaps and not snaps[0]["finished"] else None
    return done, newer and newer["id"]


def seconds_since(stamp):
    """Return how many seconds ago a store stamp was."""
    return (
        datetime.datetime.now(datetime.UTC)
        - datetime.datetime.strptime(stamp, store.STAMP).replace(tzinfo=datetime.UTC)
    ).total_seconds()


def ago(stamp):
    secs = seconds_since(stamp)
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            n = int(secs // size)
            return f"{output.plural(n, unit)} ago"

    return "just now"


def status_row(host, pages, findings, outside=()):
    """Return the status numbers of a host's pages.

    The engines in `outside` do not know the host, so their unasked pages count as "not in" that engine.
    A finding that a root cause explains (it has `under`, see output.absorb) is not counted, as `issues` does not list it.
    """

    def known(col):
        v = [p[col] for p in pages if p[col] is not None]
        return {"yes": sum(v), "asked": len(v)}

    g, b = known("g_indexed"), known("b_known")
    return {
        "host": host,
        "pages": len(pages),
        "google_indexed": g["yes"],
        "google_looked_up": g["asked"],
        "bing_known": b["yes"],
        "bing_looked_up": b["asked"],
        "google_not_in": len(pages) - g["asked"] if "google" in outside else 0,
        "bing_not_in": len(pages) - b["asked"] if "bing" in outside else 0,
        **{f"{e}_{m}": total(pages, col) for e, m, col in TRAFFIC},
        "findings": {
            s: sum(x["severity"] == s and not x.get("under") for x in findings)
            for s in ("error", "warning", "info")
        },
    }


def status_doc(conn, snap, newer):
    """Plain data for `status`: the latest finished snapshot, one row per site and a total."""
    sites = store.sites(conn, snap["id"])
    pages = store.pages(conn, snap["id"])
    finds = {
        h: output.absorb(store.get_findings(conn, snap["id"], h)) for h in [*sites, ""]
    }

    rows = [
        status_row(
            h,
            [p for p in pages if p["host"] == h],
            finds[h],
            [
                e
                for e in ("google", "bing")
                if (sites[h].get(e) or {}).get("known") is False
            ],
        )
        for h in sites
    ]

    total = status_row("total", pages, [x for h in sites for x in finds[h]])
    for e in ("google", "bing"):
        total[f"{e}_not_in"] = sum(r[f"{e}_not_in"] for r in rows)

    return {
        "snapshot": {k: snap[k] for k in ("id", "started", "finished")},
        "unfinished": newer,
        "sync_running": bool(newer) and store.sync_running(config.CFG["data_dir"]),
        "through": {
            "google": through(sites, "google", "traffic", "through"),
            "bing": through(sites, "bing", "through", "traffic"),
        },
        "not_connected": sorted(
            {n for s in sites.values() for n in s.get("not_connected", [])}
        ),
        "sites": rows,
        "total": total,
        "general_findings": len(finds[""]),
        "search_console": report_view.overview_totals(conn),
        "google_not_indexed": [
            {"url": p["url"], "state": p["g_state"]}
            for p in pages
            if p["g_indexed"] == 0
        ],
        "bing_unknown": [{"url": p["url"]} for p in pages if p["b_known"] == 0],
    }


def through(sites, *path):
    """Return the newest date found at `path` in the site data, or None."""
    found = []
    for data in sites.values():
        for k in path:
            data = data.get(k) if isinstance(data, dict) else None
        if data:
            found.append(data)

    return max(found, default=None)


def show_status(d):
    if d["snapshot"] is None:
        output.out.print(NO_SNAPSHOT)
        return

    show_status_header(d)
    output.out.print(status_table(d))
    show_status_footer(d)


def show_status_header(d):
    """Print the unfinished-snapshot notice, the line about the shown snapshot, and the engines not connected."""
    if d["unfinished"]:
        output.out.print(
            f"[unsure]snapshot {d['unfinished']} is being taken by a running sync; showing the latest finished one.[/]"
            if d["sync_running"]
            else f"[unsure]snapshot {d['unfinished']} was interrupted; showing the latest finished one. "
            "Run indexwatch sync to continue.[/]"
        )

    s, t = d["snapshot"], d["through"]
    output.out.print(
        f"[strong]Snapshot {s['id']}[/], {store.minute(s['finished'])} UTC ({ago(s['finished'])})"
        + "".join(
            f"; [bad]{n.capitalize()} not connected[/]" for n in d["not_connected"]
        )
    )
    output.out.print(
        f"[muted]traffic data: Google to {t['google'] or '-'}, Bing to {t['bing'] or '-'}[/]"
    )

    for n in d["not_connected"]:
        output.out.print(f"[muted]{n.capitalize()}: run indexwatch connect {n}[/]")


def coverage(r, e):
    """Return the markup of how many pages engine `e` answered about, such as "3/4+1? (2 not in Bing)"."""
    asked, absent = r[f"{e}_looked_up"], r[f"{e}_not_in"]
    # the column names the engine: a site it does not have is "no property" (Search Console) or "no site" (Bing)
    missing = "no property" if e == "google" else "no site"
    if not asked:
        return f"[unsure]{missing}[/]" if absent else ""

    n = r[f"{e}_{'indexed' if e == 'google' else 'known'}"]
    return output.frac(n, asked, r["pages"] - asked - absent) + (
        f" [muted](+{absent} {missing})[/]" if absent else ""
    )


STATUS_COLUMNS = (  # the header of each column after the site, and whether the column is right-aligned
    ("pages", True),
    (output.tag("google", "indexed"), False),
    (output.tag("bing", "known"), False),
    (output.tag("google", "impr"), True),
    (output.tag("google", "clicks"), True),
    (output.tag("bing", "impr"), True),
    (output.tag("bing", "clicks"), True),
    ("err", True),
    ("warn", True),
    ("info", True),
)


def status_table(d):
    """Return the status table with one row per site and a total."""
    tb = output.table(
        "site",
        *(c for c, _ in STATUS_COLUMNS),
        right=tuple(c for c, right in STATUS_COLUMNS if right),
    )

    for r in [*d["sites"], d["total"]]:
        f = r["findings"]
        traffic = [
            "-" if r[k] is None else output.num(r[k])
            for k in (f"{e}_{m}" for e, m, _ in TRAFFIC)
        ]

        tb.add_row(
            escape(r["host"]) if r is not d["total"] else "[strong]total[/]",
            output.num(r["pages"]),
            coverage(r, "google") or "-",
            coverage(r, "bing") or "-",
            *traffic,
            output.num(f["error"], "error"),
            output.num(f["warning"], "warning"),
            output.num(f["info"]),
        )

    return tb


MISSING_ROWS = (
    15  # rows of the missing-pages table; the rest are counted, and ui lists every page
)


def missing_table(d):
    """One row per page that Google does not index or Bing does not know, with why in the engine's column; None when
    there is no such page."""
    google = {r["url"]: r["state"] for r in d["google_not_indexed"]}
    bing = {r["url"] for r in d["bing_unknown"]}
    urls = google.keys() | bing
    if not urls:
        return None

    # sites with few missing pages first: those are the ones to fix, and one big site would hide the rest
    per_site = collections.Counter(urltools.host(u) for u in urls)
    urls = sorted(urls, key=lambda u: (per_site[urltools.host(u)], urltools.host(u), u))

    t = output.table(
        "page",
        output.tag("google", "not indexed"),
        output.tag("bing"),
    )

    for u in urls[:MISSING_ROWS]:
        t.add_row(
            output.short(u),
            # plain: the title already says these pages are missing, a colour per cell adds nothing
            escape(diagnosis.short_state(google[u])) if u in google else "",
            "unknown" if u in bing else "",
        )

    return t, len(urls), hidden_rows(urls[MISSING_ROWS:])


def hidden_rows(urls):
    """The sites of the pages left out of the missing table, biggest first and at most three, as "488 on a.dev, ..."."""
    per_site = collections.Counter(urltools.host(u) for u in urls)
    biggest = sorted(per_site.items(), key=lambda kv: (-kv[1], kv[0]))
    named = [f"{n} on {escape(h)}" for h, n in biggest[:3]]

    return ", ".join(named + ["…"] * (len(biggest) > 3))


def show_status_footer(d):
    """Print the count of findings with no site, the Search Console reports, and pages Google or Bing lack."""
    if d["general_findings"] or d["search_console"]:
        output.out.print()

    if d["general_findings"]:
        n = d["general_findings"]
        output.out.print(
            f"[muted]{output.plural(n, 'finding')} {'belongs' if n == 1 else 'belong'} to no site[/]"
        )

    for r in d["search_console"]:
        numbers = [
            f"{r[k]} {k.replace('_', ' ')}"
            for k in ("not_indexed", "indexed")
            if r[k] is not None
        ]

        output.out.print(
            "[muted]Search Console report"
            + (
                f" of {output.safe(r['property'])}"
                if len(d["search_console"]) > 1
                else ""
            )
            + (f": {', '.join(numbers)}" if numbers else "")
            + f" (exported {output.safe(r['exported'])}"
            + (f", data to {output.safe(r['through'])}" if r["through"] else "")
            + ")[/]"
        )

    if got := missing_table(d):
        t, n, where = got
        more = n - MISSING_ROWS

        # a heading of its own: a table title wraps when the table is narrower than it
        output.out.print(f"\n[strong]Pages missing from Google or Bing ({n})[/]")
        output.out.print(t)

        if more > 0:
            output.out.print(
                f"[muted]and {more} more: {where}; {escape('indexwatch ui')} lists every page[/]"
            )


def cmd_status(a):
    conn = config.open_store_ro()
    try:
        snap, newer = latest_snapshot(conn)
        d = status_doc(conn, snap, newer) if snap else {"snapshot": None}
    finally:
        conn.close()

    return output.finish(a, d, show_status)


def issue_findings(conn, snap, sites, host):
    """Return the stored findings of a snapshot, plus one for each engine that was not connected."""
    names = {
        n
        for h, s in sites.items()
        if host in (None, h)
        for n in s.get("not_connected", [])
    }
    return store.get_findings(conn, snap, host) + not_connected_findings(names)


def issues_doc(conn, snap, old, sites, host=None, members=False):
    """Return the document `issues` shows: finding groups with their trend against `old`, then the report groups.

    With `members` set, every group lists its members.
    """
    findings = issue_findings(conn, snap["id"], sites, host)
    before = (
        issue_findings(conn, old["id"], store.sites(conn, old["id"]), host)
        if old
        else None
    )

    doc = output.findings_doc(findings, before, members)
    for g in doc["groups"]:
        if g["source"] == "Google" and (
            prop := (sites.get(g["site"]) or {}).get("google", {}).get("property")
        ):
            g["property"] = prop
            g["link"] = google_api.REPORT_URL.format(urllib.parse.quote(prop, safe=""))
        g["since"] = old and {"snapshot": old["id"]}

    reports = report_view.report_groups(conn, site_properties(sites, host), members)
    report_view.link_query_roots(doc["groups"], reports)
    doc["groups"] += [
        {"id": f"g{n}", **g} for n, g in enumerate(reports, len(doc["groups"]) + 1)
    ]

    return doc


def chosen_host(arg, snap, sites):
    """The host of a --site argument, None without one. Exits 2 when it is not among `sites`, those of `snap`."""
    host = web.site_host(arg) if arg else None
    if host is not None and host not in sites:
        output.die(
            f"{host} is not in snapshot {snap['id']} (sites: {', '.join(sites) or 'none'})"
        )

    return host


def site_properties(sites, host):
    """Return the Search Console properties of `host` as a set, or None for all hosts."""
    return {(sites[host].get("google") or {}).get("property")} if host else None


def cmd_issues(a):
    conn = config.open_store_ro()
    try:
        done = store.finished_snapshots(conn)
        snap, old = (done + [None, None])[:2]

        sites = store.sites(conn, snap["id"]) if snap else {}
        host = chosen_host(a.site, snap, sites) if snap else None

        doc = (
            issues_doc(conn, snap, old, sites, host, not getattr(a, "json", False))
            if snap
            else output.findings_doc([])
        )

        props = site_properties(sites, host)
        reports = [
            r
            for r in (store.reports(conn) if snap else [])
            if props is None or r["property"] in props
        ]
    finally:
        conn.close()

    d = {
        "snapshot": snap and {k: snap[k] for k in ("id", "started", "finished")},
        "compared_with": old and old["id"],
        **doc,
        "imports": [
            {
                **{
                    k: r[k]
                    for k in (
                        "id",
                        "property",
                        "kind",
                        "reason",
                        "file",
                        "exported",
                        "through",
                        "imported",
                    )
                },
                "chart": report_view.chart_lines(r["chart"]),
            }
            for r in reports
        ],
    }

    return output.finish(
        a, d, lambda d: show_issues(d, a.all), 1 if d["counts"]["error"] else 0
    )


def show_issues(d, full=False):
    """Print `issues`: the snapshot, the groups, the count and the Search Console reports."""
    if d["snapshot"] is None:
        output.out.print(NO_SNAPSHOT)
        return

    steady = (
        f", nothing changed since snapshot {d['compared_with']}"
        if d["compared_with"] and unchanged(d["groups"])
        else ""
    )
    output.out.print(
        f"[muted]findings of snapshot {d['snapshot']['id']}, finished {store.minute(d['snapshot']['finished'])} UTC{steady}[/]"
    )

    output.show_findings(d, full)
    show_reports(d, full)


def unchanged(groups):
    """Return True when every finding group has the same count as in the earlier snapshot, and there is one."""
    found = [g for g in groups if g["kind"] != "report"]
    return bool(found) and all(g["change"] == 0 for g in found)


VALIDATION_STYLES = {
    "Failed": "bad",
    "Passed": "good",
    "Not Started": "unsure",
    "Started": "unsure",
}


def validation_cell(validation):
    """Return the validation of a report row, styled by its state."""
    text = output.safe(validation or "-")
    style = VALIDATION_STYLES.get(validation)
    return f"[{style}]{text}[/]" if style else text


def report_table(groups):
    """Return the Rich table of a property's report groups, one row per reason."""
    changes = [output.trend(g["previous"], g["change"]) or "-" for g in groups]
    refreshes = [
        "-"
        if (r := g["refresh"]) is None
        else f"{r['inspected']} of {r['urls']}: [good]{r['fixed']} fixed[/], "
        f"{r['changed']} changed, [bad]{r['still']} still[/]"
        for g in groups
    ]

    # A column that says "-" on every row has nothing to show.
    extra = [
        (name, cells)
        for name, cells in (("change", changes), ("inspected since import", refreshes))
        if set(cells) != {"-"}
    ]

    t = output.table(
        "reason",
        "severity",
        "source",
        "validation",
        "pages",
        *(name for name, _ in extra),
        right=("pages", "change"),
    )

    for n, g in enumerate(groups):
        t.add_row(
            output.safe(g["reason"]),
            f"[{g['severity']}]{output.LABELS[g['severity']]}[/]",
            output.safe(output.source_name(g["source"])),
            validation_cell(g["validation"]),
            str(g["count"]),
            *(cells[n] for _, cells in extra),
        )

    return t


def show_report(prop, groups, imports, full):
    """Print the Search Console report of one property: its table of reasons, then its chart lines.

    `groups` are the report groups of all properties, and `imports` all the imports of the snapshot.
    """
    mine = [i for i in imports if i["property"] == prop]
    top = next((i for i in mine if i["kind"] == "overview"), mine[0])
    output.out.print(
        f"\n[strong]Search Console report of {output.safe(prop)}[/] "
        f"[muted](exported {output.safe(top['exported'])}"
        + (f", data to {output.safe(top['through'])}" if top["through"] else "")
        + ")[/]"
    )

    own = [g for g in groups if g["property"] == prop]
    output.out.print(report_table(own))

    for g in (g for g in own if g["explained_by"]):
        by = g["explained_by"]
        output.out.print(
            f"[muted]{output.safe(g['reason'])}: {g['params'][by['param']]} of its "
            f"{g['refresh']['urls']} URLs carry ?{output.safe(by['param'])}=, which {by['id']} above explains[/]"
        )

    for c in top["chart"]:
        output.out.print(
            f"[muted]{c['value']} {output.safe(c['name'].lower())} on {output.safe(c['day'])}"
            + ("" if c["earlier"] is None else f" (28 days before: {c['earlier']})")
            + "[/]"
        )

    for g in own if full else []:
        if g.get("members"):
            output.out.print(f"\n{output.safe(g['reason'])}:")
            for m in g["members"]:
                output.out.print(
                    f"  {output.safe(m['where'])}  [muted]{output.safe(m['detail'])}[/]"
                )


def show_reports(d, full=False):
    """Print the Search Console report of each property.

    With `full`, the members of each reason are listed too.
    """
    groups = [g for g in d["groups"] if g["kind"] == "report"]
    for prop in dict.fromkeys(g["property"] for g in groups):
        show_report(prop, groups, d["imports"], full)
