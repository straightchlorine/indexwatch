"""Taking a snapshot, and choosing the tracked sites."""

import urllib.parse
from pathlib import Path

from rich.markup import escape

from indexwatch import (
    audit,
    bing_api,
    config,
    diagnosis,
    engines,
    gather,
    output,
    snapshots,
    store,
    url_list,
    urltools,
    web,
)


def config_findings(count):
    """Hosts whose sitemaps list a different number of pages than the config expects. count(host) = the number
    of sitemap pages the caller already knows, None to skip the host."""
    f = []
    for host, s in config.CFG["sites"].items():
        if "pages" in s:
            n = count(host)
            if n is not None and n != s["pages"]:
                f.append(
                    output.fnd(
                        "config-pages-mismatch",
                        "warning",
                        "Config",
                        host,
                        f"sitemap lists {n} pages, config expects {s['pages']}",
                        "check the sitemap, or update pages in the config",
                    )
                )

    return f


def database():
    return str(Path(config.CFG["data_dir"]) / "history.db")


def cmd_sites(a):
    conn = config.open_store() if a.only or a.all else config.open_store_ro()
    try:
        if a.only:
            store.set_tracked(
                conn, list(dict.fromkeys(web.site_host(x) for x in a.only))
            )
        elif a.all:
            store.set_tracked(conn, [])

        chosen, counts = store.tracked(conn), store.page_counts(conn)
    finally:
        conn.close()

    found, _ = engines.discover()
    rows = {s["host"]: s for s in found}
    for h in chosen:
        rows.setdefault(h, {"host": h, "engines": []})

    d = {
        "database": database(),
        "chosen": bool(chosen),
        "sites": [
            {
                "host": h,
                "tracked": not chosen or h in chosen,
                "engines": s["engines"],
                "pages": counts.get(h),
            }
            for h, s in rows.items()
        ],
    }

    def render(d):
        if not d["sites"]:
            output.out.print(
                "no sites found. Connect an engine (indexwatch connect bing, indexwatch connect google), "
                "or run: indexwatch sites --only HOST. To see what is set up: indexwatch doctor"
            )
            return

        t = output.table("host", "tracked", "known to", "pages", right=("pages",))
        for s in d["sites"]:
            t.add_row(
                escape(s["host"]),
                "yes" if s["tracked"] else "no",
                ", ".join(s["engines"]) or "-",
                "-" if s["pages"] is None else str(s["pages"]),
            )

        output.out.print(t)
        output.out.print(
            "[muted]sites --only HOST... chooses the tracked sites, sites --all tracks every site again[/]"
            if d["chosen"]
            else "[muted]no choice made: every site is tracked. sites --only HOST... chooses.[/]"
        )

    return output.finish(a, d, render)


def cmd_sync(a):
    config.TODAY = config.today()
    lock = config.lock_sync()
    try:
        bing_on, google_on = config.bing_connected(), config.google_connected()
        n0 = len(output.FAILS)
        found, bsites = engines.discover()
        dfail = (
            len(output.FAILS) > n0
        )  # discover() records only a failed Search Console host list, because a Bing failure exits
        conn = config.open_store()
        try:
            return run_sync(a, conn, found, bsites, bing_on, google_on, dfail)
        finally:
            conn.commit()
            conn.close()
    finally:
        lock.close()


def run_sync(a, conn, found, bsites, bing_on, google_on, dfail=False):
    by_host = {s["host"]: s for s in found}
    tracked, read_hosts = choose_hosts(a, conn, by_host, bing_on, google_on, dfail)
    snap, resumed = store.open_snapshot(conn, config.utc_now())
    if resumed:
        store.keep_hosts(
            conn, snap, tracked
        )  # drops hosts untracked since the interrupted run

    output.progress(
        f"sync: {'continuing' if resumed else 'starting'} snapshot {snap}, "
        f"{len(read_hosts)} of {len(tracked)} sites to read"
    )
    run = gather.Run(a, conn, snap, resumed, by_host, tracked, read_hosts)
    gather.read_sites(run)
    bing = gather.read_bing(run, bsites, bing_on)
    google = gather.read_google(run, google_on, dfail)
    gather.inspect_google(run, google)
    gather.look_up_bing(run, bing)

    write_sites(run, bing, google)
    return finish_sync(run, google)


