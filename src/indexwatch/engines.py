"""What the engines know and report, read live: which sites they know, their findings for sync, and the `bing status` and `google perf` commands."""

import datetime
import json
import re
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
            f"[bad]{s['http_4xx']}[/]" if s["http_4xx"] else "0",
            f"[bad]{s['http_5xx']}[/]" if s["http_5xx"] else "0",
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
    output.out.print("[muted]a parent site's row includes its subdomains[/]")
    output.out.print()
    output.out.print(maps)
    if d["quota"]:
        output.out.print(
            f"\nURL submission quota left (first site): [strong]{d['quota']['daily']}[/]/day, {d['quota']['monthly']}/month"
        )
    if d["urls"]:
        u = d["urls"]
        output.out.print(
            f"\nURL check: known to Bing [good]{u['known']}[/], unknown [bad]{len(u['unknown'])}[/], throttled (not checked) [unsure]{len(u['skipped'])}[/]"
        )
        for x in u["unknown"]:
            output.out.print(f"  [bad]UNKNOWN[/]   {output.short(x)}")
        for x in u["skipped"]:
            output.out.print(
                f"  [unsure]THROTTLED[/] {output.short(x['url'])}  [muted]({escape(x['reason'])})[/]"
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

    for by, key in (("page", "top_pages"), ("query", "top_queries")):
        body = {
            "startDate": google_api.window_start(end, a.days),
            "endDate": str(end),
            "dimensions": [by],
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
                by: r["keys"][0],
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
            f"[error]{m['errors']}[/]" if m["errors"] else "0",
            f"[warning]{m['warnings']}[/]" if m["warnings"] else "0",
            m["downloaded"],
            "[unsure]pending[/]" if m["pending"] else "[good]ok[/]",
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
    for by, key, title in (
        ("page", "top_pages", f"top pages, last {d['days']} days to {d['through']}"),
        (
            "query",
            "top_queries",
            f"top queries, last {d['days']} days to {d['through']} (queries starting with site: are hidden)",
        ),
    ):
        tt = output.table(
            "clicks", "impr", "pos", by, title=title, right=("clicks", "impr", "pos")
        )
        for r in d[key]:
            tt.add_row(
                f"[good]{r['clicks']}[/]" if r["clicks"] else "0",
                str(r["impressions"]),
                f"{r['position']:.1f}",
                output.short(r[by]),
            )
        output.out.print()
        output.out.print(tt)
    output.out.print(
        f"\n[muted]note: the windows above end {d['through']}, the last day with final data. "
        "The totals include queries starting with site:[/]"
    )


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


# ---------------------------------------------------------------- what Google says about a URL
REPORT_URL = "https://search.google.com/search-console/index?resource_id={}"
THIN_WORDS = 300  # a page with fewer words of text than this is thin
QUERY_MIN = 5  # URLs that differ only by a query parameter before it is a root cause

# label (as the API spells it, in ASCII) -> (severity of a page of the sitemap, severity of another URL, cause,
# fix for a page, fix for another URL). A severity of None means indexed with nothing to report.
GOOGLE_STATES = {
    "Submitted and indexed": (None, None, "", "", ""),
    "Indexed, not submitted in sitemap": (
        "info",
        None,
        "indexed, but Google does not tie it to a sitemap you submitted",
        "check that a sitemap in Search Console lists this exact URL",
        "check that a sitemap in Search Console lists this exact URL",
    ),
    "Indexed, though blocked by robots.txt": (
        "warning",
        "warning",
        "Google indexed it from links without reading it: robots.txt blocks it",
        "allow it in robots.txt; to keep it out of Google, allow crawling and add noindex instead",
        "allow it in robots.txt; to keep it out of Google, allow crawling and add noindex instead",
    ),
    "Page indexed without content": (
        "warning",
        "warning",
        "Google indexed the URL but found no content in it",
        "test the live URL in Search Console; make the text load without blocked scripts or styles",
        "test the live URL in Search Console; make the text load without blocked scripts or styles",
    ),
    "URL is unknown to Google": (
        "warning",
        "info",
        "Google has never seen this URL",
        "make sure a sitemap in Search Console lists it and a page links to it, then request indexing in Search Console",
        "make sure a sitemap in Search Console lists it and a page links to it, then request indexing in Search Console",
    ),
    "Discovered - currently not indexed": (
        "warning",
        "info",
        "Google knows the URL but has not crawled it yet",
        "link to it from pages Google crawls, then request indexing in Search Console",
        "link to it from pages Google crawls, then request indexing in Search Console",
    ),
    "Crawled - currently not indexed": (
        "warning",
        "info",
        "Google read it and chose not to index it for now",
        "make the page more substantial or distinct, and link to it from other pages",
        "make the page more substantial or distinct, and link to it from other pages",
    ),
    "Server error (5xx)": (
        "error",
        "warning",
        "the server answered 5xx when Google crawled",
        "check the server log for the crawl time and fix the error, then Validate fix in Search Console",
        "check the server log for the crawl time and fix the error, then Validate fix in Search Console",
    ),
    "Redirect error": (
        "error",
        "warning",
        "the redirect fails: a loop, a chain too long, or an empty or too long target",
        "redirect once, straight to the final URL",
        "redirect once, straight to the final URL",
    ),
    "Blocked by robots.txt": (
        "error",
        "info",
        "robots.txt forbids Google to crawl it",
        "remove the Disallow rule that matches it, or take it out of the sitemap",
        "nothing to do if it should stay out",
    ),
    "Excluded by 'noindex' tag": (
        "error",
        "info",
        "the page asks not to be indexed (meta robots or X-Robots-Tag noindex)",
        "remove noindex if it should be in Google, else take it out of the sitemap",
        "nothing to do if it should stay out",
    ),
    "Soft 404": (
        "error",
        "info",
        "the page answers 200 but looks like an error or empty page to Google",
        "give it real content, or answer 404 or 410",
        "give it real content, or answer 404 or 410",
    ),
    "Blocked due to unauthorized request (401)": (
        "error",
        "info",
        "Google gets 401: the page needs a login",
        "make it public, or take it out of the sitemap",
        "make it public, or take it out of the sitemap",
    ),
    "Not found (404)": (
        "error",
        "info",
        "the URL answers 404",
        "restore the page or redirect it to its new address, and take it out of the sitemap",
        "redirect it if other sites link to it",
    ),
    "Blocked due to access forbidden (403)": (
        "error",
        "info",
        "Google gets 403",
        "allow Googlebot (check firewall and CDN rules), or take it out of the sitemap",
        "allow Googlebot (check firewall and CDN rules), or take it out of the sitemap",
    ),
    "Blocked due to other 4xx issue": (
        "error",
        "info",
        "Google gets a 4xx answer other than 401, 403 and 404",
        "test the live URL in Search Console to see the code, then fix it",
        "test the live URL in Search Console to see the code, then fix it",
    ),
    "Blocked by page removal tool": (
        "warning",
        "warning",
        "a removal request in Search Console hides it",
        "cancel the request in Search Console > Removals if it should come back",
        "cancel the request in Search Console > Removals if it should come back",
    ),
    "Alternate page with proper canonical tag": (
        "warning",
        "info",
        "its canonical points to another URL, and Google follows it",
        "list the canonical URL in the sitemap instead of this one",
        "nothing to do if the canonical is the URL you want",
    ),
    "Duplicate without user-selected canonical": (
        "warning",
        "warning",
        "Google sees it as a duplicate and the page names no canonical",
        "add a canonical link to the URL you want indexed",
        "add a canonical link to the URL you want indexed",
    ),
    "Duplicate, Google chose different canonical than user": (
        "warning",
        "info",
        "your canonical names this URL, Google picked another",
        "make the canonical, the internal links and the sitemap name one URL",
        "make the canonical, the internal links and the sitemap name one URL",
    ),
    "Page with redirect": (
        "warning",
        "info",
        "the URL redirects",
        "list the final URL in the sitemap",
        "nothing to do if the redirect is intended",
    ),
    "Page removed because of legal complaint": (
        "error",
        "error",
        "Google removed it after a legal complaint",
        "see the notice in Search Console",
        "see the notice in Search Console",
    ),
    "Crawl anomaly": (
        "error",
        "info",
        "Google could not fetch it for an unnamed reason",
        "test the live URL in Search Console",
        "test the live URL in Search Console",
    ),
}
# a text Google gives that the table does not know
UNKNOWN_STATE = (
    "warning",
    "info",
    "Google gives this reason",
    "see the URL in Search Console",
    "see the URL in Search Console",
)
QUIET_STATE = (None, None, "", "", "")  # indexed, with a label the table does not know
INDEXED = tuple(list(GOOGLE_STATES)[:4])  # the labels of an indexed page
UNKNOWN, DISCOVERED, CRAWLED = (
    "URL is unknown to Google",
    "Discovered - currently not indexed",
    "Crawled - currently not indexed",
)
DUPLICATES = (
    "Duplicate without user-selected canonical",
    "Duplicate, Google chose different canonical than user",
)
TWIN_STATES = (
    UNKNOWN,
    DISCOVERED,
    CRAWLED,
    *DUPLICATES,
)  # where the same page in another language can be the reason
CONTENT_STATES = (*TWIN_STATES, "Soft 404")  # where too little text can be the reason

# how Search Console spells a state in its web pages and exports, as the key plain(text).lower() makes (and
# "alternative" made "alternate"), -> the label above. The label itself is a key too.
STATE_ALIASES = {
    **{label.lower(): label for label in GOOGLE_STATES},
    "indexed though blocked by robots.txt": "Indexed, though blocked by robots.txt",
    "url is not on google": "URL is unknown to Google",
    "submitted url has server error (5xx)": "Server error (5xx)",
    "url blocked by robots.txt": "Blocked by robots.txt",
    "submitted url blocked by robots.txt": "Blocked by robots.txt",
    "url marked 'noindex'": "Excluded by 'noindex' tag",
    "submitted url marked 'noindex'": "Excluded by 'noindex' tag",
    "submitted url seems to be a soft 404": "Soft 404",
    "submitted url returns unauthorized request (401)": "Blocked due to unauthorized request (401)",
    "submitted url not found (404)": "Not found (404)",
    "url blocked due to other 4xx issue": "Blocked due to other 4xx issue",
    "submitted url blocked due to other 4xx issue": "Blocked due to other 4xx issue",
    "duplicate, submitted url not selected as canonical": "Duplicate, Google chose different canonical than user",
    "submitted url has crawl issue": "Crawl anomaly",
}

# the states of an indexed page that are problems of their own: (answer key, finding code, the value that is fine,
# {value: (what Google found, fix)}, the finding text). The "*" value is any other that is not UNSPECIFIED.
FETCH_TEXT = {  # pageFetchState -> what Google did
    "SOFT_404": "judged it a soft 404",
    "BLOCKED_ROBOTS_TXT": "was blocked by robots.txt",
    "NOT_FOUND": "got 404",
    "ACCESS_DENIED": "got 401",
    "SERVER_ERROR": "got a server error (5xx)",
    "REDIRECT_ERROR": "hit a redirect error",
    "ACCESS_FORBIDDEN": "got 403",
    "BLOCKED_4XX": "got a 4xx answer",
    "INTERNAL_CRAWL_ERROR": "had an internal crawl error",
    "INVALID_URL": "could not read the URL",
    "*": "had a problem fetching it",
}
STATE_CHECKS = (
    (
        "pageFetchState",
        "google-fetch-failed",
        "SUCCESSFUL",
        {k: (v, "fix it before Google drops the page") for k, v in FETCH_TEXT.items()},
        "Google {text} on its last crawl ({date}) and keeps the page for now",
    ),
    (
        "robotsTxtState",
        "google-robots-blocked",
        "ALLOWED",
        {
            "DISALLOWED": (
                "robots.txt now blocks Google",
                "remove the Disallow rule that matches it",
            ),
            "*": (
                "robots.txt now blocks Google",
                "remove the Disallow rule that matches it",
            ),
        },
        "{text}",
    ),
    (
        "indexingState",
        "google-indexing-forbidden",
        "INDEXING_ALLOWED",
        {
            "BLOCKED_BY_META_TAG": (
                "meta robots noindex",
                "remove noindex if the page should stay in Google",
            ),
            "BLOCKED_BY_HTTP_HEADER": (
                "an X-Robots-Tag noindex header",
                "remove noindex if the page should stay in Google",
            ),
            "BLOCKED_BY_ROBOTS_TXT": (
                "robots.txt",
                "remove noindex if the page should stay in Google",
            ),
            "*": ("noindex", "remove noindex if the page should stay in Google"),
        },
        "the page says noindex ({text}); Google will drop it",
    ),
)
# the fetch states that the answer 200 of the page today can show to be over (not a soft 404, not robots.txt)
FETCH_CHANGED = tuple(
    k for k in FETCH_TEXT if k not in ("SOFT_404", "BLOCKED_ROBOTS_TXT", "*")
)
NOINDEX_STATES = ("BLOCKED_BY_META_TAG", "BLOCKED_BY_HTTP_HEADER")
LANGUAGE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")  # a path segment that names a language
RECRAWL = "request indexing in Search Console"
LINKS_FIX = (
    "link to it from other pages of the site, such as the home page and the navigation"
)
RICH_FIX = "fix this structured data, then test it with the Rich Results Test"
ONE_URL_FIX = "make the canonical, the links and the sitemap name one URL"


def state_label(text):
    """The label of a coverage state in ASCII, as the API spells it: Search Console's web pages and exports use
    curly quotes, en dashes and sometimes other words ("Alternative page"). A text the table does not know comes
    back as plain ASCII."""
    key = output.plain(text).lower().replace("alternative page", "alternate page")
    return STATE_ALIASES.get(key, output.plain(text))


def stored_answer(page):
    """An answer made from what a page row keeps (g_state, g_indexed, g_crawled, g_canonical, g_link), for a page
    checked before the history kept answers. None when the page was never inspected. The answer has no referring
    URLs and says so with None (Google's own answer has no key when it knows none): nothing in it shows that no
    page links to this one."""
    if not page.get("g_checked") or page.get("g_indexed") is None:
        return None
    return {
        "indexStatusResult": {
            "verdict": "PASS" if page["g_indexed"] else "NEUTRAL",
            "coverageState": page.get("g_state") or "",
            "referringUrls": None,
            **({"lastCrawlTime": page["g_crawled"]} if page.get("g_crawled") else {}),
            **(
                {"googleCanonical": page["g_canonical"]}
                if page.get("g_canonical")
                else {}
            ),
        },
        "inspectionResultLink": page.get("g_link"),
    }


def site_facts(host, pages, answers, listed, gsc, audit_codes):
    """What the evidence rules know about the site: its pages by path, the language folders it uses, the sitemap
    each page is listed in (listed: {url: sitemap}), what Search Console says about each sitemap it has
    (gsc: {sitemap: {downloaded, submitted}}), every sitemap named so far, and the audit codes of each page
    (audit_codes: {url: set of codes})."""
    by_path = {}
    for p in pages:
        by_path.setdefault(urllib.parse.urlsplit(p["url"]).path, p)
    langs = sorted(
        {
            segs[1]
            for path in by_path
            if len(segs := path.split("/")) > 2 and LANGUAGE.match(segs[1])
        }
    )
    named = {
        s
        for a in answers.values()
        for s in a.get("indexStatusResult", {}).get("sitemap", [])
    }
    return {
        "host": host,
        "pages_by_path": by_path,
        "languages": langs,
        "listed": listed,
        "gsc": gsc,
        "sitemaps": sorted({*listed.values(), *gsc, *named}),
        "audit_codes": audit_codes,
    }


# ---- the evidence rules: (url, idx, page, site) -> (sentence, topic, fix) or None. idx is the indexStatusResult, page the
# stored page row (None for a URL outside the sitemaps: only R10, R11 and R15 say anything then), site what
# site_facts made. Of the fixes of one topic only the first is used.
def state_of(idx):
    return state_label(idx.get("coverageState"))


def crawled(idx):
    """The day Google last crawled the URL, or ""."""
    return (idx.get("lastCrawlTime") or "")[:10]


def changed(page):
    """The day of the page's last change in the sitemap, or None."""
    return web.lastmod_date(page.get("lastmod") or "") if page else None


def rule_fixed_since_crawl(url, idx, page, site):
    """R1: Google could not fetch the page, or saw noindex, and the page answers 200 without noindex now."""
    if not page or page.get("status") != 200 or not crawled(idx):
        return None
    fetch, day = idx.get("pageFetchState"), crawled(idx)
    if fetch in FETCH_CHANGED:
        text = f"Google {FETCH_TEXT[fetch]} on {day}; the page answers 200 now"
    elif idx.get("indexingState") in NOINDEX_STATES and not {
        "noindex-meta",
        "noindex-header",
    } & set(site["audit_codes"].get(url, ())):
        text = f"Google saw noindex on {day}; the page has none now"
    else:
        return None
    return text, "recrawl", f"{RECRAWL}, or Validate fix in the Page indexing report"


def rule_unsubmitted_sitemap(url, idx, page, site):
    """R2: the page is listed in a sitemap that Search Console does not have."""
    sm = site["listed"].get(url)
    if page and sm and sm not in site["gsc"] and state_of(idx) in (UNKNOWN, DISCOVERED):
        return (
            f"listed in {urltools.bare(sm)}, which is not in Search Console",
            "sitemap",
            "submit the sitemap: indexwatch submit --apply",
        )
    return None


def rule_sitemap_read(url, idx, page, site):
    """R3: Google does not know the page, and the sitemap that lists it was read on some day."""
    sm = site["listed"].get(url)
    if not page or not sm or sm not in site["gsc"] or state_of(idx) != UNKNOWN:
        return None
    read, last = (site["gsc"][sm].get("downloaded") or "")[:10], changed(page)
    where = urltools.bare(sm)
    if not read:
        return (
            f"listed in {where}, which Google has not read yet",
            "recrawl",
            f"{RECRAWL}, and link to it from a page Google has indexed",
        )
    if last and read < str(last):
        return (
            f"listed in {where}, which Google last read on {read}, before the page changed on {last}",
            "recrawl",
            f"resubmit the sitemap (indexwatch submit --apply --force), then {RECRAWL}",
        )
    return (
        f"listed in {where}, which Google read on {read}"
        + (f"; last changed {last}" if last else ""),
        "recrawl",
        f"{RECRAWL}, and link to it from a page Google has indexed",
    )


def rule_crawled_before_change(url, idx, page, site):
    """R4: Google crawled the page before its last change."""
    last = changed(page)
    if last and crawled(idx) and crawled(idx) < str(last):
        return (
            f"crawled {crawled(idx)}, before your last change on {last}",
            "recrawl",
            f"{RECRAWL} so Google reads the current version",
        )
    return None


def rule_never_crawled(url, idx, page, site):
    """R5: Google knows the URL and never crawled it."""
    if page and state_of(idx) == DISCOVERED and not crawled(idx):
        return "Google has not crawled it yet", None, None
    return None


def twin_of(url, page, site):
    """The indexed page that is the same page in another language: (its path, its row) or None."""
    segs = urllib.parse.urlsplit(url).path.split("/")
    own = segs[1] if len(segs) > 2 and LANGUAGE.match(segs[1]) else None
    paths = [] if own is None else ["/".join(segs[:1] + segs[2:])]
    paths += [f"/{lang}{'/'.join(segs)}" for lang in site["languages"] if lang != own]
    for path in paths:
        twin = site["pages_by_path"].get(path)
        if twin and twin["g_indexed"] == 1:
            return path, twin
    return None


def hreflang_of(page):
    """The stored hreflang of a page row as {lang, links, sitemap?}, or None when the page was not audited. links
    are the pairs in the page head and the Link header, sitemap those its <url> in a sitemap declares."""
    return json.loads(page["hreflang"]) if page.get("hreflang") else None


def declared_to(h, url):
    """How the stored hreflang `h` of a page declares the page at `url`: "page" (its head or Link header),
    "sitemap", or None. The page head wins when both do."""
    for where, links in (("page", h["links"]), ("sitemap", h.get("sitemap", []))):
        if any(urltools.same_page(u, url) for _, u in links):
            return where
    return None


def rule_twin_no_hreflang(url, idx, page, site):
    """R6: the same page in another language is indexed; are the two linked with hreflang? Google reads the pair
    from the page head, the Link header or the sitemap alike, so each counts."""
    if not page or state_of(idx) not in TWIN_STATES:
        return None
    found = twin_of(url, page, site)
    if found is None:
        return None
    path, twin = found
    mine, theirs = hreflang_of(page), hreflang_of(twin)
    lang = ((theirs or {}).get("lang") or "").upper() or "other"
    head = f"the {lang} version {path} is indexed"
    if mine is None or theirs is None:
        return head, None, None
    ab, ba = declared_to(mine, twin["url"]), declared_to(theirs, url)
    if ab and ba:
        how = (
            "the hreflang links are in place"
            if ab == ba == "page"
            else "the pair is declared in the sitemap"
        )
        return f"{head}; {how}", None, None
    how = (
        "and there is no hreflang link between the two"
        if not (ab or ba)
        else "and the hreflang link goes only one way"
    )
    return (
        f"{head}, {how}",
        "links",
        'declare the pair in the page head (<link rel="alternate" hreflang>) or in the sitemap '
        "(<xhtml:link>), in both versions",
    )


def rule_shell(url, idx, page, site):
    """R7: almost no text before JavaScript runs."""
    if page and page.get("status") == 200 and state_of(idx) in CONTENT_STATES:
        w = page.get("words")
        if w is not None and w < config.CFG["min_words"]:
            return (
                f"only {w} words of text before JavaScript runs",
                "content",
                "prerender the text of this route so Google does not have to run JavaScript",
            )
    return None


def rule_thin(url, idx, page, site):
    """R8: a page with little text."""
    if page and page.get("status") == 200 and state_of(idx) in CONTENT_STATES:
        w = page.get("words")
        if w is not None and config.CFG["min_words"] <= w < THIN_WORDS:
            return f"{w} words of text", "content", "add text that is not on other pages"
    return None


def rule_canonical_js_only(url, idx, page, site):
    """R9: Google has a canonical that the server HTML does not name."""
    uc = idx.get("userCanonical")
    if (
        uc
        and page
        and page.get("a_checked")
        and page.get("status") == 200
        and not page.get("canonical")
    ):
        return (
            f"your canonical {urltools.bare(uc)} is set only by JavaScript; the server HTML has none",
            "canonical-html",
            "put the canonical link in the server HTML",
        )
    return None


def query_only(gc, base):
    """The two URLs have the scheme, host and path in common, and not the query."""
    a, b = urllib.parse.urlsplit(gc), urllib.parse.urlsplit(base)
    return (a.scheme.lower(), a.netloc.lower(), urltools.norm(a.path)) == (
        b.scheme.lower(),
        b.netloc.lower(),
        urltools.norm(b.path),
    ) and a.query != b.query


def path_query(url):
    x = urllib.parse.urlsplit(url)
    return x.path + (f"?{x.query}" if x.query else "")


def rule_canonical_query_only(url, idx, page, site):
    """R10 (also another URL): Google chose a URL that differs from the canonical only by its query."""
    gc, base = idx.get("googleCanonical"), idx.get("userCanonical") or url
    if not gc or not query_only(gc, base):
        return None
    names = [n for n in urltools.query_names(gc) if n not in urltools.query_names(base)]
    fix = (
        f"drop {' and '.join(f'?{n}=' for n in names)} from your internal links: Google keeps the URL your links use"
        if names
        else ONE_URL_FIX
    )
    return (
        f"Google chose {path_query(gc)} over your canonical {path_query(base)}",
        "canonical",
        fix,
    )


def rule_canonical_elsewhere(url, idx, page, site):
    """R11 (also another URL): Google indexes another URL than this one."""
    gc = idx.get("googleCanonical")
    if (
        gc
        and state_of(idx) != "Page with redirect"  # R15 says where it goes
        and not urltools.same_page(gc, url)
        and not query_only(gc, idx.get("userCanonical") or url)
    ):
        return f"Google indexes {urltools.bare(gc)} instead", "canonical", ONE_URL_FIX
    return None


def is_sitemap(ref, idx, site):
    return (
        ref in site["sitemaps"]
        or ref in idx.get("sitemap", [])
        or ref.lower().endswith((".xml", ".xml.gz"))
    )


def rule_only_sitemap_links(url, idx, page, site):
    """R12: the only thing that links to the page is a sitemap."""
    refs = idx.get("referringUrls") or []
    if page and refs and all(is_sitemap(r, idx, site) for r in refs):
        return "only the sitemap links here", "links", LINKS_FIX
    return None


def rule_one_referrer(url, idx, page, site):
    """R13: one page links to it."""
    refs = idx.get("referringUrls") or []
    if page and len(refs) == 1 and not is_sitemap(refs[0], idx, site):
        same = urllib.parse.urlsplit(refs[0]).netloc == urllib.parse.urlsplit(url).netloc
        return (
            f"only {path_query(refs[0]) if same else urltools.bare(refs[0])} links here, as far as Google knows",
            "links",
            LINKS_FIX,
        )
    return None


def rule_no_referrers(url, idx, page, site):
    """R14: Google names nothing that links to the page."""
    if (
        page
        and state_of(idx) in (DISCOVERED, CRAWLED)
        and idx.get("referringUrls", []) == []  # None is "not known", see stored_answer
        and not idx.get("sitemap")
    ):
        return "Google names no page or sitemap that links here", "links", LINKS_FIX
    return None


def rule_redirect_target(url, idx, page, site):
    """R15 (also another URL): where the redirect goes."""
    if state_of(idx) == "Page with redirect" and idx.get("googleCanonical"):
        return f"redirects to {urltools.bare(idx['googleCanonical'])}", None, None
    return None


RULES = (
    rule_fixed_since_crawl,
    rule_unsubmitted_sitemap,
    rule_sitemap_read,
    rule_crawled_before_change,
    rule_never_crawled,
    rule_twin_no_hreflang,
    rule_shell,
    rule_thin,
    rule_canonical_js_only,
    rule_canonical_query_only,
    rule_canonical_elsewhere,
    rule_only_sitemap_links,
    rule_one_referrer,
    rule_no_referrers,
    rule_redirect_target,
)


def evidence(url, idx, page, site):
    """[(rule, (sentence, topic, fix))] of the rules that say something about this URL."""
    found = []
    for rule in RULES:
        if got := rule(url, idx, page, site):
            found.append((rule, got))
    return found


def explain(results, cause, fix):
    """(detail, action) from what the rules said: the sentences joined, and the first fix of each topic. When no
    rule has a sentence the detail is `cause`, when none has a fix the action is `fix`. An action holds nothing
    that belongs to one URL, so that findings with the same action can be grouped."""
    fixes = {}
    for _, (_, topic, how) in results:
        if how:
            fixes.setdefault(topic, how)
    return "; ".join(s for _, (s, _, _) in results) or cause, "; ".join(
        fixes.values()
    ) or fix


def url_findings(url, answer, page, site):
    """The Google findings of one page of the sitemap, from the answer Google gave for it (the inspection
    result: indexStatusResult, richResultsResult, inspectionResultLink), the page row and site_facts():
    - the coverage state, as google-not-indexed or google-indexed-problem, with the evidence in detail;
    - an indexed page that Google could not fetch, or that robots.txt or noindex now blocks;
    - an indexed page whose canonical Google did not take (google-canonical-differs);
    - rich results problems."""
    idx, link = answer.get("indexStatusResult") or {}, answer.get("inspectionResultLink")
    where, state = urltools.bare(url), state_of(idx)
    indexed = idx.get("verdict") == "PASS" or state in INDEXED
    sev, _, cause, fix, _ = GOOGLE_STATES.get(state) or (
        QUIET_STATE if indexed else UNKNOWN_STATE
    )
    results = evidence(url, idx, page, site)
    fixed = dict(results).get(
        rule_fixed_since_crawl
    )  # Google's trouble is over, as far as the page shows
    f = []
    if sev:
        detail, action = explain(results, cause, fix)
        for code, wanted in (
            ("google-not-indexed", False),
            ("google-indexed-problem", True),
        ):
            if indexed == wanted:
                f.append(
                    output.fnd(
                        code,
                        "warning" if fixed and sev == "error" else sev,
                        "Google",
                        where,
                        state or "not indexed",
                        action,
                        detail=detail,
                        link=link,
                    )
                )
    for key, code, ok, values, template in STATE_CHECKS:
        value = idx.get(key)
        if not indexed or not value or value == ok or "UNSPECIFIED" in value:
            continue
        text, how = values.get(value) or values["*"]
        over = fixed if value in FETCH_CHANGED or value in NOINDEX_STATES else None
        f.append(
            output.fnd(
                code,
                "warning" if over else "error",
                "Google",
                where,
                template.format(text=text, date=crawled(idx) or "date unknown"),
                over[2] if over else how,
                **({"detail": over[0]} if over else {}),
                link=link,
            )
        )
    gc, uc = idx.get("googleCanonical"), idx.get("userCanonical")
    if indexed and gc and uc and not urltools.same_page(gc, uc):
        canon = [
            x
            for x in results
            if x[0]
            in (
                rule_canonical_js_only,
                rule_canonical_query_only,
                rule_canonical_elsewhere,
            )
        ]
        detail, action = explain(
            canon,
            f"Google indexes {urltools.bare(gc)}, not your canonical {urltools.bare(uc)}",
            "make the pages differ or point the canonical at the preferred URL",
        )
        f.append(
            output.fnd(
                "google-canonical-differs",
                "warning",
                "Google",
                where,
                f"Google chose another canonical: {urltools.bare(gc)}",
                action,
                detail=detail,
                link=link,
            )
        )
    return f + rich_findings(where, answer, link)


def rich_findings(w, answer, link):
    """One google-rich-results finding for each (type, message) among the issues of the answer's rich results:
    an error when Google says ERROR, else a warning, with `{n} items` as the detail when several items have it.
    A FAIL or PARTIAL verdict with no issue listed is one finding that says so."""
    rich, found = answer.get("richResultsResult") or {}, {}
    for kind in rich.get("detectedItems") or []:
        for item in kind.get("items") or []:
            for key in dict.fromkeys(
                (
                    kind.get("richResultType") or "rich result",
                    output.plain(i.get("issueMessage")),
                    i.get("severity") == "ERROR",
                )
                for i in item.get("issues") or []
            ):
                found.setdefault(key[:2], []).append(key[2])
    if not found and rich.get("verdict") not in (
        None,
        "",
        "PASS",
        "VERDICT_UNSPECIFIED",
    ):
        return [
            output.fnd(
                "google-rich-results",
                "warning",
                "Google",
                w,
                f"rich results {output.plain(rich['verdict'])}",
                RICH_FIX,
                link=link,
            )
        ]
    return [
        output.fnd(
            "google-rich-results",
            "error" if any(errors) else "warning",
            "Google",
            w,
            f"{kind}: {message}",
            RICH_FIX,
            **({"detail": f"{len(errors)} items"} if len(errors) > 1 else {}),
            link=link,
        )
        for (kind, message), errors in found.items()
    ]


def google_url_findings(pages, answers, site):
    """The Google findings of the pages of a site: url_findings() for each page that has an answer in `answers`
    ({url: answer}), or else one made from what its row keeps (stored_answer). A page never inspected has none."""
    f = []
    for p in pages:
        if answer := answers.get(p["url"]) or stored_answer(p):
            f += url_findings(p["url"], answer, p, site)
    return f


def known_url_findings(host, known, kanswers, site):
    """The findings for the URLs Google knows outside the sitemaps (known: their known_url rows, kanswers:
    {url: answer}): one finding for each state, URL pattern and action, with `count`, three `examples` and
    the number of URLs as the detail. Only the rules that make sense for a URL that is no page of the site speak
    (R10, R11, R15); an indexed URL without a problem has none."""
    patterns = urltools.url_patterns([k["url"] for k in known])
    groups = {}
    for k in known:
        if not (answer := kanswers.get(k["url"])):
            continue
        idx = answer.get("indexStatusResult") or {}
        state = state_of(idx)
        indexed = idx.get("verdict") == "PASS" or state in INDEXED
        _, sev, cause, _, fix = GOOGLE_STATES.get(state) or (
            QUIET_STATE if indexed else UNKNOWN_STATE
        )
        if sev is None:
            continue
        detail, action = explain(evidence(k["url"], idx, None, site), cause, fix)
        example = {
            "where": urltools.bare(k["url"]),
            "detail": detail,
            "link": answer.get("inspectionResultLink"),
        }
        groups.setdefault(
            (state or "not indexed", indexed, sev, patterns[k["url"]], action), []
        ).append((-(k.get("impressions") or 0), k["url"], example))
    f = []
    for (state, indexed, sev, pattern, action), rows in groups.items():
        for code, wanted in (
            ("google-urls-not-indexed", False),
            ("google-indexed-problem", True),
        ):
            if indexed == wanted:
                f.append(
                    output.fnd(
                        code,
                        sev,
                        "Google",
                        f"{host}{pattern}",
                        state,
                        action,
                        detail=f"{len(rows)} URL{'s' if len(rows) != 1 else ''} Google knows outside the sitemap",
                        count=len(rows),
                        examples=[x[2] for x in sorted(rows, key=lambda x: x[:2])[:3]],
                    )
                )
    return f


def sitemap_unsubmitted(listed, gsc, findings):
    """One root finding for each sitemap the site lists that Search Console does not have, when Google does not
    know some of its pages (a google-not-indexed finding in the state "URL is unknown to Google" or "Discovered -
    currently not indexed"). listed: {page url: the sitemap that lists it}, gsc: {sitemap: ...} of the sitemaps
    Search Console has, findings: the findings made for the pages. Its members are those findings' places."""
    places = {}
    for url, sitemap in listed.items():
        places.setdefault(sitemap, []).append(urltools.bare(url))
    f = []
    for sitemap, mine in places.items():
        members = [
            x["where"]
            for x in findings
            if x["code"] == "google-not-indexed"
            and x["where"] in mine
            and x["finding"] in (UNKNOWN, DISCOVERED)
        ]
        if sitemap not in gsc and members:
            f.append(
                output.fnd(
                    "google-sitemap-unsubmitted",
                    "error",
                    "Google",
                    urltools.bare(sitemap),
                    f"sitemap is not in Search Console; Google does not know {len(members)} of its {len(mine)} pages",
                    "indexwatch submit --apply",
                    members=members,
                )
            )
    return f


def query_values(urls, name):
    """The values the URLs give the query parameter `name`, each once, numbers in order."""
    return sorted(
        {
            v
            for u in urls
            for k, v in urllib.parse.parse_qsl(
                urllib.parse.urlsplit(u).query, keep_blank_values=True
            )
            if k == name
        },
        key=lambda v: (not v.isdigit(), int(v) if v.isdigit() else 0, v),
    )


def query_duplicates(host, pages, answers, known, kanswers, findings):
    """One root finding for each query parameter that gives the same page many URLs. A URL carries the parameter
    when Google knows it so (a known URL, or the canonical Google chose for a page, which differs from the page's
    own only by that parameter), or when every page that links to a page of the site carries it. It is a root
    cause from QUERY_MIN such URLs on, when one of them has a version without the parameter among the pages and
    the known URLs, or when a canonical drops the parameter. pages: the page rows, answers: {url: answer} for them,
    known and kanswers: the same for the URLs outside the sitemaps, findings: the findings made so far. The members
    are the places of the pages with such a canonical or links, and of the groups of known URLs with the parameter."""
    carriers, members = {}, {}
    bases = {urltools.norm(p["url"]) for p in pages} | {
        urltools.norm(k["url"]) for k in known
    }

    def carry(url, name, answer=None):
        carried = carriers.setdefault(name, {})
        if carried.get(url) is None:
            carried[url] = answer

    for k in known:
        for name in urltools.query_names(k["url"]):
            carry(k["url"], name, kanswers.get(k["url"]))
    for p in pages:
        idx = (answers.get(p["url"]) or {}).get("indexStatusResult") or {}
        gc, own = idx.get("googleCanonical"), idx.get("userCanonical") or p["url"]
        if gc and query_only(gc, own):
            for name in set(urltools.query_names(gc)) - set(urltools.query_names(own)):
                carry(gc, name, answers[p["url"]])
                members.setdefault(name, set()).add(urltools.bare(p["url"]))
        refs = idx.get("referringUrls") or []
        shared = [set(urltools.query_names(r)) for r in refs]
        for name in set.intersection(*shared) if shared else ():
            for r in refs:
                carry(r, name)
            members.setdefault(name, set()).add(urltools.bare(p["url"]))
    f = []
    for name, carried in sorted(carriers.items()):
        answered = [
            (a.get("indexStatusResult") or {}).get("userCanonical")
            for a in carried.values()
            if a
        ]
        drops = [uc for uc in answered if uc and name not in urltools.query_names(uc)]
        if len(carried) < QUERY_MIN or not (
            drops
            or any(
                urltools.norm(urltools.without_query(u, {name})) in bases
                for u in carried
            )
        ):
            continue
        groups = {
            x["where"]
            for x in findings
            if x["code"] == "google-urls-not-indexed"
            and name in urltools.query_names(f"//{x['where']}")
        }
        values = query_values(carried, name)
        f.append(
            output.fnd(
                "google-query-duplicates",
                "warning",
                "Google",
                f"{host}: ?{name}=",
                f"{len(carried)} URLs Google knows carry ?{name}= ({', '.join(values[:5])}{', ...' if len(values) > 5 else ''})"
                + (
                    f"; for {len(drops)} of {len(answered)} inspected, your canonical drops ?{name}= and Google keeps it anyway"
                    if drops
                    else ""
                ),
                f"remove ?{name}= from your internal links (or make it a fragment): Google keeps the URL your links use, "
                "and a canonical tag alone does not change that",
                members=sorted(members.get(name, ())) + sorted(groups),
            )
        )
    return f


def untracked_findings(untracked):
    """One finding for each host that has Google impressions and is not tracked, stored under the host "" (no
    site): untracked = [{host, property, urls}]. `property` and `count` (the URLs) are kept with it."""
    return [
        output.fnd(
            "google-host-untracked",
            "warning",
            "Google",
            u["host"],
            f"{u['urls']} URL{'s' if u['urls'] != 1 else ''} of {u['host']} "
            f"{'have' if u['urls'] != 1 else 'has'} Google impressions in the last 28 days, but the host is not tracked",
            f'track it: add [sites."{u["host"]}"] to the config',
            property=u["property"],
            count=u["urls"],
        )
        for u in untracked
    ]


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
