"""What the engines know and report, read live: which sites they know, their findings for sync, and the `bing status` and `google perf` commands."""

import datetime
import json
import urllib.parse

from rich.markup import escape

from indexwatch import bing_api, config, google_api, output, url_list, urltools, web

NOT_IN_BING = "host not in Bing Webmaster"


def listed_sites():
    """What each source lists: (the verified Bing sites, the Search Console hosts, the config hosts as URLs).
    A source that is not connected lists none."""
    bing = bing_api.bing_sites() if config.bing_connected() else []
    google = google_api.google_hosts() if config.google_connected() else []
    return bing, google, [f"https://{h}/" for h in config.CFG["sites"]]


def all_sites():
    """Every host to look at: the verified Bing sites, then the Search Console and config hosts.

    Bing and Search Console count only when connected. Exits with code 2 and a hint when there is no host.
    """
    bing, google, configured = listed_sites()
    sites = bing + [h for h in dict.fromkeys(google + configured) if h not in bing]
    if not sites:
        output.die(
            "no sites to look at.\nTo check a site without an account: indexwatch check SITE\n"
            "To connect an engine: indexwatch connect bing, or indexwatch connect google"
        )
    return sites


def bing_site_status(site):
    """(the crawl and traffic row of one Bing site, the rows of its sitemaps)."""
    cs = sorted(
        bing_api.bing_rows("GetCrawlStats", siteUrl=site),
        key=lambda r: bing_api.day(r["Date"]),
    )
    tr = bing_api.bing_rows("GetRankAndTrafficStats", siteUrl=site)
    c = cs[-1] if cs else None

    c30, c60 = (
        bing_api.window(cs, "CrawledPages", 30),
        bing_api.window(cs, "CrawledPages", 60),
    )
    row = {
        "site": site,
        "indexed": c and c.get("InIndex"),
        "http_2xx": c and c.get("Code2xx"),
        "http_4xx": c["Code4xx"] if c else 0,
        "http_5xx": c["Code5xx"] if c else 0,
        "inbound_links": c and c.get("InLinks"),
        "crawled_30d": c30,
        "crawled_prev_30d": c60 - c30,
        "impressions_30d": bing_api.window(tr, "Impressions", 30),
        "clicks_30d": bing_api.window(tr, "Clicks", 30),
    }

    feeds = [
        {
            "site": site,
            "sitemap": f["Url"],
            "status": f["Status"],
            "urls": f.get("UrlCount"),
            "last_crawled_days": bing_api.bing_days_ago(f["LastCrawled"]),
        }
        for f in bing_api.bing_rows("GetFeeds", siteUrl=site)
        if urltools.same_site(site, f["Url"])
    ]
    return row, feeds


def bing_quota_doc(sites):
    """The daily and monthly URL quota of the first site, or None when Bing gives none."""
    q = bing_api.bing_quota(sites[0]) if sites else None
    if not q:
        return None

    return {"daily": q["DailyQuota"], "monthly": q["MonthlyQuota"]}


def bing_url_check(path, sites):
    """(the Bing answers for the URL list at `path`, whether a lookup failed)."""
    urls = {"known": 0, "unknown": [], "skipped": []}
    lookups_failed = False
    stop = bing_api.LookupStop()
    with output.status("Bing: checking URLs") as st:
        for n, u in enumerate(url_list.read_list(path), 1):
            st.update(f"Bing: checking URLs {n}")
            site = bing_api.bing_site_of(u, sites)
            if site is None:
                urls["skipped"].append({"url": u, "reason": no_site_reason(u, sites)})
                continue

            if stop.why:
                lookups_failed = True
                urls["skipped"].append(
                    {"url": u, "reason": bing_api.stop_note(stop.why)}
                )
                continue

            cols, why = bing_api.bing_lookup_values(*bing_api.url_info(site, u))
            stop.record(why)
            if cols is None:
                lookups_failed = True
                urls["skipped"].append({"url": u, "reason": why})
            elif not cols["b_known"]:
                urls["unknown"].append(u)
            else:
                urls["known"] += 1

    return urls, lookups_failed


