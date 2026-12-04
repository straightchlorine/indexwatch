"""The phases of a sync that read the sites and the engines into the snapshot being taken."""

import argparse
import datetime
import sqlite3
import time
from dataclasses import dataclass, field

from indexwatch import (
    audit,
    bing_api,
    config,
    diagnosis,
    engines,
    google_api,
    output,
    store,
    urltools,
    web,
)

TRAFFIC_DAYS = 28  # the traffic window sync reads, in days
BATCH = 25  # rows written between two commits in sync


def failed_urls_before(conn, host, snap):
    """The URLs whose Google inspection failed in the latest earlier sync of the host."""
    before = store.site_snapshot(conn, host, snap)
    data = (store.get_site(conn, before, host) if before else None) or {}
    return set((data.get("google") or {}).get("failed_urls", ()))


def stale(checked, fresh):
    """A checked value must be fetched again: --fresh, never checked, or checked max_age_days ago or more."""
    return bool(
        fresh
        or not checked
        or (config.TODAY - datetime.date.fromisoformat(checked)).days
        >= config.CFG["max_age_days"]
    )


@dataclass
class SiteRead:
    """What the sitemaps and the page audit found for one host."""

    base: str
    urls: list
    missing: bool  # no sitemap was found
    page_findings: dict  # url -> findings of the pages that were fetched
    bad: list  # the urls that could not be fetched
    extras: dict  # what the pages leave for the per-host rules (audit.new_extras)
    listed: dict = field(default_factory=dict)  # url -> the first sitemap that lists it
    alternates: dict = field(
        default_factory=dict
    )  # url -> [(language code, URL)] its <url> declares


@dataclass
class Run:
    """What the phases of one sync share."""

    a: argparse.Namespace
    conn: sqlite3.Connection
    snap: int
    resumed: bool
    found: dict  # host -> the site the engines and the config name
    tracked: list
    read_hosts: list  # the tracked hosts this run reads
    data: dict = field(default_factory=dict)  # host -> site data
    reads: dict = field(default_factory=dict)  # host -> SiteRead, for the hosts read
    failed_sitemaps: list = field(default_factory=list)

    def base(self, host):
        return self.found[host]["base"] if host in self.found else f"https://{host}/"


@dataclass
class Bing:
    """What Bing told this run."""

    on: bool
    sites: list  # the verified Bing sites
    site_of: dict  # host -> the Bing site of its pages
    other_scheme: dict  # host -> its Bing site under the other scheme
    data: dict  # Bing site -> the numbers of its reports
    findings: list
    traffic: dict  # how far the traffic reads, and whether they failed
    now: dict = field(default_factory=dict)  # host -> the URL lookups of this run


@dataclass
class Google:
    """What Search Console told this run. props: the properties to work with. By property: maps (its sitemaps,
    None when unread), info (how far its traffic reads), unread (what could not be read), why_left. By host:
    prop, now (the inspections of this run), failed_before (the URLs that failed earlier). failed_now and tried:
    the URLs whose inspection failed, and those inspected or failed, in this run. search: the URLs the traffic of
    each property named, with their impressions (a property whose traffic was not read is not in it); untracked:
    property -> {host: URLs} of the hosts in them that are not tracked; links: property -> the URLs the answers
    link to; known: host -> the inspections of its URLs outside the sitemaps (inspected, failed, left), and
    known_why: property -> why some were left."""

    on: bool
    hosts_unknown: (
        bool  # the host list could not be read: what Google knows of a host is unknown
    )
    props: list = field(default_factory=list)
    prop: dict = field(default_factory=dict)
    maps: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    unread: dict = field(default_factory=dict)
    now: dict = field(default_factory=dict)
    failed_before: dict = field(default_factory=dict)
    failed_now: set = field(default_factory=set)
    tried: set = field(default_factory=set)
    why_left: dict = field(default_factory=dict)
    search: dict = field(default_factory=dict)
    untracked: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)
    known: dict = field(default_factory=dict)
    known_why: dict = field(default_factory=dict)


