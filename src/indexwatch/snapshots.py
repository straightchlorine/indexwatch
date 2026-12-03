"""Reading the history database: the `changes`, `status` and `issues` commands."""

import datetime
import urllib.parse

from rich.markup import escape

from indexwatch import config, engines, output, store, urltools, web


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


def status_row(host, pages, findings):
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
    rows = [status_row(h, [p for p in pages if p["host"] == h], finds[h]) for h in sites]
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
        "total": status_row("total", pages, [x for h in sites for x in finds[h]]),
        "general_findings": len(finds[""]),
        "search_console": overview_totals(conn),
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

    def cell(r, e):
        n, asked = (
            r[f"{e}_{'indexed' if e == 'google' else 'known'}"],
            r[f"{e}_looked_up"],
        )
        return output.frac(n, asked, r["pages"] - asked) if asked else "-"

    for r in [*d["sites"], d["total"]]:
        f = r["findings"]
        num = {
            k: "-" if r[k] is None else str(r[k])
            for k in (f"{e}_{m}" for e, m, _ in TRAFFIC)
        }
        tb.add_row(
            escape(r["host"]) if r is not d["total"] else "[strong]total[/]",
            str(r["pages"]),
            cell(r, "google"),
            cell(r, "bing"),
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
            + f" (exported {r['exported']}"
            + (f", data to {r['through']}" if r["through"] else "")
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


def latest_rows(conn, prop):
    """The reason rows of the newest overview of the property, [] when it has none."""
    found = store.reports(conn, prop, "overview")
    return store.report_rows(conn, found[0]["id"]) if found else []


def answered_since(conn, report):
    """{url: (state, outcome)} for the URLs of a drill-down that were inspected since its import and whose answer
    is stored. The state is the coverage state of the answer; the outcome is "fixed" (indexed now), "still" (the
    reason of the report) or "changed" (another state). Only the newest inspection of a URL counts."""
    known = {k["url"]: k["checked"] for k in store.known_urls(conn, report["property"])}
    since = report["imported"][:10]
    seen = {
        u["url"]: known[u["url"]]
        for u in store.report_urls(conn, report["id"])
        if (known.get(u["url"]) or "") >= since
    }
    got = {}
    for url, answer in store.answers(conn, list(seen.items())).items():
        idx = answer.get("indexStatusResult") or {}
        state = engines.state_label(idx.get("coverageState"))
        got[url] = (
            state,
            "fixed"
            if idx.get("verdict") == "PASS" or state in engines.INDEXED
            else "still"
            if state == report["reason"]
            else "changed",
        )
    return got


def since_import(conn, report, rows):
    """{property, reason, urls, inspected, fixed, changed, still, left, validation} of a drill-down: how its URLs
    answered since its import. Fixed is indexed now, still is the same reason, changed is another state; left
    are the URLs not inspected since the import."""
    got = answered_since(conn, report)
    urls = len(store.report_urls(conn, report["id"]))
    return {
        "property": report["property"],
        "reason": report["reason"],
        "urls": urls,
        "inspected": len(got),
        **{
            k: sum(o == k for _, o in got.values())
            for k in ("fixed", "changed", "still")
        },
        "left": urls - len(got),
        "validation": rows[0]["validation"] if rows else None,
    }


def chart_lines(chart):
    """What a chart last says, a line for each column after the date that has a value: {name, value, day (the
    newest with a value), earlier (the value 28 days before that day, None when the chart has none)}."""
    lines = []
    for i, name in enumerate(chart["columns"][1:], 1):
        have = [r for r in chart["rows"] if len(r) > i and r[i] is not None]
        if not have:
            continue
        day = max(r[0] for r in have)
        try:
            back = (
                datetime.date.fromisoformat(day) - datetime.timedelta(days=28)
            ).isoformat()
        except ValueError:
            back = None
        lines.append(
            {
                "name": name,
                "value": next(r[i] for r in have if r[0] == day),
                "day": day,
                "earlier": next((r[i] for r in have if r[0] == back), None),
            }
        )
    return lines


def overview_totals(conn):
    """For each property with an overview: {property, exported, through, not_indexed, indexed}, the numbers the
    chart ends with (None when it has none)."""
    newest = {}
    for r in store.reports(conn, kind="overview"):
        newest.setdefault(r["property"], r)
    return [
        {
            "property": prop,
            "exported": r["exported"],
            "through": r["through"],
            **{
                k: next(
                    (
                        c["value"]
                        for c in chart_lines(r["chart"])
                        if c["name"].lower() == name
                    ),
                    None,
                )
                for k, name in (("not_indexed", "not indexed"), ("indexed", "indexed"))
            },
        }
        for prop, r in newest.items()
    ]


def report_groups(conn, props=None, members=False):
    """The Search Console reports as groups of kind "report": one for each reason of the newest overview of a
    property (and of a drill-down no overview has), with its validation, its pages, `critical` and the change
    since the previous overview; with a drill-down of the reason its `refresh` counts (since_import and the
    URLs of the drill-down before), the first three URLs as examples, all of them with members=True, each with
    what Google answered since the import. `props` limits the properties. The caller sets the ids."""
    found = [r for r in store.reports(conn) if props is None or r["property"] in props]
    rows = {r["id"]: store.report_rows(conn, r["id"]) for r in found}
    groups = []
    for prop in dict.fromkeys(r["property"] for r in found):
        mine = [r for r in found if r["property"] == prop]
        overviews = [r for r in mine if r["kind"] == "overview"]
        drills = {}
        for r in mine:
            if r["kind"] == "drilldown":
                drills.setdefault(r["reason"], []).append(r)
        chains = (
            {x["reason"]: overviews for x in rows[overviews[0]["id"]]}
            if overviews
            else {}
        )
        chains.update({k: v for k, v in drills.items() if k not in chains})
        for reason, chain in chains.items():
            row = next(x for x in rows[chain[0]["id"]] if x["reason"] == reason)
            prior = chain[1] if len(chain) > 1 else None
            past = (
                None
                if prior is None
                else next(
                    (x["pages"] for x in rows[prior["id"]] if x["reason"] == reason), 0
                )
            )
            pages = row["pages"] or 0
            examples, refresh = [], None
            if reason in drills:
                top, *older = drills[reason]
                got = answered_since(conn, top)
                examples = [
                    {
                        "where": u["url"],
                        "detail": f"{got[u['url']][1]}: {got[u['url']][0]}"
                        if u["url"] in got
                        else "not inspected since the import",
                        "link": None,
                    }
                    for u in store.report_urls(conn, top["id"])
                ]
                refresh = {
                    k: v
                    for k, v in since_import(conn, top, rows[top["id"]]).items()
                    if k not in ("property", "reason", "validation")
                } | {
                    "previous": len(store.report_urls(conn, older[0]["id"]))
                    if older
                    else None
                }
            groups.append(
                {
                    "kind": "report",
                    "site": prop,
                    "property": prop,
                    "code": "search-console-report",
                    "severity": "error" if row["critical"] else "warning",
                    "source": row["source"] or "Google",
                    "reason": reason,
                    "pattern": "",
                    "count": pages,
                    "previous": past,
                    "change": None if past is None else pages - past,
                    "since": prior and {"import": prior["imported"][:10]},
                    "examples": examples[:3],
                    "action": engines.GOOGLE_STATES.get(reason, ("",) * 5)[4],
                    "link": engines.REPORT_URL.format(urllib.parse.quote(prop, safe="")),
                    "under": None,
                    "absorbs": 0,
                    "validation": row["validation"],
                    "critical": bool(row["critical"]),
                    "refresh": refresh,
                    **({"members": examples} if members else {}),
                }
            )
    return sorted(groups, key=lambda g: (g["property"], not g["critical"], -g["count"]))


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
            g["link"] = engines.REPORT_URL.format(urllib.parse.quote(prop, safe=""))
        g["since"] = old and {"snapshot": old["id"]}
    reports = report_groups(conn, site_properties(sites, host), members)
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
                "chart": chart_lines(r["chart"]),
            }
            for r in reports
        ],
    }
    return output.finish(
        a, d, lambda d: show_issues(d, a.all), 1 if d["counts"]["error"] else 0
    )