def cmd_bing_status(a):
    sites = bing_api.bing_sites()
    d = {"sites": [], "sitemaps": [], "quota": None, "urls": None}
    for site in sites:
        row, feeds = bing_site_status(site)
        d["sites"].append(row)
        d["sitemaps"] += feeds

    d["quota"] = bing_quota_doc(sites)

    lookups_failed = False
    if a.urls:
        d["urls"], lookups_failed = bing_url_check(
            a.list or config.CFG["url_list"], sites
        )

    return output.finish(a, d, show_bing_status, 3 if lookups_failed else 0)


def no_site_reason(url, sites):
    """Why no Bing site covers the page: the host is not in Bing, or Bing has it only under the other scheme."""
    _, other = bing_api.sites_of_pages(sites, urltools.origin(url) + "/")
    return (
        NOT_IN_BING
        if other is None
        else f"Bing has only {other}, not the scheme of the page"
    )


def show_bing_status(d):
    num = (
        "indexed",
        "2xx",
        "4xx",
        "5xx",
        "inbound",
        "crawled 30d",
        "crawled before",
        "impressions 30d",
        "clicks",
    )

    def known(n):
        return "?" if n is None else output.num(n)

    t = output.table("site", *num, right=num)
    for s in d["sites"]:
        t.add_row(
            output.short(s["site"]).rstrip("/"),
            known(s["indexed"]),
            known(s["http_2xx"]),
            output.num(s["http_4xx"], "bad"),
            output.num(s["http_5xx"], "bad"),
            known(s["inbound_links"]),
            output.num(s["crawled_30d"]),
            output.num(s["crawled_prev_30d"]),
            output.num(s["impressions_30d"]),
            output.num(s["clicks_30d"]),
        )

    # the status column is only worth a column when a sitemap is not fine
    show_status = any(f["status"] != "Success" for f in d["sitemaps"])
    cols = ("sitemap", "status", "urls", "last crawled")
    maps = output.table(
        *(c for c in cols if show_status or c != "status"), right=("urls",)
    )
    for f in d["sitemaps"]:
        cells = [output.short(f["sitemap"])]
        if show_status:
            style = "good" if f["status"] == "Success" else "unsure"
            cells.append(f"[{style}]{escape(f['status'])}[/]")

        cells += [
            "?" if f["urls"] is None else output.num(f["urls"]),
            "never"
            if f["last_crawled_days"] is None
            else output.age(f["last_crawled_days"]),
        ]
        maps.add_row(*cells)

    output.out.print(t)

    urls = [s["site"] for s in d["sites"]]
    if any(direct_children(x, urls) for x in urls):
        output.out.print("[muted]a parent site's row includes its subdomains[/]")

    output.out.print()
    output.out.print(maps)

    if d["urls"]:
        u = d["urls"]
        output.out.print(
            f"\nURL check: known to Bing [good]{u['known']}[/], unknown [unsure]{len(u['unknown'])}[/], not checked [unsure]{len(u['skipped'])}[/]"
        )

        for x in u["unknown"]:
            output.out.print(f"  [unsure]unknown[/]     {output.short(x)}")
        for x in u["skipped"]:
            output.out.print(
                f"  [unsure]not checked[/] {output.short(x['url'])}  [muted]({escape(x['reason'])})[/]"
            )


def perf_property(a, svc):
    """The property `google perf` reads: that of --site, else the only one the account has."""
    props = google_api.gsc_props(svc)
    if a.site:
        return google_api.property_of(
            f"https://{web.site_host(a.site)}/", props
        ) or output.die(f"{a.site} is not in Search Console. Run: indexwatch doctor")

    if len(props) == 1:
        return props[0]

    output.die(
        "the account has "
        + ("no properties" if not props else f"{len(props)} properties")
        + ". Choose one with --site HOST, or run: indexwatch doctor"
    )


def perf_sitemaps(svc, site):
    """The sitemaps Search Console holds for the property, as rows."""
    return [
        {
            "sitemap": m["path"],
            "errors": int(m.get("errors", 0)),
            "warnings": int(m.get("warnings", 0)),
            "downloaded": m.get("lastDownloaded", "-")[:10],
            "pending": bool(m.get("isPending")),
        }
        for m in google_api.gsc_sitemaps(svc, site)
    ]


