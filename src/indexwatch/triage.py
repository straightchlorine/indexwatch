"""`triage`: every finding group of the latest snapshot with a label and a default decision, for one read-only pass.

The label says whether a page finding is still in the live HTML (LIVE), gone from it (FIXED), only in the
live check (NEW), no finding about the HTML (ENGINE: from Google, Bing, the URL list or the config) or not
checked live, or not completely enough to say that it is gone (SNAPSHOT). The decision is a default
an agent or a person acts on: FIX-REPO, BY-HAND, WAIT, IGNORE, ASK-OWNER, or JUDGE when no rule knows it.
"""

import contextlib
import urllib.parse

from rich.markup import escape

from indexwatch import audit, config, diagnosis, output, snapshots, store, urltools, web

# code -> default decision; Google's not-indexed findings are decided by their state (BY_REASON)
DECISION = {
    "page-status": "FIX-REPO",
    "shell": "FIX-REPO",
    "app-shell": "FIX-REPO",
    "canonical-missing": "FIX-REPO",
    "title-missing": "FIX-REPO",
    "title-length": "FIX-REPO",
    "title-duplicate": "FIX-REPO",
    "description-missing": "FIX-REPO",
    "description-long": "FIX-REPO",
    "description-duplicate": "FIX-REPO",
    "h1-count": "FIX-REPO",
    "noindex-meta": "ASK-OWNER",
    "noindex-header": "ASK-OWNER",
    "api-header-missing": "FIX-REPO",
    "lang-missing": "FIX-REPO",
    "viewport-missing": "FIX-REPO",
    "img-alt-missing": "FIX-REPO",
    "icon-none": "FIX-REPO",
    "icon-broken": "FIX-REPO",
    "jsonld-invalid": "FIX-REPO",
    "og-missing": "FIX-REPO",
    "og-mismatch": "FIX-REPO",
    "og-image-missing": "FIX-REPO",
    "og-image-broken": "FIX-REPO",
    "twitter-missing": "FIX-REPO",
    "lastmod-missing": "FIX-REPO",
    "lastmod-bad": "FIX-REPO",
    "lastmod-future": "FIX-REPO",
    "google-query-duplicates": "FIX-REPO",
    "description-short": "IGNORE",
    "bing-client-errors": "BY-HAND",
    "bing-crawl-errors": "BY-HAND",
    "google-sitemap-errors": "BY-HAND",
    "list-file-missing": "BY-HAND",
}

BY_REASON = {
    "Crawled - currently not indexed": "WAIT",
    "Discovered - currently not indexed": "BY-HAND",
    "URL is unknown to Google": "BY-HAND",
    "Alternate page with proper canonical tag": "IGNORE",
    "Page with redirect": "IGNORE",
    "Excluded by 'noindex' tag": "ASK-OWNER",
    "Duplicate without user-selected canonical": "FIX-REPO",
    "Redirect error": "FIX-REPO",
}

# decisions that leave nothing to do now; any other one makes the exit code 1
QUIET = ("IGNORE", "WAIT")
LABELS = ("LIVE", "FIXED", "NEW", "ENGINE", "SNAPSHOT")
STYLES = {"LIVE": "bad", "NEW": "bad", "FIXED": "good", "SNAPSHOT": "unsure"}


class HomePage(audit.PageFacts):
    """The facts of a home page, and the (host, page_key) of each page its <a> tags link."""

    def __init__(self, url):
        super().__init__(url)
        self.links = set()

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)

        href = dict(attrs).get("href")
        if tag == "a" and href:
            with contextlib.suppress(ValueError):  # a malformed href links no page
                url = self.resolve(href.strip())
                self.links.add((urltools.host(url), page_key(url)))


def page_key(url):
    """The path and query of a URL in one spelling, so that two links to one page compare equal."""
    u = urllib.parse.urlsplit(url)
    path = urllib.parse.unquote(u.path).rstrip("/") or "/"
    return f"{path}?{u.query}" if u.query else path


