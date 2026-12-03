"""Reading the history database: the `changes`, `status` and `issues` commands."""

import datetime
import urllib.parse

from rich.markup import escape

from indexwatch import config, google_api, output, report_view, store, urltools, web


def not_connected_findings(names):
    """One info finding for each engine in `names` that was not connected: never an error."""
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


# the kinds of change, worst news first: key, label, style name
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
TRAFFIC = (  # engine, measure, page column
    ("google", "impressions", "g_impressions"),
    ("google", "clicks", "g_clicks"),
    ("bing", "impressions", "b_impressions"),
    ("bing", "clicks", "b_clicks"),
)
CONDENSE = 3  # findings of one code and pattern that changed: more than this are shown as one line
NO_SNAPSHOT = (
    "no snapshot yet. Run: indexwatch sync\n"
    "Nothing connected yet? indexwatch doctor says what to do (indexwatch check SITE needs no account)"
)


def moved(o, n, col):
    """A value changed only when both rows have it. The page audit columns are the exception: no value
    (no canonical tag) is a real answer there, so they are compared whenever both snapshots audited the page.
    Only a page that answers 200 has a title and a canonical: the status change covers a page that stopped."""
    if col in AUDIT_COLUMNS:
        if col != "status" and not (not_failing(o) and not_failing(n)):
            return False
        return bool(o["a_checked"] and n["a_checked"]) and o[col] != n[col]
    return o[col] is not None and n[col] is not None and o[col] != n[col]


AUDIT_COLUMNS = ("status", "title", "canonical")


def not_failing(row):
    """True when the page answered 200, or its status is not known."""
    return row["status"] in (None, 200)


def diff_pages(old, new):
    """The page changes between two {url: row} dicts. A value changed only when both sides have it."""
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
    """The findings of fs that have no partner of the same text in others (each partner is used once)."""
    free, rest = [x["finding"] for x in others], []
    for x in fs:
        if x["finding"] in free:
            free.remove(x["finding"])
        else:
            rest.append(x)

    return rest


def diff_findings(old, new):
    """Findings that appeared and that went away, matched by code and place. Within one code and place,
    findings with the same text are paired first, so the entry reported is the one that went away or arrived;
    what is left is paired by position, so a text that changes (a counter) is no difference."""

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


def traffic_totals(old, new):
    """{engine: {measure: {old, new, diff}}}: the sum over a site's pages; None when a side has no numbers."""

    def total(rows, col):
        v = [r[col] for r in rows if r[col] is not None]
        return sum(v) if v else None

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
    """Something got worse: indexed or known lost, a page that answered 200 does not any more, a new error or warning."""
    return bool(
        site["google_lost"]
        or site["bing_lost"]
        or any(e["old"] == 200 for e in site["status_changed"])
        or any(f["severity"] in ("error", "warning") for f in site["findings_appeared"])
    )


def changes_doc(conn, old, new, note=None):
    """Plain data: what changed between two finished snapshots (dicts with id and finished). old is None when
    there is nothing to compare with, new is None when there is no snapshot at all."""

    def ref(s):
        return s and {"id": s["id"], "finished": s["finished"]}

    d = {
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

    def owner(e):
        """The host of a changed page: the one that has it now, for a removed page the one that had it."""
        return (n.get(e["url"]) or o[e["url"]])["host"]

    # over all sites, so a page that changed owner is still one page
    moves = diff_pages(o, n)
    sites = []
    for host in sorted(both) + [""]:  # "" = findings of no site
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
            continue

        sites.append(site)

    # A site new to the comparison has nothing to compare with, but its errors are news: they count as appeared.
    for host in d["new_sites"]:
        errors = [
            x
            for x in store.get_findings(conn, new["id"], host)
            if x["severity"] == "error"
        ]
        if errors:
            sites.append(
                {
                    "host": host,
                    **{k: [] for k in moves},
                    **diff_findings([], errors),
                    "traffic": traffic_totals([], []),
                    "count": len(errors),
                }
            )

    for site in sorted(sites, key=lambda x: (x["host"] == "", x["host"])):
        d["sites"].append(site)
        d["counts"]["total"] += site["count"]
        d["counts"]["sites"] += bool(site["count"])
        for k, _, _ in KINDS:
            d["counts"][k] += len(site[k])
        d["worse"] = d["worse"] or is_worse(site)

    return d


def reason(state):
    """Google's state text of a page, or what is missing when it gave none."""
    return state or "no reason given"


def clip(text, n=40):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def change_text(kind, e):
    """The part of a change line after the label."""
    if kind.startswith("findings_"):
        return f"{e['severity']} {escape(e['code'])}  {escape(e['where'])}"

    text = output.short(e["url"])
    if kind in ("google_lost", "google_gained"):
        text += f"  ({escape(reason(e['state']))})"
    elif kind == "pages_added":
        g = {1: "indexed", 0: f"not indexed ({reason(e['google_state'])})"}.get(
            e["google_indexed"], "not checked"
        )
        b = {1: "known", 0: "unknown"}.get(e["bing_known"], "not checked")
        text += f"  Google {escape(g)}, Bing {b}"
    elif "old" in e:
        a, b = (
            clip(urltools.bare(v) if kind == "canonical_changed" else v)
            for v in (e["old"], e["new"])
        )
        text += f"  {escape(a)} -> {escape(b)}"

    return text


def change_lines(kind, entries):
    """The text of each change line of a kind. The findings of one code and severity that are more than
    CONDENSE and have one URL pattern are one line with their number."""
    if not kind.startswith("findings_"):
        return [change_text(kind, e) for e in entries]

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
                    f"{severity} {escape(code)}  {len(group)} findings like {escape(output.printable(pattern))}"
                )
            else:
                lines += [change_text(kind, e) for e in group]

    return lines