def perf_totals(svc, site):
    """The clicks and impressions by day, as {"through", "history_since", "windows", "months"}."""
    end = google_api.final_data_end()
    rows = google_api.query_rows(
        svc,
        site,
        {
            "startDate": str(end - datetime.timedelta(days=480)),
            "endDate": str(end),
            "dimensions": ["date"],
            "rowLimit": 1000,
        },
    )
    by = {r["keys"][0]: r for r in rows}

    def win(a, b):
        sel = [
            r
            for k, r in by.items()
            if a <= (end - datetime.date.fromisoformat(k)).days < b
        ]
        return sum(r["clicks"] for r in sel), sum(r["impressions"] for r in sel)

    windows = []
    for lab, (x, y) in (
        ("last 30 days", (0, 30)),
        ("previous 30", (30, 60)),
        ("days 60-90", (60, 90)),
    ):
        c, i = win(x, y)
        windows.append({"window": lab, "clicks": c, "impressions": i})

    months = {}
    for k, r in by.items():
        m = months.setdefault(k[:7], [0, 0])
        m[0] += r["clicks"]
        m[1] += r["impressions"]

    return {
        "through": str(end),
        "history_since": min(by) if by else None,
        "windows": windows,
        "months": [
            {"month": m, "clicks": c, "impressions": i}
            for m, (c, i) in sorted(months.items())
        ],
    }


def perf_top(svc, site, end, days, top, dimension):
    """The `top` best pages or queries (the `dimension`) of the window ending on `end`, without `site:` rows."""
    rows = google_api.query_rows(
        svc,
        site,
        {
            "startDate": google_api.window_start(end, days),
            "endDate": str(end),
            "dimensions": [dimension],
            "rowLimit": top + 20,
        },
    )

    return [
        {
            "clicks": r["clicks"],
            "impressions": r["impressions"],
            "position": r["position"],
            dimension: r["keys"][0],
        }
        for r in rows
        if not r["keys"][0].startswith("site:")
    ][:top]


def cmd_google_perf(a):
    svc = google_api.gsc()
    site = perf_property(a, svc)

    sitemaps = perf_sitemaps(svc, site)
    totals = perf_totals(svc, site)
    end = datetime.date.fromisoformat(totals["through"])
    d = {
        "sitemaps": sitemaps,
        "history_since": totals["history_since"],
        "windows": totals["windows"],
        "months": totals["months"],
        "days": a.days,
        "through": totals["through"],
        "top_pages": perf_top(svc, site, end, a.days, a.top, "page"),
        "top_queries": perf_top(svc, site, end, a.days, a.top, "query"),
    }

    return output.finish(a, d, show_google_perf)


WINDOW_LABELS = {
    "last 30 days": "last 30 days",
    "previous 30": "30 to 60 days ago",
    "days 60-90": "60 to 90 days ago",
}


def perf_site(rows):
    """The one origin all the pages of `rows` are on, else None."""
    origins = {urltools.origin(r["page"]) for r in rows}
    return origins.pop() if len(origins) == 1 else None


def show_google_perf(d):
    # the state column is only worth a column when a sitemap is pending
    show_state = any(m["pending"] for m in d["sitemaps"])
    cols = ("sitemap", "errors", "warnings", "downloaded", "state")
    maps = output.table(
        *(c for c in cols if show_state or c != "state"),
        title="Sitemaps",
        right=("errors", "warnings"),
    )

    for m in sorted(d["sitemaps"], key=lambda m: m["sitemap"]):
        cells = [
            output.short(m["sitemap"]),
            output.num(m["errors"], "bad"),
            output.num(m["warnings"], "unsure"),
            m["downloaded"],
        ]
        if show_state:
            cells.append("[unsure]pending[/]" if m["pending"] else "[good]ok[/]")

        maps.add_row(*cells)

    output.out.print(maps)

    t = output.table(
        "window",
        "clicks",
        "impressions",
        right=("clicks", "impressions"),
        title="Clicks and impressions",
    )

    for w in d["windows"]:
        t.add_row(
            WINDOW_LABELS.get(w["window"], w["window"]),
            output.num(w["clicks"]),
            output.num(w["impressions"]),
        )

    output.out.print()
    output.out.print(t)

    mt = output.table(
        "month",
        "clicks",
        "impressions",
        right=("clicks", "impressions"),
        title="By month",
    )

    for m in d["months"]:
        mt.add_row(m["month"], output.num(m["clicks"]), output.num(m["impressions"]))

    output.out.print()
    output.out.print(mt)

    for by, key, word in (
        ("page", "top_pages", "pages"),
        ("query", "top_queries", "queries"),
    ):
        site = perf_site(d[key]) if by == "page" else None
        host = f" on {output.short(site).rstrip('/')}" if site else ""

        tt = output.table(
            "clicks",
            "impressions",
            "position",
            by,
            title=f"Top {word}{host}, last {d['days']} days",
            right=("clicks", "impressions", "position"),
        )

        for r in d[key]:
            tt.add_row(
                output.num(r["clicks"], "good"),
                output.num(r["impressions"]),
                f"{r['position']:.1f}",
                output.safe(output.short_place(r[by], site))
                if site
                else output.short(r[by]),
            )

        output.out.print()
        output.out.print(tt)

        if by == "query":
            output.out.print(
                "[muted]queries starting with site: are hidden here, but counted in the totals above[/]"
            )

    output.out.print(
        f"\n[muted]history since {d['history_since']}, data to {d['through']} (final days only)[/]"
    )


