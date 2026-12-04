"""The Bing Webmaster API: requests, date formats, row checks, and shaping its answers."""

import datetime
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from indexwatch import __version__, config, output, urltools, web

BING = "https://ssl.bing.com/webmaster/api.svc/json/"


NEVER = "0001-01-01"  # Bing's DiscoveryDate for URLs it does not know


def day(s):
    ms = int(re.search(r"\((-?\d+)", s).group(1))
    try:
        return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).date()
    except (OverflowError, OSError) as e:  # a value too large for a timestamp
        raise ValueError(f"date out of range: {s}") from e


def bing_date(d):
    """A Bing date as text; None for Bing's "never" date."""
    return None if str(d) == NEVER else str(d)


def bing_when(s):
    """The date of a Bing date value; None when Bing says never (or sends null)."""
    when = None if s is None else day(s)
    return None if str(when) == NEVER else when


def bing_days_ago(s):
    """Days since a Bing date value; None when Bing never did it."""
    when = bing_when(s)
    return None if when is None else (config.TODAY - when).days


def bing(method, body=None, tries=4, base=2.0, key=None, **params):
    """GET a Get* method, or POST JSON `body` to a Submit* method. Returns (status, data); status 0 = network failure.
    key is a key to try (connect bing); without it the stored key is used."""
    if key:
        output.KEY = key

    url = f"{BING}{method}?{urllib.parse.urlencode({'apikey': key or config.bing_key(), **params})}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": f"indexwatch/{__version__}"}
    if data:
        headers["Content-Type"] = "application/json; charset=utf-8"

    def once():
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, data=data, headers=headers),
                timeout=config.CFG["timeout"],
            ) as r:
                return r.status, json.loads(r.read().decode() or "{}").get("d")
        except urllib.error.HTTPError as e:
            e.body = e.read().decode("utf-8", "replace")
            raise

    try:
        return web.retry(once, tries=tries, base=base)
    except urllib.error.HTTPError as e:
        # A throttled URL lookup is no failure: the lookups stop and a later run checks the rest (LookupStop).
        if web.transient(e) and not (method == "GetUrlInfo" and throttled(e.body)):
            output.FAILS.append(
                f"Bing {method}: "
                + ("throttled" if throttled(e.body) else f"HTTP {e.code}")
            )
        return e.code, output.redact(e.body)[:200]
    except Exception as e:  # URLError, timeout, bad JSON
        if web.transient(e):
            output.FAILS.append(f"Bing {method}: {output.msg(e)}")
        return 0, output.msg(e)


CRAWL_FIELDS = (
    "CrawlErrors",
    "Code4xx",
    "Code5xx",
    "BlockedByRobotsTxt",
    "ConnectionTimeout",
    "DnsFailures",
    "ContainsMalware",
)


def check_numbers(r, keys):
    """Raise unless row r has a Bing date in "Date" and a whole number under each of keys."""
    day(r["Date"])
    if not all(isinstance(r[k], int) for k in keys):
        raise TypeError("not a number")


def check_feed_row(r):
    bing_when(r["LastCrawled"])
    if not (isinstance(r["Url"], str) and isinstance(r["Status"], str)):
        raise TypeError("not a sitemap row")


ROW_CHECKS = {
    "GetCrawlStats": lambda r: check_numbers(r, CRAWL_FIELDS),
    "GetRankAndTrafficStats": lambda r: check_numbers(r, ("Impressions", "Clicks")),
    "GetFeeds": check_feed_row,
}


def keep_valid_rows(method, rows):
    """The rows of a Get* answer that have the fields indexwatch reads; the others are dropped and noted in FAILS."""
    check = ROW_CHECKS.get(method)
    if check is None:
        return rows

    good = []
    for r in rows:
        try:
            check(r)
            good.append(r)
        except (KeyError, TypeError, AttributeError, ValueError):
            pass

    if len(good) < len(rows):
        output.FAILS.append(
            f"Bing {method}: {len(rows) - len(good)} unexpected rows skipped"
        )

    return good


def record_failure(method, st, d):
    """Note in FAILS that a call failed or answered anything unexpected, unless bing() already recorded the method."""
    if any(x.startswith(f"Bing {method}:") for x in output.FAILS):
        return  # bing() already recorded the transient ones
    output.FAILS.append(
        f"Bing {method}: "
        + (f"HTTP {st} {output.redact(d)[:80]}" if st != 200 else "unexpected answer")
    )


def bing_ok(method, **params):
    """(rows, ok): the list a Get* call returns; ([], False) when it failed or answered anything else, also an empty
    body or null (the failure is recorded in FAILS). Every method read through here answers with a list; the calls
    that answer with an object (GetUrlInfo, GetUrlSubmissionQuota) or null (the Submit* calls) do not use it."""
    st, d = bing(method, **params)
    if st == 200 and isinstance(d, list):
        return keep_valid_rows(method, d), True
    record_failure(method, st, d)
    return [], False


def bing_rows(method, **params):
    """The list a Get* call returns; [] when it failed or answered something else (recorded in FAILS)."""
    return bing_ok(method, **params)[0]


def bing_quota(site):
    """GetUrlSubmissionQuota as a dict, or None when the call failed (recorded in FAILS)."""
    st, d = bing("GetUrlSubmissionQuota", siteUrl=site)
    if st == 200 and isinstance(d, dict) and "DailyQuota" in d and "MonthlyQuota" in d:
        return d
    record_failure("GetUrlSubmissionQuota", st, d)
    return None


def bing_sites():
    st, d = bing("GetUserSites")
    if st != 200 or not isinstance(d, list):
        output.die(f"GetUserSites failed: {st} {d}", 3)
    return split_sites(d)[0]


