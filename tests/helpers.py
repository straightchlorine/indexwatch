"""Plain helpers shared by the test files: fake network, fake Google and Bing, a configured world,
the commands as functions. No fixtures and no tests here; fixtures live in conftest.py."""

import argparse
import datetime
import http.client
import io
import json
import sqlite3
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from indexwatch import (
    audit,
    bing_api,
    cli,
    config,
    diagnosis,
    google_api,
    output,
    store,
    submit,
    sync,
    web,
)

D0 = datetime.date(2026, 11, 16)


# Schemas written by earlier releases, kept as text for the migration tests because the code does not hold them.
V2_INSPECT_CALLS = """
CREATE TABLE IF NOT EXISTS inspect_calls(
    day      TEXT NOT NULL,   -- YYYY-MM-DD
    property TEXT NOT NULL,
    calls    INTEGER NOT NULL,
    PRIMARY KEY (day, property)
) WITHOUT ROWID;
"""

V2_HEAD = """
BEGIN;
CREATE TABLE IF NOT EXISTS snapshot(
    id       INTEGER PRIMARY KEY,
    started  TEXT NOT NULL,   -- UTC timestamp
    finished TEXT             -- NULL = interrupted
);
CREATE TABLE IF NOT EXISTS tracked(host TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS site(
    snapshot_id INTEGER NOT NULL,
    host        TEXT NOT NULL,
    data        TEXT NOT NULL,   -- JSON
    PRIMARY KEY (snapshot_id, host)
);
CREATE TABLE IF NOT EXISTS page(
    snapshot_id   INTEGER NOT NULL,
    url           TEXT NOT NULL,
    host          TEXT NOT NULL,
    lastmod       TEXT,
    g_indexed     INTEGER,
    g_state       TEXT,
    g_crawled     TEXT,
    g_canonical   TEXT,
    g_link        TEXT,
    g_checked     TEXT,   -- YYYY-MM-DD
    b_known       INTEGER,
    b_seen        TEXT,
    b_crawled     TEXT,
    b_checked     TEXT,
    g_clicks      INTEGER,
    g_impressions INTEGER,
    b_clicks      INTEGER,
    b_impressions INTEGER,
    status        INTEGER,
    title         TEXT,
    description   TEXT,
    canonical     TEXT,
    h1            INTEGER,
    words         INTEGER,
    a_checked     TEXT,
    PRIMARY KEY (snapshot_id, url)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS page_url ON page(url, snapshot_id);
CREATE TABLE IF NOT EXISTS finding(
    snapshot_id INTEGER NOT NULL,
    code        TEXT NOT NULL,
    severity    TEXT NOT NULL,
    source      TEXT NOT NULL,
    host        TEXT NOT NULL,
    place       TEXT NOT NULL,
    finding     TEXT NOT NULL,
    action      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS finding_snapshot ON finding(snapshot_id, host);
"""

V2_TAIL = """
PRAGMA user_version = 2;
COMMIT;
"""

V2_SCHEMA = V2_HEAD + V2_INSPECT_CALLS + V2_TAIL
V1_SCHEMA = (V2_HEAD + V2_TAIL).replace("user_version = 2", "user_version = 1")

HTTP_ERRORS: list[
    urllib.error.HTTPError
] = []  # closed after each test by close_http_errors


def http_error(url, code, msg="x", body=b"", hdrs=None):
    """A urllib HTTPError; it owns a temp file, so close_http_errors closes it after the test."""
    err = urllib.error.HTTPError(
        url, code, msg, hdrs or http.client.HTTPMessage(), io.BytesIO(body)
    )
    HTTP_ERRORS.append(err)
    return err


KEY = "k3y-0123456789"


REAL_GSC = google_api.gsc


# ---------------------------------------------------------------- fixtures, fake network
FIX = Path(__file__).resolve().parent / "fixtures"


def fx(name):
    return (FIX / name).read_text()


def gsc(name):
    """A JSON file of tests/fixtures/gsc: real Search Console answers with the hosts renamed to example.dev
    (inspections.json, sitemaps.json, search_pages.json)."""
    return json.loads((FIX / "gsc" / name).read_text(encoding="utf-8"))


def facts(name):
    p = audit.PageFacts()
    p.feed(fx(name))
    return p