def choose_hosts(a, conn, by_host, bing_on, google_on, dfail):
    """(the tracked hosts, the ones to read): the chosen sites, else every site the engines and the config know.
    Exits 2 when there is no host, or when a SITE of the command line is not tracked."""
    chosen = store.tracked(conn)
    tracked = chosen or list(by_host)
    if not chosen and not (bing_on and google_on and not dfail):
        # An engine that cannot name its sites this time must not drop them from the tracked set.
        tracked += [h for h in store.last_hosts(conn) if h not in tracked]

    tracked = sorted(tracked)
    if not tracked:
        output.die(
            "no sites to sync.\nConnect an engine: indexwatch connect bing, or indexwatch connect google\n"
            "Or name a site: indexwatch sites --only HOST\n"
            "To see what is set up: indexwatch doctor"
        )

    names = list(dict.fromkeys(web.site_host(x) for x in a.sites))
    for h in names:
        if h not in tracked:
            output.die(f"{h} is not a tracked site (see: indexwatch sites)")

    return tracked, [h for h in tracked if not names or h in names]


# ---------------------------------------------------------------- the findings and the site rows
def write_sites(run, bing, google):
    config_found = config_findings({h: len(r.urls) for h, r in run.reads.items()}.get)
    for host in run.reads:
        write_site(run, bing, google, host, config_found)


def write_site(run, bing, google, host, config_found):
    """Store the findings and the site row of a host read. config_found: the config findings of all hosts."""
    read, data = run.reads[host], run.data[host]
    prev = store.site_snapshot(run.conn, host, run.snap)
    old = store.get_findings(run.conn, prev, host) if prev else []
    before = (store.get_site(run.conn, prev, host) if prev else None) or {}
    f = page_findings(run, host, prev, old)
    f += [x for x in config_found if x["where"] == host]

    data["errors"] = site_errors(read, host, bing, google)
    data["not_connected"] = [
        n for n, on in (("bing", bing.on), ("google", google.on)) if not on
    ]

    data_bing, found = bing_site(read, host, bing, google, old)
    if data_bing is not None:
        data["bing"] = data_bing

    f += found
    data_google, found = google_site(run, host, google, old, before, f)
    if data_google is not None:
        data["google"] = data_google

    f += found
    store.replace_findings(run.conn, run.snap, host, output.absorb(f))
    store.put_site(run.conn, run.snap, host, data)
    run.conn.commit()


def page_findings(run, host, prev, old):
    """The findings of the page audit. A page whose audit failed keeps its old findings, one that was fetched has
    its own; an incomplete audit must not rebuild the site's findings from less."""
    read = run.reads[host]
    by_where = {}
    for x in old:
        by_where.setdefault((x["source"], x["where"]), []).append(x)

    f = []
    for u in read.urls:
        f += (
            read.page_findings[u]
            if u in read.page_findings
            else by_where.get(("Page", urltools.bare(u)), [])
        )

    incomplete = bool(read.bad and prev)
    if incomplete:
        f += [x for x in old if x["source"] == "Page" and x["code"] in audit.HOST_CODES]
    else:
        facts = {p["url"]: p for p in store.pages(run.conn, run.snap, {host})}
        f += audit.cross_findings(facts) + audit.og_findings(read.extras)

    if read.urls and not incomplete:
        netloc = urllib.parse.urlsplit(read.base).netloc
        f += audit.host_findings(
            urltools.origin(read.base),
            list(read.extras["icons"].get(netloc, ())),
            netloc in read.extras["inline"],
            guess_api=False,
        )

    if read.missing:
        f += audit.missing_findings([read.base])

    return f


def site_errors(read, host, bing, google):
    errs = []
    if read.bad:
        errs.append(f"{len(read.bad)} pages could not be fetched")

    if host in google.now:
        errs += [
            f"Google: {x} could not be read" for x in google.unread[google.prop[host]]
        ]
        if google.now[host]["failed"]:
            errs.append(f"{google.now[host]['failed']} Google inspections failed")
        if google.known[host]["failed"]:
            errs.append(
                f"{google.known[host]['failed']} Google inspections of other URLs failed"
            )

    if host in bing.site_of:
        errs += [
            f"Bing: {m} failed"
            for m in bing.data.get(bing.site_of[host], {}).get("failed", [])
        ]
        if bing.traffic.get("failed"):
            errs.append("Bing: the traffic could not be read")
        if bing.now[host]["failed"]:
            errs.append(f"{bing.now[host]['failed']} Bing lookups failed")

    if google.hosts_unknown and host not in google.now:
        errs.append("Google: the host list could not be read")

    return errs