# ---------------------------------------------------------------- the sitemaps and the page audit
def read_sites(run):
    """Read the sitemaps and audit the pages of each site to read. The other sites, and those that cannot be
    read, are carried forward."""
    for host in run.tracked:
        if host in run.read_hosts:
            read_site(run, host)
        elif store.has_site(run.conn, run.snap, host):
            run.data[host] = store.get_site(run.conn, run.snap, host) or {}
        else:
            carry(run, host, "not named on the command line")


def carry(run, host, why):
    """Keep the host as the latest earlier snapshot had it."""
    if store.carry_site(run.conn, run.snap, host, {"why": why}) is None:
        store.put_site(
            run.conn, run.snap, host, {"pages": 0, "carried": {"from": None, "why": why}}
        )
        run.conn.commit()

    run.data[host] = store.get_site(run.conn, run.snap, host)


def read_site(run, host):
    base = run.base(host)
    alternates = {}
    got = read_sitemaps(run, host, base, alternates)
    if got is None:
        return

    urls, listed, elsewhere = {}, {}, []
    for sm, rows in got:
        for loc, lm in rows or []:
            # any scheme: a site can list its http pages; a host nobody tracks is never fetched
            if urltools.host(loc) not in run.tracked:
                elsewhere.append(loc)
                continue

            urls.setdefault(loc, lm)
            listed.setdefault(loc, sm)

    if elsewhere:
        output.note(
            f"{host}: {output.plural(len(elsewhere), 'sitemap URL')} left out, "
            f"such as {output.printable(urltools.bare(elsewhere[0]))} (not fetched: not a tracked site)"
        )

    urls = store.set_pages(
        run.conn, run.snap, host, urls
    )  # a URL another host has stays with it
    run.conn.commit()

    read = run.reads[host] = SiteRead(
        base,
        list(urls),
        all(rows is None for _, rows in got),
        {},
        [],
        audit.new_extras(),
        {u: listed[u] for u in urls},
        alternates,
    )

    run.data[host] = {
        "pages": len(urls),
        "sitemaps": [
            {"url": sm, "urls": len(rows)} for sm, rows in got if rows is not None
        ],
    }

    audit_pages(run, host, read)
    run.data[host]["audit"] = {
        "fetched": len(read.urls) - len(read.bad),
        "incomplete": len(read.bad),
    }


def read_sitemaps(run, host, base, alternates):
    """[(sitemap, rows)] of the site, and in `alternates` the hreflang pairs its <url> elements declare; None when
    it is carried forward instead (its sitemaps could not be read, or it lost all of them)."""
    output.progress(f"{host}: reading the sitemaps")
    n0, failed = len(output.FAILS), []
    got = web.site_sitemaps(base, failed, alternates)
    if failed or len(output.FAILS) > n0:
        why = "; ".join(
            output.printable(output.redact(x)) for x in output.FAILS[n0:][:2]
        ) or (f"sitemap {urltools.bare(failed[0])} not read")

        output.FAILS.append(
            f"{host}: the sitemaps were not read, its pages are carried forward"
        )
        run.failed_sitemaps += failed or [base]
        carry(run, host, f"the sitemaps could not be read: {why}")
        return None

    before = store.site_snapshot(run.conn, host, run.snap)
    if all(rows is None for _, rows in got) and (
        before and store.pages(run.conn, before, {host})
    ):  # a site that had pages does not lose them all because its sitemap is gone
        why = "no sitemap found; the previous pages were kept"
        output.FAILS.append(f"{host}: {why}")
        carry(run, host, why)
        return None

    return got


def audit_pages(run, host, read):
    start = time.monotonic()
    for n, u in enumerate(read.urls, 1):
        # a live status line takes every page; a pipe gets one line per batch
        if n % BATCH == 1 or output.STATUS is not None:
            output.progress(
                f"{host}: auditing pages {n}/{len(read.urls)}"
                + output.pace(start, n - 1, len(read.urls))
            )

        if got_page := audit.audit_page(u, read.alternates.get(u, ())):
            facts, read.page_findings[u], p = got_page
            store.update_page(
                run.conn, run.snap, u, a_checked=str(config.TODAY), **facts
            )
            run.conn.commit()  # no transaction stays open while the next page is fetched

            if p:
                audit.note_page(read.extras, u, p)
        else:
            read.bad.append(u)