def fake_net(monkeypatch, table):
    """Replace fetch_full: table maps url -> (status, headers, text) or (status, final_url, headers, text); unknown urls are 404."""

    def ff(url, **kw):
        r = table.get(url, (404, {}, ""))
        return r if len(r) == 4 else (r[0], url, r[1], r[2])

    monkeypatch.setattr(web, "fetch_full", ff)


def sev(findings):
    return [(x["severity"], x["finding"]) for x in findings]


# ---------------------------------------------------------------- list sync command
def run_list_sync(monkeypatch, path, sitemap, failed=(), apply=False):
    monkeypatch.setattr(submit, "sitemap_scan", lambda: (sitemap, list(failed)))
    a = argparse.Namespace(
        list=str(path), apply=apply, json=True, cmd="list", sub="sync"
    )
    return submit.cmd_list_sync(a)


# ---------------------------------------------------------------- bing_rows and failing reads
def failing_urlopen(monkeypatch, kind):
    def boom(req, timeout=None):
        if kind == "url":
            raise urllib.error.URLError("no route")
        raise http_error(req.full_url, 400, "bad", b"bad request")

    monkeypatch.setattr(urllib.request, "urlopen", boom)


# ---------------------------------------------------------------- submit
THROTTLE = '{"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}'  # Bing's throttle answer


class FakeBing:
    def __init__(self, quota=(200, {"DailyQuota": 10, "MonthlyQuota": 100})):
        self.calls, self.quota = [], quota

    def __call__(self, method, body=None, tries=4, base=2.0, **params):
        self.calls.append((method, body, tries))

        if method == "GetFeeds":
            return 200, [
                {
                    "Url": "https://b.dev/old.xml",
                    "Status": "Success",
                    "LastCrawled": "/Date(1700000000000)/",
                }
            ]

        if method == "GetUrlSubmissionQuota":
            return self.quota

        return 200, {}

    def submits(self):
        return [c for c in self.calls if c[0].startswith("Submit")]


def submit_setup(monkeypatch, fb):
    monkeypatch.setattr(bing_api, "bing", fb)
    monkeypatch.setattr(
        bing_api, "bing_sites", lambda: ["https://a.dev/", "https://b.dev/"]
    )
    monkeypatch.setattr(
        web,
        "sitemaps_of",
        lambda site: (
            [site + "sitemap.xml"]
            if "a.dev" in site
            else [site + "old.xml", site + "new.xml"]
        ),
    )


def sub_args(**kw):
    return argparse.Namespace(
        **{
            "apply": False,
            "force": False,
            "stale_days": 30,
            "bing_only": True,
            "google_only": False,
            "json": True,
            "cmd": "submit",
            "sub": None,
            **kw,
        }
    )


# ---------------------------------------------------------------- main(): exit codes and the JSON error document
def run_main(monkeypatch, capsys, argv, fn):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    monkeypatch.setattr(sync, "cmd_sites", fn)

    with pytest.raises(SystemExit) as e:
        cli.main()

    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


class FakeResp:
    def __init__(self, url, headers=(), body=b"ok", status=200):
        self.url, self.status, self._body = url, status, body
        self.headers = http.client.HTTPMessage()
        for k, v in headers:
            self.headers.add_header(k, v)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]


def serve(monkeypatch, table):
    """Mock urlopen: url -> body bytes, (status, body) or (status, body, headers) or an exception; unknown urls are 404."""
    seen = []

    def uo(req, timeout=None):
        seen.append(req.full_url)
        r = table.get(req.full_url, (404, b"nope"))
        if isinstance(r, Exception):
            raise r
        if isinstance(r, bytes):
            r = (200, r)

        st, body, *h = r
        hd = list((h[0] if h else {}).items())
        if st >= 400:
            raise http_error(req.full_url, st, body=body)

        return FakeResp(req.full_url, hd, body, st)

    monkeypatch.setattr(urllib.request, "urlopen", uo)
    return seen


# ---- sitemaps
def idx(*locs):
    return (
        "<sitemapindex>"
        + "".join(f"<sitemap><loc>{x}</loc></sitemap>" for x in locs)
        + "</sitemapindex>"
    )


def urlset(*locs):
    return "<urlset>" + "".join(f"<url><loc>{x}</loc></url>" for x in locs) + "</urlset>"


