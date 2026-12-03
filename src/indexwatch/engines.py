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
    """Every host to look at: the hosts in the config, the verified Bing sites when Bing is connected, and the Search
    Console sitemap hosts when Google is connected. With none of them, exit 2 and say what to do."""
    bing, google, configured = listed_sites()
    sites = bing + [h for h in dict.fromkeys(google + configured) if h not in bing]
    if not sites:
        output.die(
            "no sites to look at.\nTo check a site without an account: indexwatch check SITE\n"
            "To connect an engine: indexwatch connect bing, or indexwatch connect google"
        )
    return sites


def cmd_bing_status(a):
    sites = bing_api.bing_sites()
    d = {"sites": [], "sitemaps": [], "quota": None, "urls": None}
    for site in sites:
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
        d["sites"].append(
            {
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
        )
        for f in bing_api.bing_rows("GetFeeds", siteUrl=site):
            if urltools.same_site(site, f["Url"]):
                d["sitemaps"].append(
                    {
                        "site": site,
                        "sitemap": f["Url"],
                        "status": f["Status"],
                        "urls": f.get("UrlCount"),
                        "last_crawled_days": bing_api.bing_days_ago(f["LastCrawled"]),
                    }
                )
    q = bing_api.bing_quota(sites[0]) if sites else None
    if q:
        d["quota"] = {"daily": q["DailyQuota"], "monthly": q["MonthlyQuota"]}
    lookups_failed = False
    if a.urls:
        d["urls"] = {"known": 0, "unknown": [], "skipped": []}
        with output.err.status("checking URLs in Bing") as st:
            for n, u in enumerate(
                url_list.read_list(a.list or config.CFG["url_list"]), 1
            ):
                st.update(f"checking URLs in Bing {n}")
                site = bing_api.bing_site_of(u, sites)
                if site is None:
                    d["urls"]["skipped"].append(
                        {"url": u, "reason": no_site_reason(u, sites)}
                    )
                    continue
                cols, why = bing_api.bing_lookup_values(*bing_api.url_info(site, u))
                if cols is None:
                    lookups_failed = True
                    d["urls"]["skipped"].append({"url": u, "reason": why})
                elif not cols["b_known"]:
                    d["urls"]["unknown"].append(u)
                else:
                    d["urls"]["known"] += 1
    return output.finish(a, d, show_bing_status, 3 if lookups_failed else 0)


def no_site_reason(url, sites):
    """Why no Bing site covers the page: the host has none, or only one of the other scheme than the page's."""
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
        "prev 30d",
        "impr 30d",
        "clicks",
    )
    t = output.table("site", *num, right=num)
    for s in d["sites"]:
        t.add_row(
            output.short(s["site"]),
            "?" if s["indexed"] is None else str(s["indexed"]),
            "?" if s["http_2xx"] is None else str(s["http_2xx"]),
            f"[red]{s['http_4xx']}[/]" if s["http_4xx"] else "0",
            f"[red]{s['http_5xx']}[/]" if s["http_5xx"] else "0",
            "?" if s["inbound_links"] is None else str(s["inbound_links"]),
            str(s["crawled_30d"]),
            str(s["crawled_prev_30d"]),
            str(s["impressions_30d"]),
            str(s["clicks_30d"]),
        )
    maps = output.table("sitemap", "status", "urls", "last crawled", right=("urls",))
    for f in d["sitemaps"]:
        maps.add_row(
            output.short(f["sitemap"]),
            f"[{'green' if f['status'] == 'Success' else 'yellow'}]{escape(f['status'])}[/]",
            str(f["urls"]),
            "never"
            if f["last_crawled_days"] is None
            else output.age(f["last_crawled_days"]),
        )
    output.out.print(t)
    output.out.print("[dim]a parent site's row includes its subdomains[/]")
    output.out.print()
    output.out.print(maps)
    if d["quota"]:
        output.out.print(
            f"\nURL submission quota left (first site): [bold]{d['quota']['daily']}[/]/day, {d['quota']['monthly']}/month"
        )
    if d["urls"]:
        u = d["urls"]
        output.out.print(
            f"\nURL check: known to Bing [green]{u['known']}[/], unknown [red]{len(u['unknown'])}[/], throttled (not checked) [yellow]{len(u['skipped'])}[/]"
        )
        for x in u["unknown"]:
            output.out.print(f"  [red]UNKNOWN[/]   {output.short(x)}")
        for x in u["skipped"]:
            output.out.print(
                f"  [yellow]THROTTLED[/] {output.short(x['url'])}  [dim]({escape(x['reason'])})[/]"
            )