# ---------------------------------------------------------------- Bing: site numbers, findings and traffic
def read_bing(run, bsites, bing_on):
    host, other = bing_hosts(run, bsites)
    bing = Bing(bing_on, bsites, host, other, {}, [], {})
    if bing_on and run.reads:
        output.progress("Bing: reading the site reports")
        lost = [  # in Search Console, not in Bing Webmaster
            run.found[h]["base"]
            for h in run.reads
            if h in run.found and run.found[h]["engines"] == ["google"]
        ]
        bing.findings = engines.bing_findings(bsites, set(run.reads), bing.data, lost)
        read_bing_traffic(run, bing)

    return bing


def bing_hosts(run, bsites):
    """(host -> the Bing site of its pages, host -> its Bing site under the other scheme), for the hosts read."""
    host, other = {}, {}
    for name, read in run.reads.items():
        found, elsewhere = bing_api.sites_of_pages(
            bsites, urltools.page_base(read.base, read.urls)
        )
        if found:
            host[name] = found
        if elsewhere:
            other[name] = elsewhere

    return host, other


def read_bing_traffic(run, bing):
    mine = [bing.site_of[h] for h in run.reads if h in bing.site_of]
    traffic = (
        bing_api.bing_page_traffic(TRAFFIC_DAYS, mine, bing.traffic) if mine else None
    )
    if traffic is not None and not bing.traffic.get("failed"):
        for h in run.reads:
            for u in run.reads[h].urls if h in bing.site_of else ():
                t = traffic.get(urltools.norm(u), [0, 0])
                store.update_page(
                    run.conn, run.snap, u, b_clicks=t[0], b_impressions=t[1]
                )

        run.conn.commit()


# ---------------------------------------------------------------- Google: properties, sitemaps and traffic
def read_google(run, google_on, dfail):
    """The property of each host read, then its sitemaps and traffic, once per property."""
    google = Google(google_on, dfail)
    if google_on and run.reads:
        output.progress("Google: reading sitemaps and traffic")
        svc = google_client(google)
        for h in run.reads:
            if svc is not None and (p := google_property(run, google.props, h)):
                google.prop[h] = p

        for p in dict.fromkeys(google.prop.values()):
            read_google_property(run, google, svc, p)

    return google


def google_client(google):
    """The Search Console client, and its properties in google.props. None when the client cannot be used: a
    failure of this run."""
    svc = None
    try:
        svc = google_api.gsc()
    except (Exception, output.Die) as e:  # the client cannot be built or refreshed
        google.hosts_unknown = True
        output.FAILS.append(
            f"Google sites.list: {output.msg(e)}"
            if isinstance(e, Exception) and web.transient(e)
            else google_api.google_unusable(e)
        )

    if svc is not None:
        try:
            google.props = google_api.gsc_props(svc)
        except Exception as e:
            google.hosts_unknown = True  # the hosts are then treated like a failed host list, so nothing changes for them
            output.FAILS.append(f"Google sites.list: {output.msg(e)}")

    return svc


def google_property(run, props, host):
    """The Search Console property of a host, chosen from the scheme its pages are on: a Bing site may be
    http:// while the sitemap, the pages and the property are https://."""
    read = run.reads[host]
    return google_api.property_of(urltools.page_base(read.base, read.urls), props)


def read_google_property(run, google, svc, p):
    google.unread[p], google.info[p], google.maps[p] = [], {}, None
    try:
        google.maps[p] = google_api.gsc_sitemaps(svc, p)
    except Exception as e:
        google.unread[p].append("the sitemap list")
        output.FAILS.append(f"Google sitemaps.list: {output.msg(e)}")

    try:
        seen = {}
        traffic = google_api.google_page_traffic(TRAFFIC_DAYS, p, google.info[p], seen)
        for h in google.prop:
            for u in run.reads[h].urls if google.prop[h] == p else ():
                t = traffic.get(urltools.norm(u), [0, 0])
                store.update_page(
                    run.conn, run.snap, u, g_clicks=t[0], g_impressions=t[1]
                )

        note_search(run, google, p, seen)
        run.conn.commit()
    except Exception as e:
        google.info[p].pop("through", None)
        google.unread[p].append("the traffic")
        output.FAILS.append(f"Google searchanalytics.query: {output.msg(e)}")