def traffic_text(t):
    parts = []
    for engine in ("google", "bing"):
        bits = [
            f"{m} {v['old']} -> {v['new']} ({v['diff']:+d})"
            if v["diff"]
            else f"{m} {v['new']} (same)"
            for m, v in t[engine].items()
            if v["diff"] is not None
        ]

        if bits:
            parts.append(f"{engine.capitalize()} {', '.join(bits)}")

    return "; ".join(parts)


def traffic_differs(t):
    """At least one traffic number differs between the two snapshots."""
    return any(v["diff"] for engine in t.values() for v in engine.values())


def show_changes(d):
    if d["to"] is None:
        output.out.print(NO_SNAPSHOT)
        return

    if d["from"] is None:
        output.out.print(
            f"only one snapshot so far (finished {store.minute(d['to']['finished'])} UTC): "
            "nothing to compare with yet. Run indexwatch sync again in a day or two."
        )
        return

    if d["note"]:
        output.out.print(f"[muted]{escape(d['note'])}[/]")

    when = [store.minute(x["finished"]) for x in (d["from"], d["to"])]
    c = d["counts"]

    apart = (
        f"{d['days']} day{'s' if d['days'] != 1 else ''} apart"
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
            f"{head}: {c['total']} change{'s' if c['total'] != 1 else ''} "
            f"on {c['sites']} site{'s' if c['sites'] != 1 else ''}"
        )

    for s in d["sites"]:
        moved_traffic = traffic_differs(s["traffic"])
        if not s["count"] and not moved_traffic:
            continue

        output.out.print(f"\n[strong]{escape(s['host'] or '(not tied to a site)')}[/]")
        for kind, label, color in KINDS:
            for text in change_lines(kind, s[kind]):
                output.out.print(f"  [{color}]{label:<13}[/] {text}")

        if moved_traffic:
            output.out.print(
                f"  [muted]{'traffic':<13} {escape(traffic_text(s['traffic']))}[/]"
            )

    for what, hosts in (
        ("sites new in the later snapshot", d["new_sites"]),
        ("sites no longer in the later snapshot", d["gone_sites"]),
    ):
        if hosts:
            output.out.print(
                f"[muted]{what}, not compared: {escape(', '.join(hosts))}[/]"
            )


def since_cutoff(text, newest):
    """The newest `finished` stamp a snapshot may have to match --since: N days before `newest`, or the end of a date."""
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
        done = [x for x in store.snapshots(conn) if x["finished"]]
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

    return output.finish(a, d, show_changes, 1 if d["worse"] else 0)


def latest_snapshot(conn):
    """(the latest finished snapshot or None, the id of a newer unfinished one or None)."""
    snaps = store.snapshots(conn)
    done = next((x for x in snaps if x["finished"]), None)
    newer = snaps[0] if snaps and not snaps[0]["finished"] else None
    return done, newer and newer["id"]


def ago(stamp):
    secs = (
        datetime.datetime.now(datetime.UTC)
        - datetime.datetime.strptime(stamp, store.STAMP).replace(tzinfo=datetime.UTC)
    ).total_seconds()
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            n = int(secs // size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"

    return "just now"


def status_row(host, pages, findings, outside=()):
    """The status numbers of a host's pages. outside = the engines that do not know the host: the pages they
    were not asked about are `not_in` the engine, not unchecked."""

    def known(col):
        v = [p[col] for p in pages if p[col] is not None]
        return {"yes": sum(v), "asked": len(v)}

    def total(col):
        v = [p[col] for p in pages if p[col] is not None]
        return sum(v) if v else None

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
        **{f"{e}_{m}": total(col) for e, m, col in TRAFFIC},
        "findings": {
            s: sum(x["severity"] == s for x in findings)
            for s in ("error", "warning", "info")
        },
    }