def google_totals(svc, site):
    end = google_api.final_data_end()
    body = {
        "startDate": str(end - datetime.timedelta(days=480)),
        "endDate": str(end),
        "dimensions": ["date"],
        "rowLimit": 1000,
    }
    rows = google_api.ex(svc.searchanalytics().query(siteUrl=site, body=body)).get(
        "rows", []
    )
    by = {r["keys"][0]: r for r in rows}

    def win(a, b):
        sel = [
            r
            for k, r in by.items()
            if a <= (end - datetime.date.fromisoformat(k)).days < b
        ]
        return sum(r["clicks"] for r in sel), sum(r["impressions"] for r in sel)

    return end, by, win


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


def cmd_google_perf(a):
    svc = google_api.gsc()
    site = perf_property(a, svc)
    d = {
        "sitemaps": [],
        "history_since": None,
        "windows": [],
        "months": [],
        "days": a.days,
        "through": None,
        "top_pages": [],
        "top_queries": [],
    }
    for m in google_api.gsc_sitemaps(svc, site):
        d["sitemaps"].append(
            {
                "sitemap": m["path"],
                "errors": int(m.get("errors", 0)),
                "warnings": int(m.get("warnings", 0)),
                "downloaded": m.get("lastDownloaded", "-")[:10],
                "pending": bool(m.get("isPending")),
            }
        )
    end, by, win = google_totals(svc, site)
    d["through"] = str(end)
    d["history_since"] = min(by) if by else None
    for lab, (x, y) in (
        ("last 30 days", (0, 30)),
        ("previous 30", (30, 60)),
        ("days 60-90", (60, 90)),
    ):
        c, i = win(x, y)
        d["windows"].append({"window": lab, "clicks": c, "impressions": i})
    months = {}
    for k, r in by.items():
        m = months.setdefault(k[:7], [0, 0])
        m[0] += r["clicks"]
        m[1] += r["impressions"]
    d["months"] = [
        {"month": m, "clicks": c, "impressions": i}
        for m, (c, i) in sorted(months.items())
    ]

    for dim, key in (("page", "top_pages"), ("query", "top_queries")):
        body = {
            "startDate": google_api.window_start(end, a.days),
            "endDate": str(end),
            "dimensions": [dim],
            "rowLimit": a.top + 20,
        }
        rows = google_api.ex(svc.searchanalytics().query(siteUrl=site, body=body)).get(
            "rows", []
        )
        d[key] = [
            {
                "clicks": r["clicks"],
                "impressions": r["impressions"],
                "position": r["position"],
                dim: r["keys"][0],
            }
            for r in rows
            if not r["keys"][0].startswith("site:")
        ][: a.top]
    return output.finish(a, d, show_google_perf)


def show_google_perf(d):
    maps = output.table("sitemap", "errors", "warnings", "downloaded", "state")
    for m in d["sitemaps"]:
        maps.add_row(
            output.short(m["sitemap"]),
            f"[red]{m['errors']}[/]" if m["errors"] else "0",
            f"[yellow]{m['warnings']}[/]" if m["warnings"] else "0",
            m["downloaded"],
            "[yellow]pending[/]" if m["pending"] else "[green]ok[/]",
        )
    output.out.print(maps)
    t = output.table(
        "window",
        "clicks",
        "impressions",
        right=("clicks", "impressions"),
        title=f"Google, history since {d['history_since']}, to {d['through']}",
    )
    for w in d["windows"]:
        t.add_row(w["window"], str(w["clicks"]), str(w["impressions"]))
    output.out.print()
    output.out.print(t)
    mt = output.table("month", "clicks", "impressions", right=("clicks", "impressions"))
    for m in d["months"]:
        mt.add_row(m["month"], str(m["clicks"]), str(m["impressions"]))
    output.out.print()
    output.out.print(mt)
    for dim, key, title in (
        ("page", "top_pages", f"top pages, last {d['days']} days to {d['through']}"),
        (
            "query",
            "top_queries",
            f"top queries, last {d['days']} days to {d['through']} (queries starting with site: are hidden)",
        ),
    ):
        tt = output.table(
            "clicks", "impr", "pos", dim, title=title, right=("clicks", "impr", "pos")
        )
        for r in d[key]:
            tt.add_row(
                f"[green]{r['clicks']}[/]" if r["clicks"] else "0",
                str(r["impressions"]),
                f"{r['position']:.1f}",
                output.short(r[dim]),
            )
        output.out.print()
        output.out.print(tt)
    output.out.print(
        f"\n[dim]note: the windows above end {d['through']}, the last day with final data. "
        "The totals include queries starting with site:[/]"
    )