# ---- Google quota
class GErr(Exception):
    def __init__(self, status, content=b""):
        super().__init__(f"HttpError {status} {content!r}")
        self.resp, self.content = types.SimpleNamespace(status=status), content


def fake_gsc(monkeypatch, script):
    """script: one result per call, a dict or an exception; returns the list of inspected urls."""
    calls = []

    def inspect(body):
        calls.append(body["inspectionUrl"])
        r = script[min(len(calls), len(script)) - 1]

        def execute():
            if isinstance(r, Exception):
                raise r
            return r

        return types.SimpleNamespace(execute=execute)

    svc = types.SimpleNamespace(
        urlInspection=lambda: types.SimpleNamespace(
            index=lambda: types.SimpleNamespace(inspect=inspect)
        )
    )
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    return calls


# ---------------------------------------------------------------- one engine, or none
def run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    with pytest.raises(SystemExit) as e:
        cli.main()
    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


def fake_google_libs(monkeypatch):
    for name in (
        "google",
        "google.oauth2",
        "google.oauth2.service_account",
        "googleapiclient",
        "googleapiclient.discovery",
    ):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))


# ---------------------------------------------------------------- check
HTMLH = {"Content-Type": "text/html; charset=utf-8"}


def good_page(url):
    t = (url + " " + "x" * 60)[:55]
    d = (url + " " + "d" * 200)[:155]
    words = " ".join(["word"] * 60)

    return (
        f'<!doctype html><html lang="en"><head><title>{t}</title>'
        f'<meta name="description" content="{d}">'
        '<meta name="viewport" content="width=device-width">'
        '<meta property="og:image" content="https://a.dev/og.png">'
        f'<link rel="canonical" href="{url}"><link rel="icon" href="/i.png">'
        f"</head><body><h1>Hello</h1><p>{words}</p></body></html>"
    ).encode()


def world(paths, robots="Sitemap: https://a.dev/s.xml\n", lastmods=None, sitemap=True):
    """A site at https://a.dev: robots.txt, one sitemap and good pages."""
    urls = [f"https://a.dev{p}" for p in paths]
    lm = lastmods or {}

    t = {
        "https://a.dev/robots.txt": robots.encode(),
        "https://a.dev/i.png": (200, b"png", {"Content-Type": "image/png"}),
    }

    if sitemap:
        t["https://a.dev/s.xml"] = (
            "<urlset>"
            + "".join(
                f"<url><loc>{u}</loc>"
                + (f"<lastmod>{lm[u]}</lastmod>" if u in lm else "")
                + "</url>"
                for u in urls
            )
            + "</urlset>"
        ).encode()

    for u in urls:
        t[u] = (200, good_page(u), HTMLH)

    return t


# ---------------------------------------------------------------- history database and sync
def ms(d):
    return int(
        datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.UTC).timestamp() * 1000
    )


def msd(d):
    return f"/Date({ms(d)})/"


def page_table(host, paths):
    """robots.txt, one sitemap and good pages for one host (like world(), for any host)."""
    urls = [f"https://{host}{p}" for p in paths]
    t = {
        f"https://{host}/robots.txt": f"Sitemap: https://{host}/s.xml\n".encode(),
        f"https://{host}/i.png": (200, b"png", {"Content-Type": "image/png"}),
        f"https://{host}/s.xml": (
            "<urlset>"
            + "".join(f"<url><loc>{u}</loc></url>" for u in urls)
            + "</urlset>"
        ).encode(),
    }

    t.update({u: (200, good_page(u), HTMLH) for u in urls})
    return t


def indexed(
    url, state="Submitted and indexed", verdict="PASS", crawled="2026-11-10T08:00:00Z"
):
    return {
        "inspectionResult": {
            "inspectionResultLink": f"https://search.google.com/search-console/inspect?u={url}",
            "indexStatusResult": {
                "verdict": verdict,
                "coverageState": state,
                "lastCrawlTime": crawled,
                "googleCanonical": url,
                "userCanonical": url,
                "pageFetchState": "SUCCESSFUL",
                "robotsTxtState": "ALLOWED",
                "indexingState": "INDEXING_ALLOWED",
            },
        }
    }