def bing_site(read, host, bing, google, old):
    """(the Bing part of the site data, the Bing findings of the host); no data when Bing is not connected."""
    kept = [x for x in old if x["source"] == "Bing"]
    if not bing.on:  # keeps what the last snapshot knew, as the page values do
        return None, kept

    site = bing.site_of.get(host)
    if not site:
        data = {
            "known": False,
            **(
                {"other_site": bing.other_scheme[host]}
                if host in bing.other_scheme
                else {}
            ),
        }
    else:
        data = {
            **bing_api.bing_numbers(
                site,
                bing.data.get(site, {}),
                str(bing.traffic.get("through") or "") or None,
            ),
            **bing.now[host],
        }

    mine = [x for x in bing.findings if x["where"].split("/")[0].lower() == host]
    if host in bing.other_scheme and not site:
        mine.append(
            engines.bing_scheme_finding(
                host, bing.other_scheme[host], read.base, read.urls
            )
        )

    if (  # a host only the config names: it has a Search Console property, and Bing has no site of it
        not site
        and host not in bing.other_scheme
        and host in google.prop
        and not any(x["code"] == "bing-host-missing" for x in mine)
    ):
        mine += engines.missing_host_findings([read.base], bing.sites)

    return data, kept if site and data["failed_reports"] else mine


def old_sitemap_findings(old):
    """The Google sitemap findings of the earlier snapshot. google-sitemap-unsubmitted is not one of them: it is
    worked out again each run."""
    return [
        x
        for x in old
        if x["source"] == "Google"
        and x["code"].startswith("google-sitemap-")
        and x["code"] != "google-sitemap-unsubmitted"
    ]


def host_sitemaps(host, maps):
    """The sitemaps of the host in a list Search Console gave (None when it could not be read)."""
    return [m for m in maps or [] if urltools.host(m["path"]) == host]


def google_numbers(run, host, google, before):
    """The Google site data of a host that Search Console knows and this run read: its inspections, the traffic
    window, the sitemaps. before: the site data of the earlier snapshot."""
    p = google.prop[host]
    maps = google.maps[p]
    return {
        **google.now[host],
        "failed_urls": sorted(
            ((google.failed_before[host] - google.tried) | google.failed_now)
            & set(run.reads[host].urls)
        ),
        "stopped": google.why_left[p] if google.now[host]["left"] else None,
        "other": {
            **google.known[host],
            "stopped": google.known_why.get(p) if google.known[host]["left"] else None,
        },
        "traffic": {
            "days": gather.TRAFFIC_DAYS,
            "through": google.info[p].get("through"),
        },
        **sitemap_data(maps, host_sitemaps(host, maps), before),
    }


def google_site(run, host, google, old, before, page_f):
    """(the Google part of the site data, the Google findings of the host); no data when Google is not connected.
    The findings of the pages are worked out from the stored answers, so a page whose lookup failed keeps the
    findings of its last answer. before: the site data of the earlier snapshot, page_f: the findings of the page
    audit."""
    f, data, gsc = (
        [],
        None,
        None,
    )  # gsc: what Search Console says of its sitemaps; None when it is not known
    if google.on:
        data = {
            "known": host in google.now or (None if google.hosts_unknown else False),
            "property": google.prop.get(host),
        }

        if host in google.now:
            data.update(google_numbers(run, host, google, before))
            maps = google.maps[google.prop[host]]
            if maps is not None:
                gsc = sitemap_dates(maps)

            f += (
                engines.google_sitemap_findings(host_sitemaps(host, maps))
                if maps is not None
                else old_sitemap_findings(old)
            )

    if not google.on or (google.hosts_unknown and host not in google.now):
        f += old_sitemap_findings(old)  # keeps the earlier sitemap findings, as for Bing

    kept = kept_sitemaps(before)
    if gsc is None and kept is not None:
        gsc = {
            m["path"]: {"downloaded": m["downloaded"], "submitted": m["submitted"]}
            for m in kept
        }

    return data, f + google_findings(run, host, google, before, page_f, gsc)