def split_sites(rows):
    """(verified, unverified) site URLs of a GetUserSites answer."""
    ok = [r["Url"] for r in rows if r.get("IsVerified") is not False]
    return ok, [r["Url"] for r in rows if r.get("IsVerified") is False]


def bing_state(key=None):
    """(state, rows): "ok" with the site rows, "rejected" with the HTTP status, "network" with the status."""
    st, d = bing("GetUserSites", tries=2, base=1.0, key=key)
    if st == 200 and isinstance(d, list):
        return "ok", d
    if st == 0:
        # bing() records the transient failures with this same text, and equal entries are shown once.
        output.FAILS.append(f"Bing GetUserSites: {d}")
        return "network", st
    if st == 429 or st >= 500:
        return "network", st

    return "rejected", st


def bing_site_of(url, sites):
    return next((s for s in sites if urltools.same_site(s, url)), None)


def sites_of_pages(sites, pages):
    """(the Bing site of the host of `pages` on their scheme, the one of that host on the other scheme); None for
    one that is not listed. `pages` is the root they are served from (urltools.page_base): a Bing site
    http://host/ does not cover https:// pages."""
    want = urllib.parse.urlsplit(pages)
    found, other = None, None
    for s in sites:
        site = urllib.parse.urlsplit(s)
        if site.netloc.lower() == want.netloc.lower():
            if site.scheme == want.scheme:
                found = found or s
            else:
                other = other or s

    return found, other


def url_info(site, url):
    """GetUrlInfo with the backoff Bing's throttling needs (about 3 s between calls)."""
    res = bing("GetUrlInfo", tries=5, base=4.0, siteUrl=site, url=url)
    time.sleep(3)
    return res


def window(rows, key, days):
    return sum(
        r.get(key, 0) for r in rows if 0 <= (config.TODAY - day(r["Date"])).days < days
    )


def throttled(body):
    """True when body is Bing's throttle answer, e.g. {"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}. Either the code or the word is enough."""
    return bool(re.search(r"\"ErrorCode\"\s*:\s*4\b|Throttle", str(body)))


def skip_reason(code, body):
    return (
        "network error"
        if code == 0
        else "throttled"
        if throttled(body)
        else f"HTTP {code}"
    )


LOOKUP_FAILURES = 5


class LookupStop:
    """The one stop rule of the Bing URL lookups of a run (`bing submit --urls`, `sync`, `bing status --urls`).
    A throttle answer stops them at once, any other failure after LOOKUP_FAILURES in a row. `why` is the reason
    of the stop, None while they go on; the URLs left count as not checked."""

    def __init__(self):
        self.streak, self.why = 0, None

    def record(self, why):
        """Count one lookup: `why` is why it failed (see skip_reason), None when Bing answered."""
        self.streak = self.streak + 1 if why else 0
        if why == "throttled" or self.streak >= LOOKUP_FAILURES:
            self.why = why


def stop_note(why):
    """The sentence that says why the lookups stopped, for the `why` of a LookupStop."""
    return (
        "Bing throttled the lookups"
        if why == "throttled"
        else f"the lookups failed ({why})"
    )


def bing_lookup_values(code, d):
    """({page columns}, None) from a GetUrlInfo answer, or (None, why there is none)."""
    if code != 200:
        return None, skip_reason(code, d)

    try:
        seen, crawled = day(d["DiscoveryDate"]), day(d["LastCrawledDate"])
    except (
        TypeError,
        KeyError,
        AttributeError,
        ValueError,
    ):  # day() raises ValueError for a huge value
        return None, "unexpected answer"

    known = bing_date(seen) is not None
    return {
        "b_known": int(known),
        "b_seen": bing_date(seen),
        "b_crawled": bing_date(crawled) if known else None,
        "b_checked": str(config.TODAY),
    }, None


def bing_numbers(site, d, traffic_through):
    """The site numbers sync keeps of one Bing site: newest crawl stats row, sitemaps, how far each series runs."""
    c = (d.get("stats") or [None])[-1]
    return {
        "known": True,
        "site": site,
        "crawl": c
        and {
            "date": str(day(c["Date"])),
            "in_index": c.get("InIndex"),
            "crawled": c.get("CrawledPages"),
            "http_4xx": c.get("Code4xx"),
            "http_5xx": c.get("Code5xx"),
        },
        "sitemaps": [
            {
                "url": f["Url"],
                "status": f["Status"],
                "urls": f.get("UrlCount"),
                "last_crawled": str(w) if (w := bing_when(f["LastCrawled"])) else None,
            }
            for f in d.get("feeds", [])
            if urltools.same_site(site, f["Url"])
        ],
        "through": {
            "crawl_stats": str(day(c["Date"])) if c else None,
            "traffic": traffic_through,
        },
        "failed_reports": d.get("failed", []),
    }


def bing_page_traffic(days, sites=None, info=None):
    """{page: [clicks, impressions]} over the last `days`, from every site.
    A parent site rolls up its subdomains, so rows are deduplicated by page and day, keeping the larger impressions.
    info, when given, gets "through" (the newest date in the series) and "failed" (a site's call failed)."""
    seen = {}
    for site in bing_sites() if sites is None else sites:
        rows, ok = bing_ok("GetPageStats", siteUrl=site)
        if not ok and info is not None:
            info["failed"] = True

        for r in rows:
            k = (urltools.norm(r["Query"]), r["Date"])
            if k not in seen or r["Impressions"] > seen[k]["Impressions"]:
                seen[k] = r

    if info is not None:
        info["through"] = max((day(r["Date"]) for r in seen.values()), default=None)

    res = {}
    for (page, _), r in seen.items():
        if (config.TODAY - day(r["Date"])).days < days:
            t = res.setdefault(page, [0, 0])
            t[0] += r["Clicks"]
            t[1] += r["Impressions"]

    return res