class World:
    """Sites, Bing and Google for sync tests. Pages and Bing go through a mocked urlopen (so the real bing_api.bing runs,
    with the key in its URLs); Google is a fake service behind google_api.gsc."""

    def __init__(self, monkeypatch, hosts=("a.dev",), paths=("/", "/a", "/b")):
        self.hosts, self.paths, self.bing_sites = (
            list(hosts),
            {h: list(paths) for h in hosts},
            list(hosts),
        )

        self.table = {}
        self.bing_calls, self.inspected, self.bodies = [], [], []
        self.lookup_fail = {}  # url -> HTTP status Bing answers with
        self.lookup_body = f"boom {KEY}"  # the body of that answer
        self.on_lookup = None  # called with the url before a lookup answers
        self.answers = {}  # url -> Google inspection answer or exception
        self.g_traffic = {"https://a.dev/a": (2, 10)}
        self.g_sitemaps = None  # the sitemaps Search Console lists: None = each host's s.xml, else dicts

        self.rebuild()
        self.seen = serve(monkeypatch, self.table)
        site_open = urllib.request.urlopen

        def urlopen(req, timeout=None):
            if req.full_url.startswith(bing_api.BING):
                return self.bing_answer(req.full_url)
            return site_open(req, timeout)

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(google_api, "gsc", lambda write=False: self.service())
        monkeypatch.setenv("BING_API_KEY", KEY)

    def rebuild(self):
        self.table.clear()
        for h in self.hosts:
            self.table.update(page_table(h, self.paths[h]))

    def lookups(self):
        return [u for m, u in self.bing_calls if m == "GetUrlInfo"]

    def bing_answer(self, url):
        sp = urllib.parse.urlsplit(url)
        method, q = sp.path.rsplit("/", 1)[-1], dict(urllib.parse.parse_qsl(sp.query))
        self.bing_calls.append((method, q.get("url")))

        d = []
        if method == "GetUserSites":
            d = [  # a site given as a URL is used as it is
                {"Url": h if "://" in h else f"https://{h}/", "IsVerified": True}
                for h in self.bing_sites
            ]
        elif method == "GetCrawlStats":
            d = [
                {
                    **dict.fromkeys(bing_api.CRAWL_FIELDS, 0),
                    "Date": msd(config.TODAY - datetime.timedelta(days=2)),
                    "InIndex": 10,
                    "CrawledPages": 3,
                }
            ]
        elif method == "GetPageStats":
            d = [
                {
                    "Query": f"https://{h}/a",
                    "Date": msd(config.TODAY - datetime.timedelta(days=3)),
                    "Clicks": 1,
                    "Impressions": 5,
                }
                for h in self.hosts
            ]
        elif method == "GetUrlInfo":
            if self.on_lookup:
                self.on_lookup(q["url"])

            if q["url"] in self.lookup_fail:
                raise http_error(
                    url, self.lookup_fail[q["url"]], body=self.lookup_body.encode()
                )

            d = {
                "DiscoveryDate": msd(datetime.date(2026, 1, 1)),
                "LastCrawledDate": msd(datetime.date(2026, 2, 1)),
            }

        return FakeResp(url, [], json.dumps({"d": d}).encode())

    def service(self):
        w = self

        def req(fn):
            return types.SimpleNamespace(execute=fn)

        def query(siteUrl, body):
            w.bodies.append(body)

            if body["dimensions"] == ["date"]:
                rows = [
                    {"keys": [str(config.TODAY - datetime.timedelta(days=n))]}
                    for n in (3, 4)
                ]
            else:
                rows = [
                    {"keys": [u], "clicks": c, "impressions": i, "position": 3}
                    for u, (c, i) in w.g_traffic.items()
                ]

            return req(lambda: {"rows": rows})

        def inspect(body):
            url = body["inspectionUrl"]
            w.inspected.append(url)
            r = w.answers.get(url) or indexed(url)

            def run():
                if isinstance(r, Exception):
                    raise r
                return r

            return req(run)

        return types.SimpleNamespace(
            sitemaps=lambda: types.SimpleNamespace(
                list=lambda siteUrl: req(
                    lambda: {
                        "sitemap": [{"path": f"https://{h}/s.xml"} for h in w.hosts]
                        if w.g_sitemaps is None
                        else w.g_sitemaps
                    }
                )
            ),
            searchanalytics=lambda: types.SimpleNamespace(query=query),
            urlInspection=lambda: types.SimpleNamespace(
                index=lambda: types.SimpleNamespace(inspect=inspect)
            ),
        )

    def forget(self):
        for x in (self.seen, self.bing_calls, self.inspected):
            x.clear()