def subtract_children(rows, children):
    """The rows minus the per-date sum of the children's rows, never below 0.

    A parent site's crawl-stats rows include its subdomains, so the children are subtracted.
    """
    sub = {}
    for r in children:
        t = sub.setdefault(
            bing_api.day(r["Date"]), dict.fromkeys(bing_api.CRAWL_FIELDS, 0)
        )
        for k in bing_api.CRAWL_FIELDS:
            t[k] += r[k]

    return [
        {
            **r,
            **{
                k: max(0, r[k] - sub.get(bing_api.day(r["Date"]), {}).get(k, 0))
                for k in bing_api.CRAWL_FIELDS
            },
        }
        for r in rows
    ]


def direct_children(site, sites):
    """The sites one level below `site`.

    Bing rows nest. The row of app.example.com already includes docs.app.example.com, so example.com subtracts app only.
    """
    host = {x: urllib.parse.urlsplit(x).netloc for x in sites}

    def under(a, b):
        return host[a].endswith("." + host[b])

    return [
        x
        for x in sites
        if under(x, site) and not any(under(x, y) and under(y, site) for y in sites)
    ]


def crawl_issue_label(issue):
    """A short name for one crawl issue, so two different issues on a host stay apart."""
    if isinstance(issue, dict):
        for key in ("Url", "Issue", "Type"):
            if isinstance(issue.get(key), str):
                return urltools.bare(issue[key])
    return json.dumps(issue, ensure_ascii=False)[:80]


def bing_scheme_finding(host, bing_site, base, urls):
    """Bing has the host only under the other scheme than its pages, so no Bing site covers the pages."""
    pages = urltools.page_base(base, urls)
    return output.fnd(
        "bing-site-scheme",
        "warning",
        "Bing",
        host,
        f"Bing Webmaster has {bing_site} but the pages are on {pages}: no Bing site covers them, "
        "so they are not looked up",
        f"Bing Webmaster > Add site > {pages}",
    )


# Each row is (crawl stats key, finding code, what the count counts, severity, advice).
def one_or_more(n, what):
    """A CRAWL_COUNTS text for n of them: "URLs return 4xx", and for 1 "URL returns 4xx", "connection timeout"."""
    if n != 1:
        return what

    if what.startswith("URLs return "):
        return "URL returns " + what.removeprefix("URLs return ")
    if what.startswith("URLs "):
        return "URL " + what.removeprefix("URLs ")

    return what.removesuffix("s")


CRAWL_COUNTS = [
    (
        "Code4xx",
        "bing-client-errors",
        "URLs return 4xx",
        "error",
        "fix or redirect the broken URLs",
    ),
    (
        "Code5xx",
        "bing-server-errors",
        "URLs return 5xx",
        "error",
        "check the server",
    ),
    (
        "BlockedByRobotsTxt",
        "bing-blocked-by-robots",
        "URLs blocked by robots.txt",
        "warning",
        "check that this is intended",
    ),
    (
        "ConnectionTimeout",
        "bing-timeouts",
        "connection timeouts",
        "warning",
        "check hosting speed",
    ),
    (
        "DnsFailures",
        "bing-dns-failures",
        "DNS failures",
        "error",
        "check DNS",
    ),
    (
        "ContainsMalware",
        "bing-malware",
        "URLs flagged as malware",
        "error",
        "clean the site and request a review",
    ),
]