def show_issues(d, all=False):
    """The text of `issues`: the snapshot, the groups, the count and the Search Console reports."""
    if d["snapshot"] is None:
        output.out.print(NO_SNAPSHOT)
        return
    output.out.print(
        f"[muted]findings of snapshot {d['snapshot']['id']}, finished {store.minute(d['snapshot']['finished'])} UTC[/]"
    )
    output.show_findings(d, all)
    show_reports(d, all)


def show_reports(d, all=False):
    """For each property with a report: where it comes from, a table of its reasons (validation, pages, the
    change since the previous overview, how the URLs of a drill-down answered since its import), the lines of its
    chart, and with all the URLs of each drill-down."""
    groups = [g for g in d["groups"] if g["kind"] == "report"]
    for prop in dict.fromkeys(g["property"] for g in groups):
        mine = [i for i in d["imports"] if i["property"] == prop]
        top = next((i for i in mine if i["kind"] == "overview"), mine[0])
        output.out.print(
            f"\n[strong]Search Console report of {escape(output.printable(prop))}[/] "
            f"[muted](exported {top['exported']}"
            + (f", data to {top['through']}" if top["through"] else "")
            + ")[/]"
        )
        t = output.table(
            "reason",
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
                escape(output.printable(g["source"])),
                escape(output.printable(g["validation"] or "-")),
                str(g["count"]),
                "-" if c is None else "new" if g["previous"] == 0 else f"{c:+d}",
                "-"
                if r is None
                else f"{r['inspected']} of {r['urls']}: [good]{r['fixed']} fixed[/], "
                f"{r['changed']} changed, [bad]{r['still']} still[/]",
            )
        output.out.print(t)
        for c in top["chart"]:
            output.out.print(
                f"[muted]{escape(output.printable(c['name']))}: {c['value']} on {c['day']}"
                + ("" if c["earlier"] is None else f" (28 days before: {c['earlier']})")
                + "[/]"
            )
        for g in groups if all else []:
            if g["property"] == prop and g.get("members"):
                output.out.print(f"\n{escape(output.printable(g['reason']))}:")
                for m in g["members"]:
                    output.out.print(
                        f"  {escape(output.printable(m['where']))}  [muted]{escape(output.printable(m['detail']))}[/]"
                    )