GOOGLE_ADVICE = {
    "Crawled - currently not indexed": "Google read it and chose not to index it: make the page more substantial or distinct, link to it from other pages",
    "Discovered - currently not indexed": "known but not crawled yet: link to it internally, keep the sitemap current, request indexing in Search Console",
    "URL is unknown to Google": "not discovered: confirm it is in the sitemap and linked from other pages, then request indexing in Search Console",
    "Soft 404": "Google sees an empty or error-like page: add real content, or return a proper 404",
    "Duplicate without user-selected canonical": "Google found a duplicate: set a canonical to the preferred URL",
    "Page with redirect": "the URL redirects: list the final URL in the sitemap",
    "Blocked by robots.txt": "robots.txt blocks it: remove the rule if it should be indexed",
    "Not found (404)": "the URL returns 404: fix it or remove it from the sitemap",
}


def subtract_children(rows, children):
    """A parent site's crawl-stats rows include its subdomains: rows minus the per-date sum of the children's rows, floored at 0."""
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
    """Sites one level below `site`. Rows nest: app.example.com's row already includes docs.app.example.com, so example.com subtracts app only."""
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


# (crawl stats key, finding code, what the count counts, severity, advice)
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
    """Findings from Bing's site reports. sites = the verified Bing sites (default: ask Bing), only = report just
    the sites of these hosts (their direct child sites are read too, to subtract them), ghosts = the Search Console
    host URLs to compare with the Bing sites (default: ask Google when it is connected). `data`, when given, is
    filled with what was read: {site: {"stats": rows, "feeds": rows, "failed": [methods that failed]}}."""
    f, data = [], {} if data is None else data
    sites = bing_api.bing_sites() if sites is None else sites
    if ghosts is None:
        ghosts = google_api.google_hosts() if config.google_connected() else []
    report = [
        s
        for s in sites
        if only is None or urllib.parse.urlsplit(s).netloc.lower() in only
    ]
    kids = {s: direct_children(s, sites) for s in report}
    f += missing_host_findings(ghosts, sites)
    stats = read_crawl_stats(data, report, kids)
    for site in report:
        f += bing_site_findings(data, site, stats, kids[site])
    return f


def read_report(data, site, method):
    """The rows of a Bing report of a site; a report that failed is noted in data[site]["failed"]."""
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
    """{site: crawl stats rows by date} for the sites to report and their child sites; also kept in data."""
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
            " (own: subdomain rows subtracted)",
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
    """Findings from the newest of the crawl stats rows; own says if child sites were subtracted."""
    if not rows:
        return []
    c = rows[-1]
    f = [
        output.fnd(code, sev, "Bing", host, f"{c[key]} {what}{own}", advice)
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
                "which URLs is only visible in the Bing UI (Site Explorer)",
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
                    f"sitemap has {m['errors']} errors",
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
                    f"sitemap has {m['warnings']} warnings",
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


def google_url_findings(rows):
    f = []
    for r in rows:
        u, state = urltools.bare(r["url"]), r.get("coverageState", "")
        if r["verdict"] != "PASS":
            f.append(
                output.fnd(
                    "google-not-indexed",
                    "warning",
                    "Google",
                    u,
                    state,
                    GOOGLE_ADVICE.get(state, "see the URL in Search Console"),
                )
            )
        for key, code, ok, advice in (
            (
                "pageFetchState",
                "google-fetch-failed",
                "SUCCESSFUL",
                "Google could not fetch the page",
            ),
            (
                "robotsTxtState",
                "google-robots-blocked",
                "ALLOWED",
                "robots.txt blocks Google",
            ),
            (
                "indexingState",
                "google-indexing-forbidden",
                "INDEXING_ALLOWED",
                "the page forbids indexing (noindex?)",
            ),
        ):
            if (
                r.get(key) and r[key] != ok and "UNSPECIFIED" not in r[key]
            ):  # UNSPECIFIED = Google has no data yet
                f.append(
                    output.fnd(code, "error", "Google", u, f"{key} {r[key]}", advice)
                )
        if (
            r.get("googleCanonical")
            and r.get("userCanonical")
            and urltools.norm(r["googleCanonical"]) != urltools.norm(r["userCanonical"])
        ):
            f.append(
                output.fnd(
                    "google-canonical-differs",
                    "warning",
                    "Google",
                    u,
                    f"Google chose another canonical: {urltools.bare(r['googleCanonical'])}",
                    "make the pages differ or point the canonical at the preferred URL",
                )
            )
        if r.get("richResults") not in (None, "", "PASS", "VERDICT_UNSPECIFIED"):
            f.append(
                output.fnd(
                    "google-rich-results",
                    "warning",
                    "Google",
                    u,
                    f"rich results {r['richResults']}",
                    "fix the structured data",
                )
            )
    return f


def discover():
    """([{host, base, engines}], Bing site URLs): every site the config and the connected engines know.
    engines says which of "bing" and "google" know the host."""
    found = {}

    def add(url, engine=None):
        host = urllib.parse.urlsplit(url).netloc.lower()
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