def decide(code, reason, text):
    """The default decision of a finding: a noindex is the owner's call, Google states by state, else by code."""
    if code.startswith("google-") and "noindex" in text:
        return "ASK-OWNER"

    if reason in BY_REASON:
        return BY_REASON[reason]

    if code == "google-not-indexed":
        return BY_REASON.get(text, "JUDGE")

    return DECISION.get(code, "JUDGE")


def answered(site, code, place):
    """True when the live check of `site` would have found `code` at `place` if it was still there: the page
    answered, or the whole check was complete. Only the second will do for a finding about several pages."""
    if site["complete"]:
        return True

    return code not in audit.HOST_CODES and place in site["pages_read"]


def live_state(code, before, now, site):
    """The label of a page finding: its places in the snapshot (`before`) against those of the live check (`now`)."""
    gone = before - now
    unknown = {w for w in gone if not answered(site, code, w)}
    counts = {
        "LIVE": len(before & now),
        "SNAPSHOT": len(unknown),
        "FIXED": len(gone - unknown),
    }

    found = {k: n for k, n in counts.items() if n}
    if len(found) == 1:
        return next(iter(found))

    return ", ".join(f"{k} {n}" for k, n in found.items())


def home_links(base, homes):
    """The page_key of each page of the site at `base` that its home page links, or None when that page does not
    answer. `homes` keeps the answer for each site."""
    if base not in homes:
        status, final, _, html = web.fetch_full(f"{base}/")
        page = HomePage(final)
        page.feed(html)

        ours = {
            urltools.host(base),
            urltools.host(final),
        }  # the home page may redirect to www
        homes[base] = (
            {key for h, key in page.links if h in ours} if status == 200 else None
        )

    return homes[base]


def link_claim(base, where, homes):
    """What the home page says about the claim that Google names only one referrer of the page `where`.

    Google's list of referring pages is a sample, so the claim is wrong whenever the home page links the page.
    `homes` is None when no site may be read.
    """
    links = None if homes is None else home_links(base, homes)
    if links is None:
        return "home page not fetched: UNVERIFIED"
    if page_key("https://" + where) in links:
        return "the claim is WRONG: the home page links it"

    return "the home page's HTML does not link it"


def link_note(base, members, homes):
    """link_claim for the members of a group that Google names only one referrer of, or "" when there is none.
    A claim that does not hold for the whole group says for how many pages it does, and names up to three."""
    said = {}
    for m in members:
        if diagnosis.GOOGLE_NAMES in (m.get("detail") or ""):
            claim = link_claim(base, m["where"], homes)
            said.setdefault(claim, []).append("/" + m["where"].partition("/")[2])

    return "; ".join(
        claim
        if len(paths) == len(members)
        else f"{claim} ({len(paths)} of {len(members)}: {', '.join(paths[:3])}{', ...' if len(paths) > 3 else ''})"
        for claim, paths in said.items()
    )


def members_of(g):
    return g.get("members") or g["examples"]


def group_row(g, host, text, live_by, checked, links):
    """One row of the table for an `issues` group. links = its link_note."""
    example = g["examples"][0] if g["examples"] else {}
    where = example.get("where", "")
    f = text.get((g["code"], where), {})
    what = f.get("finding") or g.get("reason") or ""
    detail = f.get("detail") or example.get("detail") or ""

    if g["source"] != "Page":
        state = "ENGINE"
    elif host not in checked:
        state = "SNAPSHOT"
    else:
        before = {m["where"] for m in members_of(g)}
        now = live_by.get((host, g["code"]), set())
        state = live_state(g["code"], before, now, checked[host])

    return {
        "state": state,
        "severity": g["severity"],
        "decision": "IGNORE"
        if state == "FIXED"
        else decide(g["code"], g.get("reason") or "", what),
        "code": g["code"],
        "count": g["count"],
        "pattern": g["pattern"],
        "finding": what,
        "links": links,
        "example": where,
        "detail": detail,
        "action": g["action"],
    }