def bing_findings(sites=None, only=None, data=None, ghosts=None):
    """The findings from Bing's site reports.

    Args:
      sites: The verified Bing sites. Defaults to asking Bing.
      only: Hosts to report on. Their direct child sites are read too, so they can be subtracted.
      data: When given, filled with what was read: {site: {"stats": rows, "feeds": rows, "failed": [methods]}}.
      ghosts: Search Console host URLs that Bing may lack. Defaults to asking Google when it is connected.
    """
    f, data = [], {} if data is None else data
    sites = bing_api.bing_sites() if sites is None else sites

    if ghosts is None:
        ghosts = google_api.google_hosts() if config.google_connected() else []

    report = [s for s in sites if only is None or urltools.host(s) in only]
    kids = {s: direct_children(s, sites) for s in report}

    f += missing_host_findings(ghosts, sites)
    stats = read_crawl_stats(data, report, kids)
    for site in report:
        f += bing_site_findings(data, site, stats, kids[site])

    return f


def read_report(data, site, method):
    """The rows of a Bing report of a site. A report that failed is noted in data[site]["failed"]."""
    rows, ok = bing_api.bing_ok(method, siteUrl=site)
    if not ok:
        data.setdefault(site, {}).setdefault("failed", []).append(method)
    return rows


def missing_host_findings(ghosts, sites):
    return [
        output.fnd(
            "bing-host-missing",
            "warning",
            "Bing",
            urltools.bare(h),
            "host is in Search Console but not in Bing Webmaster",
            "Bing Webmaster > Add site > Import from Google Search Console",
        )
        for h in ghosts
        if h not in sites
    ]


def read_crawl_stats(data, report, kids):
    """{site: crawl stats rows by date} for the sites to report and their child sites, stored in data too."""
    stats = {
        site: sorted(
            read_report(data, site, "GetCrawlStats"),
            key=lambda r: bing_api.day(r["Date"]),
        )
        for site in dict.fromkeys(report + [k for v in kids.values() for k in v])
    }

    for site, rows in stats.items():
        data.setdefault(site, {})["stats"] = rows

    return stats


def bing_site_findings(data, site, stats, kids):
    """The findings of one Bing site: crawl issues, the newest crawl stats, its sitemaps, blocked URLs."""
    host = urltools.bare(site)
    if any(data[k].get("failed") for k in kids):
        data[site].setdefault("failed", []).append("GetCrawlStats of a child site")

    f = crawl_issue_findings(host, read_report(data, site, "GetCrawlIssues"))

    rows, own = stats[site], ""
    if kids:
        rows, own = (
            subtract_children(rows, [r for x in kids for r in stats[x]]),
            " (subdomains excluded)",
        )

    f += crawl_stats_findings(host, rows, own)
    feeds = read_report(data, site, "GetFeeds")
    data[site]["feeds"] = feeds
    f += bing_sitemap_findings(site, feeds)

    if read_report(data, site, "GetBlockedUrls"):
        f.append(
            output.fnd(
                "bing-urls-blocked",
                "info",
                "Bing",
                host,
                "URLs are blocked in Bing Webmaster",
                "check that they should stay blocked",
            )
        )

    return f


def crawl_issue_findings(host, issues):
    f = []
    for i in issues:
        label = crawl_issue_label(i)
        root = host.rstrip("/")
        where = label if label.startswith(f"{root}/") else f"{root}/{label}"

        f.append(
            output.fnd(
                "bing-crawl-issue",
                "error",
                "Bing",
                where,
                f"crawl issue {label}",
                "see Bing Webmaster > Reports",
            )
        )

    return f