def note_search(run, google, p, seen):
    """Remember the URLs of the hosts read that the traffic names and that are no page (known URLs, from
    "search"), and count the URLs of the hosts that are not tracked."""
    mine = {h for h in google.prop if google.prop[h] == p}
    pages = {urltools.norm(u) for h in mine for u in run.reads[h].urls}
    store.note_urls(
        run.conn,
        p,
        [
            (u, urltools.host(u), "search", n)
            for u, n in seen.items()
            if urltools.host(u) in mine and urltools.norm(u) not in pages
        ],
        str(config.TODAY),
    )

    google.search[p] = seen
    google.untracked[p] = {}
    for u in seen:
        if (h := urltools.host(u)) not in run.tracked:
            google.untracked[p][h] = google.untracked[p].get(h, 0) + 1

    if not google.untracked[p]:
        del google.untracked[p]


# ---------------------------------------------------------------- Google URL inspection
def inspect_google(run, google):
    """Inspect the pages oldest first, then the URLs Google knows outside the sitemaps, within the daily budget
    of each property, until Google says its quota is spent."""
    google.now = {h: {"inspected": 0, "failed": 0, "left": 0} for h in google.prop}
    google.known = {h: {"inspected": 0, "failed": 0, "left": 0} for h in google.prop}
    google.failed_before = {
        h: failed_urls_before(run.conn, h, run.snap) for h in google.prop
    }

    if not (google.on and google.prop):
        return

    inspector = Inspector(run, google)
    props = list(dict.fromkeys(google.prop.values()))
    total = sum(inspector.inspect(p) for p in props)
    for p in props:
        note_links(run, google, p)

    if inspector.first_error:
        output.FAILS.append(
            f"Google URL inspection: {len(inspector.first_error)} of {total} failed ({inspector.first_error[0]})"
        )


def linked_urls(answer):
    """The URLs an answer links to that can be known URLs: the pages that refer to it and the canonical Google
    chose, without fragments, and no sitemap."""
    idx = answer.get("indexStatusResult") or {}
    return {
        u
        for u in [*(idx.get("referringUrls") or []), idx.get("googleCanonical")]
        if u
        and urltools.is_url(u)
        and "#" not in u
        and u not in idx.get("sitemap", [])
        and not u.lower().endswith((".xml", ".xml.gz"))
    }


def note_links(run, google, p):
    """Remember as known URLs (source "link") what the answers of this run link to: URLs of the property on a
    tracked host that are no page."""
    pages = {urltools.norm(x["url"]) for x in store.pages(run.conn, run.snap)}
    rows = [
        (u, urltools.host(u), "link", None)
        for u in sorted(google.links.get(p, ()))
        if urltools.host(u) in run.tracked
        and google_api.property_for(u, google.props) == p
        and urltools.norm(u) not in pages
    ]
    store.note_urls(run.conn, p, rows, str(config.TODAY))
    run.conn.commit()