def conf(cfg, tmp_path, extra=""):
    return cfg(
        f'property = "sc-domain:a.dev"\ndata_dir = "{tmp_path / "data"}"\n{extra}'
    )


def db(tmp_path, sql, *args):
    c = sqlite3.connect(tmp_path / "data" / "history.db")
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args)]
    finally:
        c.close()


def pages_of(tmp_path, snap, host="a.dev"):
    rows = db(
        tmp_path,
        "SELECT * FROM page WHERE snapshot_id=? AND host=? ORDER BY url",
        snap,
        host,
    )
    return {r["url"].replace(f"https://{host}", "") or "/": r for r in rows}


def sync_json(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "sync", *argv, "--json")
    return code, (json.loads(out) if out else None), err


def bing_4xx(w):
    """Make the fake Bing report 4 URLs with 4xx, so that every sync has a Bing finding."""
    orig = w.bing_answer

    def answer(url):
        if "GetCrawlStats" in url:
            row = {
                **dict.fromkeys(bing_api.CRAWL_FIELDS, 0),
                "Code4xx": 4,
                "Date": msd(D0),
                "InIndex": 1,
                "CrawledPages": 1,
            }

            return FakeResp(url, [], json.dumps({"d": [row]}).encode())

        return orig(url)

    w.bing_answer = answer


def finding_keys(tmp_path, snap, source):
    return sorted(
        (f["code"], f["place"])
        for f in db(
            tmp_path,
            "SELECT * FROM finding WHERE snapshot_id=? AND source=?",
            snap,
            source,
        )
    )


# ---- findings read back from the database
def codes_of(tmp_path, snap, source=None):
    q, args = "SELECT source, code, place FROM finding WHERE snapshot_id=?", [snap]
    if source:
        q, args = q + " AND source=?", [*args, source]
    return sorted((r["source"], r["code"], r["place"]) for r in db(tmp_path, q, *args))


def no_description(url):
    return good_page(url).replace(b'<meta name="description"', b'<meta name="x"')


# ---------------------------------------------------------------- changes, status, issues
def put_snapshot(tmp_path, finished, pages, findings=None, data=None):
    """Write a finished snapshot straight into the history. pages: {host: {path: {column: value}}};
    findings: {host: [(code, severity, where)]} (source Page); data: {host: site data}. Returns its id."""
    conn = store.open_db(tmp_path / "data")
    try:
        snap = conn.execute(
            "INSERT INTO snapshot(started, finished) VALUES (?, ?)", (finished, finished)
        ).lastrowid

        for host, rows in pages.items():
            default = {"pages": len(rows), "not_connected": []}
            store.put_site(conn, snap, host, (data or {}).get(host, default))

            for path, cols in rows.items():
                url = f"https://{host}{path}"
                conn.execute(
                    "INSERT INTO page(snapshot_id, url, host) VALUES (?, ?, ?)",
                    (snap, url, host),
                )

                if cols:
                    store.update_page(conn, snap, url, **cols)

            store.replace_findings(
                conn,
                snap,
                host,
                [
                    output.fnd(c, sev, "Page", where, f"text {finished}", "act")
                    for c, sev, where in (findings or {}).get(host, [])
                ],
            )

        conn.commit()
        return snap
    finally:
        conn.close()


# the columns of the page table, in the order of the schema
PAGE_COLS = (
    "snapshot_id",
    "url",
    "host",
    "lastmod",
    "g_indexed",
    "g_state",
    "g_crawled",
    "g_canonical",
    "g_link",
    "g_checked",
    "b_known",
    "b_seen",
    "b_crawled",
    "b_checked",
    "g_clicks",
    "g_impressions",
    "b_clicks",
    "b_impressions",
    "status",
    "title",
    "description",
    "canonical",
    "h1",
    "words",
    "a_checked",
    "html_hash",
    "hreflang",
)

T1, T2, T3 = "2026-11-01T08:00:00Z", "2026-11-10T08:00:00Z", "2026-11-16T08:00:00Z"