def crawl_stats_findings(host, rows, own):
    """The findings from the newest crawl stats row, plus the crawl errors of the last 14 days of data.

    Args:
      own: Text appended to each finding when child sites were subtracted from the rows.
    """
    if not rows:
        return []

    c = rows[-1]
    f = [
        output.fnd(
            code, sev, "Bing", host, f"{c[key]} {one_or_more(c[key], what)}{own}", advice
        )
        for key, code, what, sev, advice in CRAWL_COUNTS
        if c[key]
    ]

    latest = bing_api.day(c["Date"])
    errs = [
        r
        for r in rows
        if r["CrawlErrors"] and (latest - bing_api.day(r["Date"])).days < 14
    ]

    if errs:
        last = max(bing_api.day(r["Date"]) for r in errs)
        total = sum(r["CrawlErrors"] for r in errs)

        f.append(
            output.fnd(
                "bing-crawl-errors",
                "warning" if (latest - last).days <= 2 else "info",
                "Bing",
                host,
                f"{total} crawl errors in the last 14 days of data, latest {last} (data runs to {latest}){own}",
                "the Bing UI (Site Explorer) shows which URLs",
            )
        )

    return f


def bing_sitemap_findings(site, feeds):
    f = []
    for fd in feeds:
        if urltools.same_site(site, fd["Url"]):
            n = bing_api.bing_days_ago(fd["LastCrawled"])
            if fd["Status"] != "Success":
                code, sev = "bing-sitemap-status", "error"
                text = f"sitemap status {fd['Status']}"
                advice = "fix the sitemap or run indexwatch bing submit --apply"
            elif n is None:
                code, sev = "bing-sitemap-stale", "info"
                text = "sitemap not read by Bing yet"
                advice = "give Bing a few days, then run indexwatch bing submit --apply --force"
            elif n > 30:
                code, sev = "bing-sitemap-stale", "warning"
                text = f"sitemap not read for {n} days"
                advice = "indexwatch bing submit --apply --force"
            else:
                continue

            f.append(
                output.fnd(code, sev, "Bing", urltools.bare(fd["Url"]), text, advice)
            )

    return f


def google_sitemap_findings(sitemaps):
    f = []
    for m in sitemaps:
        if int(m.get("errors", 0)):
            f.append(
                output.fnd(
                    "google-sitemap-errors",
                    "error",
                    "Google",
                    urltools.bare(m["path"]),
                    f"sitemap has {output.plural(int(m['errors']), 'error')}",
                    "open it in Search Console",
                )
            )

        if int(m.get("warnings", 0)):
            f.append(
                output.fnd(
                    "google-sitemap-warnings",
                    "warning",
                    "Google",
                    urltools.bare(m["path"]),
                    f"sitemap has {output.plural(int(m['warnings']), 'warning')}",
                    "open it in Search Console",
                )
            )

        if m.get("isPending"):
            f.append(
                output.fnd(
                    "google-sitemap-pending",
                    "warning",
                    "Google",
                    urltools.bare(m["path"]),
                    f"sitemap pending since {m.get('lastSubmitted', '?')[:10]}",
                    "resubmit it in Search Console",
                )
            )

    return f


def untracked_findings(untracked):
    """One finding for each host that has Google impressions and is not tracked.

    Args:
      untracked: Entries of {host, property, urls}. The property and the URL count are stored with the finding.
    """
    return [
        output.fnd(
            "google-host-untracked",
            "warning",
            "Google",
            u["host"],
            f"{output.plural(u['urls'], 'URL')} of {u['host']} "
            f"{'have' if u['urls'] != 1 else 'has'} Google impressions in the last 28 days, but the host is not tracked",
            f'track it: add [sites."{u["host"]}"] to the config',
            property=u["property"],
            count=u["urls"],
        )
        for u in untracked
    ]


def untracked_text(u):
    """The sentence for one untracked host u = {host, urls}: its Google impressions, and how to track it."""
    return (
        f"{u['host']} has {output.plural(u['urls'], 'URL')} with Google impressions in the last 28 days; "
        f'to track it add [sites."{u["host"]}"] to the config'
    )


def discover():
    """([{host, base, engines}], Bing site URLs) for every site the config and the connected engines know.

    The engines entry lists which of "bing" and "google" know the host.
    """
    found = {}

    def add(url, engine=None):
        host = urltools.host(url)
        s = found.setdefault(
            host, {"host": host, "base": urltools.origin(url) + "/", "engines": []}
        )
        if engine and engine not in s["engines"]:
            s["engines"].append(engine)

    bing, google, configured = listed_sites()
    for s in bing:
        add(s, "bing")
    for s in google:
        add(s, "google")
    for s in configured:
        add(s)

    return list(found.values()), bing