def status_doc(conn, snap, newer):
    """Plain data for `status`: the latest finished snapshot, one row per site and a total."""
    sites = store.sites(conn, snap["id"])
    pages = store.pages(conn, snap["id"])
    finds = {h: store.get_findings(conn, snap["id"], h) for h in [*sites, ""]}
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
    """The newest date the site data gives at `path` (how far an engine's data runs), or None."""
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
    """The notice about an unfinished snapshot, the line about the one shown, and the engines not connected."""
    if d["unfinished"]:
        output.out.print(
            f"[unsure]snapshot {d['unfinished']} is being taken by a running sync; showing the latest finished one.[/]"
            if d["sync_running"]
            else f"[unsure]snapshot {d['unfinished']} was interrupted; showing the latest finished one. "
            "Run indexwatch sync to continue.[/]"
        )

    s, t = d["snapshot"], d["through"]
    output.out.print(
        f"snapshot {s['id']} taken {store.minute(s['finished'])} UTC ({ago(s['finished'])}); "
        f"Google traffic to {t['google'] or '-'}, Bing traffic to {t['bing'] or '-'}"
        + "".join(
            f"; [bad]{n.capitalize()} not connected[/]" for n in d["not_connected"]
        )
    )

    for n in d["not_connected"]:
        output.out.print(f"[muted]{n.capitalize()}: run indexwatch connect {n}[/]")


def coverage(r, e):
    """The markup of how many pages of a status row an engine answered about: "3/4+1?" (1 not looked up yet), then
    "(2 not in Bing)" for pages of hosts the engine does not know; "" when it answered about none and the row has
    no such page."""
    asked, absent = r[f"{e}_looked_up"], r[f"{e}_not_in"]
    name = e.capitalize()
    if not asked:
        return f"[muted]not in {name}[/]" if absent else ""

    n = r[f"{e}_{'indexed' if e == 'google' else 'known'}"]
    return output.frac(n, asked, r["pages"] - asked - absent) + (
        f" [muted]({absent} not in {name})[/]" if absent else ""
    )


def status_table(d):
    """One row per site, and the total."""
    tb = output.table(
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
        right=(
            "pages",
            "Google impr",
            "Google clicks",
            "Bing impr",
            "Bing clicks",
            "err",
            "warn",
            "info",
        ),
    )

    for r in [*d["sites"], d["total"]]:
        f = r["findings"]
        num = {
            k: "-" if r[k] is None else str(r[k])
            for k in (f"{e}_{m}" for e, m, _ in TRAFFIC)
        }

        tb.add_row(
            escape(r["host"]) if r is not d["total"] else "[strong]total[/]",
            str(r["pages"]),
            coverage(r, "google") or "-",
            coverage(r, "bing") or "-",
            num["google_impressions"],
            num["google_clicks"],
            num["bing_impressions"],
            num["bing_clicks"],
            f"[error]{f['error']}[/]" if f["error"] else "0",
            f"[warning]{f['warning']}[/]" if f["warning"] else "0",
            str(f["info"]),
        )

    return tb


def show_status_footer(d):
    """The findings that belong to no site, then the pages Google has not indexed and Bing does not know."""
    if d["general_findings"]:
        output.out.print(
            f"[muted]{d['general_findings']} more findings belong to no site: indexwatch issues[/]"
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
                f" of {escape(output.printable(r['property']))}"
                if len(d["search_console"]) > 1
                else ""
            )
            + f" (exported {escape(output.printable(r['exported']))}"
            + (
                f", data to {escape(output.printable(r['through']))}"
                if r["through"]
                else ""
            )
            + ")"
            + (f": {', '.join(numbers)}" if numbers else "")
            + ": indexwatch issues[/]"
        )

    for title, rows, key in (
        ("not indexed in Google", d["google_not_indexed"], "state"),
        ("unknown to Bing", d["bing_unknown"], None),
    ):
        if rows:
            output.out.print(f"\n{title} ({len(rows)}):")
            for r in rows[:9] if len(rows) > 10 else rows:
                output.out.print(
                    f"  {output.short(r['url'])}"
                    + (f"  [muted]{escape(reason(r[key]))}[/]" if key else "")
                )
            if len(rows) > 10:
                output.out.print(f"  and {len(rows) - 9} more")


def cmd_status(a):
    conn = config.open_store_ro()
    try:
        snap, newer = latest_snapshot(conn)
        d = status_doc(conn, snap, newer) if snap else {"snapshot": None}
    finally:
        conn.close()

    return output.finish(a, d, show_status)