def sitemap_data(maps, mine, before):
    """The sitemap part of the Google site data: the sitemaps of the host in the list Search Console gave
    (`maps`, None when the list could not be read) and the day it was read. A list that could not be read keeps
    what the earlier snapshot had, so a failure is no change: the list is not "no sitemap"."""
    if maps is None:
        g = before.get("google") or {}
        return {k: g[k] for k in ("sitemaps", "sitemaps_read") if k in g}

    return {
        "sitemaps": [
            {
                "path": m["path"],
                "errors": int(m.get("errors", 0)),
                "warnings": int(m.get("warnings", 0)),
                "pending": bool(m.get("isPending")),
                "downloaded": m.get("lastDownloaded"),
                "submitted": m.get("lastSubmitted"),
            }
            for m in mine
        ],
        "sitemaps_read": str(config.TODAY),
    }


def kept_sitemaps(before):
    """The sitemaps of the earlier snapshot's Search Console list when they can stand for it: the list was read
    (`sitemaps_read`; a list of an older snapshot has no such day, and counts when it names a sitemap), else None."""
    g = before.get("google") or {}
    kept = g.get("sitemaps")
    if kept is None or not (g.get("sitemaps_read") or kept):
        return None

    return kept if all("downloaded" in m for m in kept) else None


def sitemap_dates(maps):
    """{sitemap: {downloaded, submitted}} from the sitemaps of the Search Console API."""
    return {
        m["path"]: {
            "downloaded": m.get("lastDownloaded"),
            "submitted": m.get("lastSubmitted"),
        }
        for m in maps
    }


def google_findings(run, host, google, before, page_f, gsc):
    """The findings about what Google knows of the pages of the host and of the URLs it knows outside the
    sitemaps, worked out from the stored answers, then the root causes over them. gsc is None when the sitemaps
    Search Console has are not known: nothing is then said about them."""
    pages = store.pages(run.conn, run.snap, {host})
    urls = {p["url"] for p in pages}
    answers = store.answers(
        run.conn, [(p["url"], p["g_checked"]) for p in pages if p["g_checked"]]
    )

    codes = {}
    for x in page_f:
        if x["source"] == "Page":
            codes.setdefault(x["where"], set()).add(x["code"])

    listed = run.reads[host].listed if gsc is not None else {}
    site = diagnosis.site_facts(
        host,
        pages,
        answers,
        listed,
        gsc or {},
        {u: codes.get(urltools.bare(u), set()) for u in urls},
    )

    prop = google.prop.get(host) or (before.get("google") or {}).get("property")
    known = gather.known_outside_pages(run.conn, prop, {host}, urls) if prop else []
    kanswers = store.answers(
        run.conn, [(k["url"], k["checked"]) for k in known if k["checked"]]
    )

    f = diagnosis.google_url_findings(pages, answers, site)
    f += diagnosis.known_url_findings(host, known, kanswers, site)
    return (
        f
        + diagnosis.sitemap_unsubmitted(listed, gsc or {}, f)
        + diagnosis.query_duplicates(host, pages, answers, known, kanswers, f)
    )


def untracked_hosts(run, google):
    """[{host, property, urls}] of the hosts that have Google impressions and are not tracked: those the
    properties read in this run name, and those the earlier snapshot named for a property not read in this one."""
    found = {
        (h, p): n for p, hosts in google.untracked.items() for h, n in hosts.items()
    }

    earlier = [
        s for s in store.snapshots(run.conn) if s["finished"] and s["id"] < run.snap
    ]
    for x in store.get_findings(run.conn, earlier[0]["id"], "") if earlier else []:
        if (
            x["code"] == "google-host-untracked"
            and x.get("property") not in google.search
            and x["where"] not in run.tracked
        ):
            found.setdefault((x["where"], x.get("property")), x.get("count", 0))

    return [{"host": h, "property": p, "urls": n} for (h, p), n in sorted(found.items())]