def changes(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "changes", *argv, "--json")
    return code, json.loads(out), err


def two_syncs(cfg, monkeypatch, capsys, tmp_path, today, lose="/a"):
    """A first snapshot, then one a day later in which `lose` is no longer indexed in Google."""
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync_json(monkeypatch, capsys)

    today(1)
    w.answers = {
        f"https://a.dev{lose}": indexed(
            f"https://a.dev{lose}", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    return w


def status(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "status", *argv, "--json")
    return code, json.loads(out), err


def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the network was used")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(google_api, "gsc", refuse)


def google_places(tmp_path, snap):
    return {
        r["place"]
        for r in db(
            tmp_path,
            "SELECT place FROM finding WHERE snapshot_id=? AND source='Google' AND code='google-not-indexed'",
            snap,
        )
    }


def not_indexed(tmp_path, snap):
    return {
        r["url"].removeprefix("https://")
        for r in db(
            tmp_path, "SELECT url FROM page WHERE snapshot_id=? AND g_indexed=0", snap
        )
    }


# ---------------------------------------------------------------- finding and traffic helpers
def finding(code, where, severity="warning", text="text"):
    return {"code": code, "where": where, "severity": severity, "finding": text}


def traffic_pages(old, new):
    return (
        {"/": {"g_impressions": old[0], "g_clicks": old[1]}},
        {"/": {"g_impressions": new[0], "g_clicks": new[1]}},
    )


HTML = {"content-type": "text/html"}


# ---------------------------------------------------------------- connect and doctor
BING_KEY = "bing-secret-0123456789"
PEM = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC-secret-private-body"
READ, WRITE = google_api.READ, google_api.WRITE


def conf_dir():
    return config.CFG["path"].parent


def data_dir():
    return Path(config.CFG["data_dir"])


def run(monkeypatch, capsys, *argv, stdin=None):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))

    with pytest.raises(SystemExit) as e:
        cli.main()

    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


def entries(*pairs):
    return [{"siteUrl": s, "permissionLevel": lv} for s, lv in pairs]


class Svc:
    """A fake Search Console service: sites, sitemaps and a record of the calls."""

    def __init__(self, ent, maps=None, pages=None):
        self.ent, self.maps, self.calls = ent, maps or {}, []
        self.pages = (
            pages or {}
        )  # property -> {url: impressions} of its Search Analytics rows

    def req(self, name, fn):
        self.calls.append(name)
        return types.SimpleNamespace(execute=fn)

    def sites(self):
        return types.SimpleNamespace(
            list=lambda: self.req("sites", lambda: {"siteEntry": self.ent})
        )

    def searchanalytics(self):
        def query(siteUrl, body):
            rows = [
                {"keys": [u], "clicks": 0, "impressions": n, "position": 1.0}
                for u, n in self.pages.get(siteUrl, {}).items()
            ]
            return self.req(f"query {siteUrl}", lambda: {"rows": rows})

        return types.SimpleNamespace(query=query)

    def sitemaps(self):
        return types.SimpleNamespace(
            list=lambda siteUrl: self.req(
                "sitemaps " + siteUrl,
                lambda: {"sitemap": [{"path": p} for p in self.maps.get(siteUrl, [])]},
            ),
            submit=lambda siteUrl, feedpath: self.req(
                f"submit {siteUrl} {feedpath}", lambda: {}
            ),
        )


SITES = [
    {"Url": "https://a.dev/", "IsVerified": True},
    {"Url": "https://b.dev/", "IsVerified": True},
    {"Url": "https://c.dev/", "IsVerified": False},
]