class Inspector:
    """The URL inspections of one run: the rows to inspect, and what each answer does to the snapshot."""

    def __init__(self, run, google):
        self.run, self.google = run, google
        self.rows = store.pages(run.conn, run.snap, set(google.prop))
        self.host_of = {p["url"]: p["host"] for p in self.rows}
        self.spent = set()  # properties whose quota is spent
        self.first_error = []  # what each failed lookup said
        self.done = 0

    def inspect(self, p):
        """Inspect the oldest pages of the property that are stale, as many as its budget allows, then the URLs
        outside the sitemaps with half of what is left. Returns how many calls were made."""
        run, google = self.run, self.google
        want = sorted(
            (
                x
                for x in self.rows
                if google.prop[x["host"]] == p and stale(x["g_checked"], run.a.fresh)
            ),
            key=lambda x: (
                x["url"] in google.failed_before[x["host"]],  # failing pages go last
                x["g_checked"] or "",
            ),
        )

        # the calls the property had today, whichever host and snapshot they were for: a failed call counts too
        left_today = store.calls_left(
            run.conn, str(config.TODAY), p, config.CFG["inspect_budget"]
        )
        batch = want[:left_today]
        if batch:
            output.progress(f"Google: inspecting {len(batch)} of {len(want)} pages")
            google_api.inspect_urls([x["url"] for x in batch], p, self.save)
            run.conn.commit()

        for x in want:
            if x["url"] not in google.tried:
                google.now[x["host"]]["left"] += 1

        google.why_left[p] = (
            "quota spent"
            if p in self.spent
            else "inspect_budget"
            if len(batch) < len(want)
            else None
        )

        return len(batch) + self.inspect_known(p)

    def inspect_known(self, p):
        """The stale URLs Google knows outside the sitemaps, on the hosts read, within half of the calls the
        property has left today. Returns how many calls were made."""
        run, google = self.run, self.google
        hosts = {h for h in google.prop if google.prop[h] == p}
        want = sorted(
            (
                k
                for k in known_outside_pages(
                    run.conn,
                    p,
                    hosts,
                    [x["url"] for x in store.pages(run.conn, run.snap)],
                )
                if stale(k["checked"], False)
            ),
            key=known_order,
        )

        if p in self.spent:  # the quota ended with the pages
            got = {"inspected": set(), "failed": set(), "stopped": "quota spent"}
        else:
            limit = (
                store.calls_left(
                    run.conn, str(config.TODAY), p, config.CFG["inspect_budget"]
                )
                // 2
            )
            got = inspect_known(run.conn, p, [k["url"] for k in want], limit)

        for k in want:
            counts = google.known[k["host"]]
            counts["inspected"] += k["url"] in got["inspected"]
            counts["failed"] += k["url"] in got["failed"]
            counts["left"] += k["url"] not in got["inspected"] | got["failed"]

        for answer in got.get("answers", {}).values():
            google.links.setdefault(p, set()).update(linked_urls(answer))

        self.first_error += got.get("errors", [])
        google.known_why[p] = got["stopped"]
        return len(got["inspected"]) + len(got["failed"])

    def save(self, row):
        """Store one answer: the page values and the whole answer, or count the failure. The findings are worked
        out from the answers when the site is written."""
        run, google = self.run, self.google
        host, v = self.host_of[row["url"]], row.get("verdict")
        got = store_answer(run.conn, google.prop[host], row)
        if got == "skipped":
            self.spent.add(google.prop[host])
            return

        google.tried.add(row["url"])
        if got != "answered":
            google.now[host]["failed"] += 1
            google.failed_now.add(row["url"])
            run.conn.commit()
            self.first_error.append(got[1])
            return

        google.links.setdefault(google.prop[host], set()).update(
            linked_urls(row.get("answer", {}))
        )

        store.update_page(
            run.conn,
            run.snap,
            row["url"],
            g_indexed=int(
                diagnosis.is_indexed(v, diagnosis.state_label(row.get("coverageState")))
            ),
            g_state=row.get("coverageState"),
            g_crawled=(row.get("lastCrawlTime") or "")[:10] or None,
            g_canonical=row.get("googleCanonical") or None,
            g_link=row.get("link"),
            g_checked=str(config.TODAY),
        )

        run.conn.commit()  # no transaction stays open while the next URL is inspected
        google.now[host]["inspected"] += 1
        self.done += 1
        if self.done % BATCH == 0:
            output.progress(f"Google: inspected {self.done} pages")


def known_outside_pages(conn, prop, hosts, pages):
    """The known URLs of the property on the hosts that are no page. `pages` are page URLs: a known URL that
    differs from one only by a trailing slash (urltools.norm) is that page, not another URL."""
    mine = {urltools.norm(u) for u in pages}
    return [
        k
        for k in store.known_urls(conn, prop, hosts)
        if urltools.norm(k["url"]) not in mine
    ]


def known_order(k):
    """The order of the URLs outside the sitemaps: the ones that failed last time go last; then never checked
    first, the oldest answer, the source (import, search, link), the most impressions, the URL."""
    failed = bool(k["tried"]) and (not k["checked"] or k["tried"] > k["checked"])
    return (
        failed,
        k["checked"] or "",
        store.SOURCES.index(k["source"]),
        -(k["impressions"] or 0),
        k["url"],
    )