def finish_sync(run, google):
    """Store the findings across sites, finish the snapshot and print what changed."""
    conn, snap = run.conn, run.snap
    untracked = untracked_hosts(run, google)
    store.replace_findings(
        conn,
        snap,
        "",
        url_list.list_findings(
            config.CFG["url_list"],
            [p["url"] for p in store.pages(conn, snap)],
            run.failed_sitemaps,
        )
        + engines.untracked_findings(untracked),
    )
    store.finish_snapshot(conn, snap, config.utc_now())
    done = [x for x in store.snapshots(conn) if x["finished"]]
    me = next(x for x in done if x["id"] == snap)
    before = next((x for x in done if x["id"] < snap), None)
    changes = snapshots.changes_doc(conn, before, me)

    d = {
        "snapshot": snap,
        "resumed": run.resumed,
        "database": database(),
        "sites": [{"host": h, **run.data[h]} for h in run.tracked],
        "untracked": untracked,
        "skipped": skipped_work(run),
        "changes": changes,
    }

    return output.finish(run.a, d, show_sync, 1 if changes["worse"] else 0)


def skipped_work(run):
    """What this run left undone: sites carried forward, inspections and lookups left for a later run."""
    skipped = []
    for h in run.tracked:
        c = run.data[h].get("carried")
        if c:
            skipped.append(
                {"host": h, "what": "the whole site, carried forward", "why": c["why"]}
            )

        g = run.data[h].get("google") or {}
        if g.get("left"):
            skipped.append(
                {
                    "host": h,
                    "what": f"{g['left']} Google inspections",
                    "why": g["stopped"],
                }
            )

        other = g.get("other") or {}
        if other.get("left"):
            skipped.append(
                {
                    "host": h,
                    "what": f"{other['left']} Google inspections of other URLs",
                    "why": other["stopped"],
                }
            )

        b = run.data[h].get("bing") or {}
        if b.get("left"):
            skipped.append(
                {
                    "host": h,
                    "what": f"{b['left']} Bing lookups",
                    "why": bing_api.stop_note(b["stopped"]),
                }
            )

    return skipped


def show_sync(d):
    for s in d["sites"]:
        c = s.get("carried")
        if c:
            output.out.print(
                f"[strong]{escape(s['host'])}[/]: {s.get('pages', 0)} pages carried forward "
                + (f"from snapshot {c['from']}" if c["from"] else "(nothing to carry)")
                + f": {escape(c['why'])}"
            )
            continue

        bits = [f"{s.get('pages', 0)} pages"]
        if "audit" in s:
            bits.append(f"audited {s['audit']['fetched']}")
            if s["audit"]["incomplete"]:
                bits.append(f"[bad]{s['audit']['incomplete']} not fetched[/]")

        g, b = s.get("google"), s.get("bing")
        if g and g["known"]:
            o = g.get("other") or {}
            bits.append(
                f"Google inspected {g['inspected']}"
                + (f", {g['left']} left ({g['stopped']})" if g["left"] else "")
                + (f", [bad]{g['failed']} failed[/]" if g["failed"] else "")
                + (f" and {o['inspected']} other URLs" if o.get("inspected") else "")
                + (
                    f", {o['left']} other URLs left ({o['stopped']})"
                    if o.get("left")
                    else ""
                )
            )

        if b and b["known"]:
            bits.append(
                f"Bing looked up {b['looked_up']}"
                + (
                    f", {b['left']} not checked ({bing_api.stop_note(b['stopped'])})"
                    if b["left"]
                    else ""
                )
                + (f", [bad]{b['failed']} failed[/]" if b["failed"] else "")
            )

        if g is not None and g["known"] is None:
            bits.append("Google not read")
        elif g is not None and not g["known"]:
            bits.append("not in Search Console")
        if b is not None and not b["known"]:
            bits.append(
                f"Bing has only {escape(b['other_site'])}, not the scheme of the pages"
                if "other_site" in b
                else "not known to Bing"
            )

        bits += [f"{n} not connected" for n in s.get("not_connected", [])]
        output.out.print(f"[strong]{escape(s['host'])}[/]: {', '.join(bits)}")

    for u in d["untracked"]:
        output.out.print(
            "[unsure]not tracked:[/] "
            + escape(
                f"{u['host']} has {u['urls']} URL{'s' if u['urls'] != 1 else ''} with Google impressions in the last 28 days; "
                f'to track it add [sites."{u["host"]}"] to the config'
            )
        )

    for n in sorted({n for s in d["sites"] for n in s.get("not_connected", [])}):
        output.out.print(
            f"[muted]{n.capitalize()} is not connected: run indexwatch connect {n}[/]"
        )

    output.out.print(
        f"\nsnapshot {d['snapshot']} {'continued and ' if d['resumed'] else ''}finished; data in {escape(d['database'])}\n"
    )
    snapshots.show_changes(d["changes"])