def issue_findings(conn, snap, sites, host):
    """The findings stored with a snapshot (of one host, or all), and one for each engine it was not connected to."""
    names = {
        n
        for h, s in sites.items()
        if host in (None, h)
        for n in s.get("not_connected", [])
    }
    return store.get_findings(conn, snap, host) + not_connected_findings(names)


def issues_doc(conn, snap, old, sites, host=None, members=False):
    """The findings document of a snapshot, as `issues` shows it: the findings of the snapshot (of one host, or
    all), their groups with the trend against `old` (the snapshot before, or None), the Google property and
    Search Console link of each Google group, and the Search Console report groups of the properties
    (those of the host) after them. members=True adds every member to each group."""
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


def site_properties(sites, host):
    """The Search Console properties of the host, as a set ({None} for a host with none), or None for all hosts."""
    return {(sites[host].get("google") or {}).get("property")} if host else None


def cmd_issues(a):
    conn = config.open_store_ro()
    try:
        done = [x for x in store.snapshots(conn) if x["finished"]]
        snap, old = (done + [None, None])[:2]
        sites = store.sites(conn, snap["id"]) if snap else {}
        host = web.site_host(a.site) if a.site else None
        if snap and host is not None and host not in sites:
            output.die(
                f"{host} is not in snapshot {snap['id']} (sites: {', '.join(sites) or 'none'})"
            )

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
    """The text of `issues`: the snapshot, the groups, the count and the Search Console reports."""
    if d["snapshot"] is None:
        output.out.print(NO_SNAPSHOT)
        return

    output.out.print(
        f"[muted]findings of snapshot {d['snapshot']['id']}, finished {store.minute(d['snapshot']['finished'])} UTC[/]"
    )

    output.show_findings(d, full)
    show_reports(d, full)


VALIDATION_STYLES = {
    "Failed": "bad",
    "Passed": "good",
    "Not Started": "unsure",
    "Started": "unsure",
}


def validation_cell(validation):
    """The validation of a report row, in the style of its state."""
    text = escape(output.printable(validation or "-"))
    style = VALIDATION_STYLES.get(validation)
    return f"[{style}]{text}[/]" if style else text


def show_reports(d, full=False):
    """For each property with a report: where it comes from, a table of its reasons (validation, pages, the
    change since the previous overview, how the URLs of a drill-down answered since its import), the lines of its
    chart, and with all the URLs of each drill-down."""
    groups = [g for g in d["groups"] if g["kind"] == "report"]
    for prop in dict.fromkeys(g["property"] for g in groups):
        mine = [i for i in d["imports"] if i["property"] == prop]
        top = next((i for i in mine if i["kind"] == "overview"), mine[0])
        output.out.print(
            f"\n[strong]Search Console report of {escape(output.printable(prop))}[/] "
            f"[muted](exported {escape(output.printable(top['exported']))}"
            + (
                f", data to {escape(output.printable(top['through']))}"
                if top["through"]
                else ""
            )
            + ")[/]"
        )

        t = output.table(
            "reason",
            "severity",
            "source",
            "validation",
            "pages",
            "change",
            "inspected since import",
            right=("pages", "change"),
        )

        for g in (g for g in groups if g["property"] == prop):
            r, c = g["refresh"], g["change"]
            t.add_row(
                escape(output.printable(g["reason"])),
                f"[{g['severity']}]{output.LABELS[g['severity']]}[/]",
                escape(output.printable(g["source"])),
                validation_cell(g["validation"]),
                str(g["count"]),
                output.trend(g["previous"], c) or "-",
                "-"
                if r is None
                else f"{r['inspected']} of {r['urls']}: [good]{r['fixed']} fixed[/], "
                f"{r['changed']} changed, [bad]{r['still']} still[/]",
            )
        output.out.print(t)

        for g in (g for g in groups if g["property"] == prop and g["explained_by"]):
            by = g["explained_by"]
            output.out.print(
                f"[muted]{escape(output.printable(g['reason']))}: {g['params'][by['param']]} of its "
                f"{g['refresh']['urls']} URLs carry ?{escape(output.printable(by['param']))}=, which {by['id']} above explains[/]"
            )

        for c in top["chart"]:
            output.out.print(
                f"[muted]{escape(output.printable(c['name']))}: {c['value']} on {escape(output.printable(c['day']))}"
                + ("" if c["earlier"] is None else f" (28 days before: {c['earlier']})")
                + "[/]"
            )

        for g in groups if full else []:
            if g["property"] == prop and g.get("members"):
                output.out.print(f"\n{escape(output.printable(g['reason']))}:")
                for m in g["members"]:
                    output.out.print(
                        f"  {escape(output.printable(m['where']))}  [muted]{escape(output.printable(m['detail']))}[/]"
                    )