def store_answer(conn, prop, row):
    """Record one inspection result of `prop` without committing. Returns "skipped" for a call the quota
    refused (nothing is stored), ("failed", what it said) for a failed lookup, and "answered" once the answer is
    stored. An answered and a failed call both used quota, so each is counted."""
    v = row.get("verdict")
    if v == "SKIPPED":
        return "skipped"

    day = str(config.TODAY)
    store.count_inspect_call(conn, day, prop)
    if not v or v == "ERROR":  # an answer without a verdict is a failed lookup too
        return "failed", row.get("coverageState") or ("" if v else "no verdict")

    store.save_answer(
        conn, row["url"], day, prop, row.get("answer", {})
    )  # the whole answer, for the findings that are worked out from it
    store.url_checked(
        conn, prop, row["url"], day
    )  # a page that a drill-down lists too is not asked again by --refresh

    return "answered"


def inspect_known(conn, prop, urls, limit):
    """Inspect up to `limit` of the URLs Google knows outside the sitemaps, in the order given. Each call
    (answered or failed, not one skipped after the quota ran out) is counted in the ledger of the day, and each
    answer is stored, with the call, and committed. Returns {"inspected": urls, "failed": urls, "stopped": None
    | "inspect_budget" | "quota spent", "answers": {url: answer}, "errors": what each failed call said}."""
    day = str(config.TODAY)
    got = {
        "inspected": set(),
        "failed": set(),
        "stopped": "inspect_budget" if len(urls) > max(0, limit) else None,
        "answers": {},
        "errors": [],
    }

    def save(row):
        stored = store_answer(conn, prop, row)
        if stored == "skipped":
            got["stopped"] = "quota spent"
            return

        if stored != "answered":
            store.url_tried(conn, prop, row["url"], day)
            got["failed"].add(row["url"])
            got["errors"].append(stored[1])
        else:
            got["inspected"].add(row["url"])
            got["answers"][row["url"]] = row.get("answer", {})

        conn.commit()

    batch = urls[: max(0, limit)]
    if batch:
        output.progress(f"Google: inspecting {len(batch)} of {len(urls)} other URLs")
        google_api.inspect_urls(batch, prop, save)

    return got


# ---------------------------------------------------------------- Bing URL lookups
def look_up_bing(run, bing):
    """Look the pages up oldest first, about one every 3 seconds."""
    bing.now = {
        h: {"looked_up": 0, "failed": 0, "left": 0, "stopped": None}
        for h in run.reads
        if h in bing.site_of
    }

    if not (bing.on and bing.now):
        return

    rows = [
        p
        for p in store.pages(run.conn, run.snap, set(bing.now))
        if stale(p["b_checked"], run.a.fresh)
        and bing_api.bing_site_of(p["url"], bing.sites)
    ]
    rows.sort(key=lambda p: p["b_checked"] or "")

    stop, reasons = bing_api.LookupStop(), []
    start = time.monotonic()
    for n, p in enumerate(rows, 1):
        if stop.why:  # a later run continues
            bing.now[p["host"]]["left"] += 1
            bing.now[p["host"]]["stopped"] = stop.why
            continue

        if n % 10 == 1:
            output.progress(
                f"Bing: looking up pages {n}/{len(rows)}{output.pace(start, n - 1, len(rows))}"
            )

        code, d = bing_api.url_info(
            bing_api.bing_site_of(p["url"], bing.sites), p["url"]
        )
        values, why = bing_api.bing_lookup_values(code, d)
        stop.record(why)
        if (
            why == "throttled"
        ):  # not checked, like the pages after it: the next run asks again
            bing.now[p["host"]]["left"] += 1
            bing.now[p["host"]]["stopped"] = why
            continue

        if values is None:
            bing.now[p["host"]]["failed"] += 1
            reasons.append(why)
            continue

        store.update_page(run.conn, run.snap, p["url"], **values)
        run.conn.commit()
        bing.now[p["host"]]["looked_up"] += 1

    if reasons:
        output.FAILS.append(
            f"Bing GetUrlInfo: {len(reasons)} of {len(rows)} lookups failed ({reasons[0]})"
        )