def triage_doc(status, issues, changes, live, site=None, bases=None):
    """The document of `triage`, from the documents of status, issues, changes and check (None: no live check).

    `bases` has the scheme and host of a site that is not at https://. With `site`, `issues` holds the groups of that site only. The Search Console reports are then those of its
    property, which may cover more sites, so they keep a section of their own.
    """
    snap = status["snapshot"]
    checked = {
        urltools.host(s["site"]): s
        for s in (live or {}).get("sites", [])
        if s["reachable"]
    }

    text = {(f["code"], f["where"]): f for f in issues["findings"]}
    live_by, live_text = {}, {}
    for f in (f for s in checked.values() for f in s["findings"]):
        place = f["where"]
        live_by.setdefault((output.site_of(place), f["code"]), set()).add(place)
        live_text[(f["code"], place)] = f

    known = {s["host"]: s for s in status["sites"] if site in (None, s["host"])}
    sites, homes = [], None if live is None else {}
    for host in sorted({g["site"] or "" for g in issues["groups"]} | set(known)):
        s = known.get(host, {})
        rows = []

        unknown = [
            u["url"]
            for u in status.get("bing_unknown", [])
            if urltools.host(u["url"]) == host
        ]
        if unknown:
            rows.append(
                {
                    "state": "ENGINE",
                    "severity": "info",
                    "decision": "WAIT",
                    "code": "bing-unknown",
                    "count": len(unknown),
                    "pattern": "",
                    "finding": "pages Bing does not know yet",
                    "links": "",
                    "example": unknown[0].split("://")[-1],
                    "detail": "",
                    "action": "wait for Bing to read the sitemap; `indexwatch bing submit --urls` sends them (dry run first)",
                }
            )

        groups = sorted(
            (g for g in issues["groups"] if (g["site"] or "") == host and g["count"]),
            key=lambda g: (output.SEVERITIES.get(g["severity"], 3), g["code"]),
        )
        for g in groups:
            base = (bases or {}).get(host, f"https://{host}")
            links = link_note(base, members_of(g), homes)
            rows.append(group_row(g, host, text, live_by, checked, links))

        seen = {(g["code"], m["where"]) for g in groups for m in members_of(g)}
        for (h, code), wheres in sorted(live_by.items()):
            new = {w for w in wheres if (code, w) not in seen}
            if h == host and new:
                first = live_text[(code, min(new))]
                rows.append(
                    {
                        "state": "NEW",
                        "severity": first["severity"],
                        "decision": decide(code, "", first["finding"]),
                        "code": code,
                        "count": len(new),
                        "pattern": "",
                        "finding": first["finding"],
                        "links": "",
                        "example": min(new),
                        "detail": "only in the live check, not in the snapshot",
                        "action": first.get("action", ""),
                    }
                )

        sites.append(
            {
                "host": host,
                **{
                    k: s.get(k)
                    for k in (
                        "pages",
                        "google_indexed",
                        "google_looked_up",
                        "bing_known",
                        "bing_looked_up",
                    )
                },
                "checked": host in checked,
                "rows": rows,
            }
        )

    lost = [
        {
            "host": c["host"],
            "kind": key,
            "url": item.get("url") if isinstance(item, dict) else item,
        }
        for c in (changes or {}).get("sites", [])
        if site in (None, c["host"])
        for key in ("google_lost", "bing_lost", "status_changed")
        for item in c.get(key, [])
    ]
    rows = [r for s in sites for r in s["rows"]]

    return {
        "snapshot": {
            "id": snap["id"],
            "finished": snap["finished"],
            "age_days": int(snapshots.seconds_since(snap["finished"]) // 86400),
            "through": status.get("through"),
            "partial": bool(status.get("unfinished") or status.get("sync_running")),
        },
        "live": live is not None,
        "sites": sites,
        "changes": {
            "counts": {
                k: v
                for k, v in (changes or {}).get("counts", {}).items()
                if v and k != "total"
            },
            "lost": lost,
        },
        "labels": {k: sum(r["state"].split(" ")[0] == k for r in rows) for k in LABELS},
        "to_do": sum(r["decision"] not in QUIET for r in rows),
    }


def triage_lines(d):
    """The table of `triage` as plain lines: a header, then per site its line and three lines per row."""
    s = d["snapshot"]
    through = ", ".join(f"{k} {v}" for k, v in (s["through"] or {}).items())
    lines = [
        f"snapshot {s['id']} finished {s['finished']} ({s['age_days']} days ago), traffic through {through}"
    ]
    if s["age_days"] > 7:
        lines.append("  OLD: run `indexwatch sync` for fresh data; triaged anyway")
    if s["partial"]:
        lines.append("  a sync is unfinished or running: numbers may be partial")
    if not d["live"]:
        lines.append(
            "  no live check (--no-live): page findings are as the snapshot saw them"
        )

    for site in d["sites"]:
        head = site["host"] or "(general)"
        if site["pages"] is not None:
            head += (
                f"  pages {site['pages']}, Google indexed {site['google_indexed']}/{site['google_looked_up']}"
                f", Bing known {site['bing_known']}/{site['bing_looked_up']}"
            )
        if site["host"] and d["live"] and not site["checked"]:
            head += "  (no live check)"
        lines += ["", head]

        for r in site["rows"]:
            pattern = f" {r['pattern']}" if r["pattern"] else ""
            links = f"  [links: {r['links']}]" if r["links"] else ""
            lines.append(
                f"  {r['state']:9} {r['severity']:7} {r['decision']:9} {r['code']} x{r['count']}{pattern}: {r['finding']}{links}"
            )
            lines.append(
                f"      example {r['example']}"
                + (f" ({r['detail']})" if r["detail"] else "")
            )
            lines.append(f"      tool says: {r['action']}")

    lines += [
        "",
        f"changes since the previous snapshot: {d['changes']['counts'] or 'none'}",
    ]
    lines += [f"  {x['host']}: {x['kind']} {x['url']}" for x in d["changes"]["lost"]]
    lines += [
        "",
        "groups: "
        + ", ".join(f"{k} {v}" for k, v in d["labels"].items())
        + f"; to do now: {d['to_do']}",
    ]

    return lines


def show_triage(d, path=None):
    """Print the table, the state of each row in its colour; with `path`, write it there and print one line."""
    lines = triage_lines(d)
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        output.out.print(
            f"{escape(path)}: {len(lines)} lines; {escape(lines[-1])}",
            highlight=False,
            soft_wrap=True,
        )
        return

    for line in lines:
        word = line.strip().split(" ")[0]
        text = escape(line)
        if word in STYLES and line.startswith("  " + word):
            text = text.replace(word, f"[{STYLES[word]}]{word}[/]", 1)
        output.out.print(text, highlight=False, soft_wrap=True)


def check_output(a):
    """Exits 2 when -o cannot be used: tried before the live check, which takes minutes."""
    if getattr(a, "json", False):
        output.die("--json prints to stdout: redirect it, or leave --json out to use -o")

    try:
        open(a.output, "a").close()
    except OSError as e:
        output.die(f"cannot write {a.output}: {e.strerror}")


def live_site(base):
    """The check_site document of one site, every page checked, with the places of the pages that answered."""
    read = []
    doc = audit.check_site(base, None, 0, social=True, read=read)
    return {**doc, "pages_read": set(read)}


def cmd_triage(a):
    conn = config.open_store_ro()
    try:
        snap, newer = snapshots.latest_snapshot(conn)
        if not snap:
            output.die(snapshots.NO_SNAPSHOT)

        done = store.finished_snapshots(conn)
        old = done[1] if len(done) > 1 else None
        sites = store.sites(conn, snap["id"])
        host = snapshots.chosen_host(a.site, snap, sites)

        status = snapshots.status_doc(conn, snap, newer)
        issues = snapshots.issues_doc(conn, snap, old, sites, host, members=True)
        changes = snapshots.changes_doc(conn, old, snap)
        bases = {
            p["host"]: urltools.origin(p["url"]) for p in store.pages(conn, snap["id"])
        }
    finally:
        conn.close()

    if a.output:
        check_output(a)

    live = None
    if not a.no_live:
        hosts = (
            [host]
            if host
            else [
                s["host"]
                for s in status["sites"]
                if s["findings"]["error"] or s["findings"]["warning"]
            ]
        )
        live = {"sites": [live_site(bases.get(h, f"https://{h}")) for h in hosts]}

    d = triage_doc(status, issues, changes, live, host, bases)
    return output.finish(
        a, d, lambda d: show_triage(d, a.output), 1 if d["to_do"] else 0
    )