class Creds:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def fake_google(monkeypatch, svc=None, flow_creds=None):
    """The Google modules as fakes; returns a record of what was asked of them."""
    rec = types.SimpleNamespace(
        sa=[], sa_info=[], user=[], built=[], flow=[], refreshed=[], user_creds=None
    )

    mods = {}
    for name in (
        "google",
        "google.auth",
        "google.auth.transport",
        "google.auth.transport.requests",
        "google.oauth2",
        "google.oauth2.service_account",
        "google.oauth2.credentials",
        "googleapiclient",
        "googleapiclient.discovery",
        "google_auth_oauthlib",
        "google_auth_oauthlib.flow",
    ):
        mods[name] = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, mods[name])

    def from_sa(path, scopes):
        rec.sa.append((str(path), scopes))
        return Creds(kind="service_account", path=str(path), scopes=scopes)

    def from_user(path, scopes=None):
        rec.user.append(str(path))
        info = json.loads(Path(path).read_text())
        creds = rec.user_creds or Creds(
            token=info.get("token"), expired=False, scopes=info.get("scopes")
        )
        creds.kind = "user"
        return creds

    def from_sa_info(info, scopes):
        rec.sa_info.append((info["client_email"], scopes))
        return Creds(kind="service_account", info=info, scopes=scopes)

    mods["google.oauth2.service_account"].Credentials = types.SimpleNamespace(
        from_service_account_file=from_sa, from_service_account_info=from_sa_info
    )
    mods["google.oauth2.credentials"].Credentials = types.SimpleNamespace(
        from_authorized_user_file=from_user
    )
    mods["google.auth.transport.requests"].Request = lambda: "request"

    def build(name, version, credentials=None, cache_discovery=True):
        rec.built.append(credentials)
        return svc

    mods["googleapiclient.discovery"].build = build

    class Flow:
        def __init__(self, path, scopes):
            rec.flow.append({"path": str(path), "scopes": scopes})

        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            return cls(path, scopes)

        def authorization_url(self, **kw):
            return "https://accounts.example/auth?x=1", "state"

        def run_local_server(self, **kw):
            self.authorization_url()
            rec.flow[-1].update(kw)
            return flow_creds

    mods["google_auth_oauthlib.flow"].InstalledAppFlow = Flow
    return rec


def sa_key(path, email="robot@proj.iam.gserviceaccount.com"):
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": email,
                "private_key": f"-----BEGIN PRIVATE KEY-----\n{PEM}\n-----END PRIVATE KEY-----\n",
            }
        )
    )

    return path


SITEMAP_XML = "<urlset><url><loc>https://a.dev/</loc></url></urlset>"


def sitemap_published(
    monkeypatch, status=200, text=SITEMAP_XML, answers=None, declared=None
):
    """Sitemap fetches answer status and text; with `answers` ({url: (status, text)}) any other URL is a 404.
    Every site declares its sitemap.xml unless `declared` lists the Sitemap: lines. Returns the URLs fetched."""
    monkeypatch.setattr(
        web,
        "sitemaps_of",
        lambda site: [site + "sitemap.xml"] if declared is None else list(declared),
    )

    seen = []

    def fetch_full(url, limit=0):
        seen.append(url)
        st, body = (status, text) if answers is None else answers.get(url, (404, ""))
        return st, url, {}, body

    monkeypatch.setattr(web, "fetch_full", fetch_full)
    return seen


def stored_key(email="old@proj.iam.gserviceaccount.com"):
    """A working service account key in the credentials file."""
    conf_dir().mkdir(parents=True, exist_ok=True)
    return sa_key(conf_dir() / "credentials.json", email)


def latin1_env():
    conf_dir().mkdir(parents=True, exist_ok=True)
    path = conf_dir() / ".env"
    path.write_bytes(b"# caf\xe9\nBING_API_KEY=abc\n")
    return path


# hosts and rows for the Google diagnosis tests (real cases, hosts renamed)
BLOG, TOOLS, PORTAL, DATA, HOME, WIKI = (
    "https://blog.example.dev",
    "https://tools.example.dev",
    "https://docs.portal.example.dev",
    "https://docs.data.example.dev",
    "https://example.dev",
    "https://wiki.example.dev",
)


def page(url, **kw):
    """A stored page row: audited today, 200, plenty of text, its own canonical."""
    row = {
        "url": url,
        "lastmod": None,
        "g_indexed": 0,
        "g_checked": "2026-11-27",
        "status": 200,
        "words": 800,
        "canonical": url,
        "hreflang": None,
        "a_checked": "2026-11-27",
    }

    return {**row, **kw}


def site_facts(pages, listed=None, gsc_maps=None, codes=None):
    """Site facts for the diagnosis rules, with no answers of other pages."""
    return diagnosis.site_facts(
        "h", pages, {}, listed or {}, gsc_maps or {}, codes or {}
    )


def known(url, impressions=0):
    return {"url": url, "impressions": impressions}
