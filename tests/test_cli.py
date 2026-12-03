"""Tests for indexwatch: no network, no real keys, no Google libraries."""

import argparse
import datetime
import gzip
import http.client
import io
import json
import os
import re
import sqlite3
import stat
import sys
import types
import urllib.error
from pathlib import Path

import pytest

from indexwatch import cli, store

KEY = "k3y-0123456789"


@pytest.fixture(autouse=True)
def clean_state():
    """Module state must not leak between tests (random order)."""
    for d in (cli.FAILS, cli.DEAD, cli.SKIPPED, cli.CFG):
        d.clear()
    cli._KEY = ""


@pytest.fixture(autouse=True)
def every_finding_has_a_code(monkeypatch):
    """Every finding any test produces must carry a code from cli.CODES."""
    made = []
    real = cli.fnd

    def spy(*a, **k):
        made.append(real(*a, **k))
        return made[-1]

    monkeypatch.setattr(cli, "fnd", spy)
    yield
    assert all(f["code"] in cli.CODES for f in made), [
        f for f in made if f["code"] not in cli.CODES
    ]


REAL_BING, REAL_GOOGLE = cli.bing_connected, cli.google_connected
REAL_GSC = cli.gsc


@pytest.fixture(autouse=True)
def engines_connected(monkeypatch):
    """Most tests mock cli.bing and cli.gsc, so both engines count as connected; `bare_env` undoes that."""
    monkeypatch.setattr(cli, "bing_connected", lambda: True)
    monkeypatch.setattr(cli, "google_connected", lambda: True)


@pytest.fixture
def bare_env(monkeypatch, tmp_path):
    """The real connected checks in an empty environment: no keys, no credentials, no config file.
    A test that needs a config calls cfg(...) afterwards."""
    monkeypatch.setattr(cli, "bing_connected", REAL_BING)
    monkeypatch.setattr(cli, "google_connected", REAL_GOOGLE)
    for k in ("BING_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "none" / "config.toml"))
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    cli.load_config()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Load a config from a tmp file; returns a function taking the TOML text."""

    def load(text=""):
        f = tmp_path / "config.toml"
        f.write_text(text)
        monkeypatch.setenv("INDEXWATCH_CONFIG", str(f))
        cli.load_config()
        return f

    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    return load


# ---------------------------------------------------------------- config
def test_config_defaults(cfg, monkeypatch, tmp_path):
    f = cfg("")
    c = cli.CFG
    assert c["property"] is None
    assert c["url_list"] == f.parent / "url-list.txt"
    assert c["env_file"] == f.parent / ".env"
    assert c["credentials"] == f.parent / "credentials.json"
    assert (c["timeout"], c["min_words"], c["sites"]) == (30, 50, {})


def test_config_missing_file_means_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "nope.toml"))
    cli.load_config()
    assert cli.CFG["timeout"] == 30


def test_config_values_and_tilde(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg(
        'property = "sc-domain:x.dev"\nenv_file = "~/e.env"\ntimeout = 5\n'
        '[sites."a.x.dev"]\nnotes = "n"\npages = 3\nsitemaps = ["https://a.x.dev/s.xml"]\n'
    )
    c = cli.CFG
    assert c["property"] == "sc-domain:x.dev"
    assert c["env_file"] == tmp_path / "e.env"
    assert c["timeout"] == 5
    assert c["sites"]["a.x.dev"]["notes"] == "n"
    assert cli.sitemaps_of("https://a.x.dev/") == [
        "https://a.x.dev/s.xml"
    ]  # config wins, no fetch


@pytest.mark.parametrize(
    "text",
    [
        'propertty = "x"\n',
        '[sites."a"]\nrepo = "x"\n',
        'bing_list = "x"\n',
        'cache_dir = "~/c"\n',
    ],
)
def test_config_unknown_key_exits_2(cfg, text, capsys):
    with pytest.raises(SystemExit) as e:
        cfg(text)
    assert e.value.code == 2
    assert "unknown key" in capsys.readouterr().err


def test_bing_key_env_wins_then_file(cfg, monkeypatch, tmp_path):
    env = tmp_path / "e.env"
    env.write_text('BING_API_KEY="from-file"\n')
    cfg(f'env_file = "{env}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert cli.bing_key() == "from-file"
    monkeypatch.setenv("BING_API_KEY", "from-env")
    assert cli.bing_key() == "from-env"
    monkeypatch.delenv("BING_API_KEY")
    env.unlink()
    with pytest.raises(SystemExit) as e:
        cli.bing_key()
    assert e.value.code == 2


# ---------------------------------------------------------------- redact
def test_redact(monkeypatch):
    monkeypatch.setattr(cli, "_KEY", KEY)
    pem = "-----BEGIN PRIVATE KEY-----\nabc\ndef\n-----END PRIVATE KEY-----"
    text = f"key {KEY} url https://x/y?apikey=other&q=1 {pem} done"
    out = cli.redact(text)
    assert KEY not in out and "other" not in out and "abc" not in out
    assert "q=1" in out and "done" in out


def test_redact_runs_before_truncation(monkeypatch):
    monkeypatch.setattr(cli, "_KEY", KEY)
    for n in range(14, 30):  # whichever cut falls inside the key
        text = cli.msg(ValueError("x" * 8 + KEY), n)
        assert "k3y" not in text and len(text) <= n


# ---------------------------------------------------------------- retry
def test_retry_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("slow")
        return "ok"

    assert cli.retry(fn) == "ok"
    assert sleeps == [2.0, 4.0]


def test_retry_gives_up(monkeypatch):
    sleeps = []
    monkeypatch.setattr(cli.time, "sleep", sleeps.append)
    calls = []

    def fn():
        calls.append(1)
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        cli.retry(fn, tries=4, base=2.0, cap=5.0)
    assert len(calls) == 4
    assert sleeps == [2.0, 4.0, 5.0]


def test_retry_not_retriable_passes_through(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda s: pytest.fail("must not sleep"))
    calls = []

    def fn():
        calls.append(1)
        raise urllib.error.HTTPError("u", 404, "nf", {}, None)

    with pytest.raises(urllib.error.HTTPError):
        cli.retry(fn)
    assert len(calls) == 1


def test_transient():
    assert cli.transient(urllib.error.HTTPError("u", 429, "", {}, None))
    assert cli.transient(urllib.error.HTTPError("u", 503, "", {}, None))
    assert not cli.transient(urllib.error.HTTPError("u", 403, "", {}, None))
    e = urllib.error.HTTPError("u", 400, "", {}, None)
    e.body = '{"Message":"Throttle user"}'
    assert cli.transient(e)
    assert cli.transient(urllib.error.URLError("dns"))


# ---------------------------------------------------------------- sitemap parsing
def test_parse_sitemap():
    xml = (
        "<urlset><url><loc>https://a/1</loc><lastmod>2026-01-02</lastmod></url>"
        "<url>\n <loc>https://a/2</loc>\n</url></urlset>"
    )
    assert cli.parse_sitemap(xml) == [("https://a/1", "2026-01-02"), ("https://a/2", "")]
    assert cli.parse_sitemap("") == []


def test_parse_two_sitemaps():
    one = "<url><loc>https://a/1</loc></url>"
    two = "<url><loc>https://b/1</loc><lastmod>2026-02-03T10:00:00Z</lastmod></url>"
    assert [loc for loc, _ in cli.parse_sitemap(one) + cli.parse_sitemap(two)] == [
        "https://a/1",
        "https://b/1",
    ]


# ---------------------------------------------------------------- bing()
def test_bing_network_error_returns_failure_tuple(cfg, monkeypatch):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)

    def boom(req, timeout=None):
        assert timeout == 30
        raise urllib.error.URLError(f"cannot reach {req.full_url}")

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    st, body = cli.bing("GetUserSites")
    assert st == 0
    assert KEY not in body and "apikey=***" in body
    assert cli.FAILS and KEY not in cli.FAILS[0]


# ---------------------------------------------------------------- fixtures, fake network
FIX = Path(__file__).resolve().parent / "fixtures"


def fx(name):
    return (FIX / name).read_text()


def facts(name):
    p = cli.PageFacts()
    p.feed(fx(name))
    return p


def fake_net(monkeypatch, table):
    """Replace fetch_full: table maps url -> (status, headers, text) or (status, final_url, headers, text); unknown urls are 404."""

    def ff(url, **kw):
        r = table.get(url, (404, {}, ""))
        return r if len(r) == 4 else (r[0], url, r[1], r[2])

    monkeypatch.setattr(cli, "fetch_full", ff)


def sev(findings):
    return [(x["severity"], x["finding"]) for x in findings]


# ---------------------------------------------------------------- sitemap fixture
def test_parse_hub_sitemap():
    rows = cli.parse_sitemap(fx("sitemap.xml"))
    assert len(rows) == 5
    assert rows[0] == ("https://www.example.com", "2026-10-12")
    assert ("https://www.example.com/about", "") == rows[3]  # no lastmod


# ---------------------------------------------------------------- rule 2: thin raw HTML
def test_words_shell_and_server_rendered():
    usher, hub = facts("shell.html"), facts("page.html")
    assert 5 <= usher.words < 50
    assert 60 <= hub.words <= 200
    assert facts("shell-no-h1.html").words < 10


def test_words_ignore_script_style_template_but_count_noscript():
    p = cli.PageFacts()
    p.feed(
        "<html><head><title>t t t</title><style>a b c</style></head><body><script>var x = 'one two three'</script>"
        "<template><p>hidden words here</p></template><style>d e f</style><p>one two</p><noscript>three four five</noscript></body></html>"
    )
    assert p.words == 5


def test_words_without_head_or_body_tags():
    p = cli.PageFacts()
    p.feed(
        "<title>a b c</title><meta charset=utf-8><h1>one two</h1><p>three four five six</p><script>x y z</script>"
    )
    assert p.words == 6
    q = cli.PageFacts()
    q.feed(
        "<html><head><title>a b</title><meta name=description content='x y'><body><p>one two three</p>"
    )  # no </head>
    assert q.words == 3


def test_rule_thin():
    f = cli.rule_thin("app.example.com/", 8, 50)
    assert sev(f) == [("warning", "8 words of text in the raw HTML (threshold 50)")]
    assert "prerender" in f[0]["action"]
    assert cli.rule_thin("w", 50, 50) == [] and cli.rule_thin("w", 400, 50) == []
    assert (
        cli.rule_thin("hub/work", facts("page.html").words, 50) == []
    )  # short real pages are not shells
    assert (
        cli.rule_thin("app.example.com/", facts("shell.html").words, 50)[0]["severity"]
        == "warning"
    )


# ---------------------------------------------------------------- rule 4: shared canonical
def test_shared_canonical_usher_routes():
    home, about = facts("shell.html"), facts("shell.html")
    assert home.canonical == about.canonical
    canons = {}
    for w, p in (
        ("app.example.com/", home),
        ("app.example.com/about", about),
        ("www.example.com/work", facts("page.html")),
    ):
        canons.setdefault((w.split("/")[0], p.canonical), []).append(w)
    f = cli.rule_shared_canonical(canons)
    assert len(f) == 1 and f[0]["severity"] == "warning"
    assert f[0]["finding"] == f"2 routes share one canonical: {home.canonical}"
    assert "self-referencing canonical" in f[0]["action"]


def test_shared_canonical_distinct_is_quiet():
    assert (
        cli.rule_shared_canonical(
            {("a", "https://a/1"): ["a/1"], ("a", "https://a/2"): ["a/2"]}
        )
        == []
    )
    assert cli.rule_shared_canonical({("a", "https://a/1"): ["a/1", "a/1"]}) == []


# ---------------------------------------------------------------- rule 1 and 3
def test_rule_status():
    assert sev(cli.rule_status("a/x", "https://a/x", 404, "https://a/x")) == [
        ("error", "sitemap URL returns HTTP 404")
    ]
    assert sev(cli.rule_status("a/x", "https://a/x", 200, "https://a/y")) == [
        ("error", "sitemap URL redirects to https://a/y")
    ]
    assert cli.rule_status("a/x", "https://a/x", 200, "https://a/x") == []


def test_rule_xrobots():
    assert (
        sev(cli.rule_xrobots("a/x", {"x-robots-tag": "NoIndex, nofollow"}))[0][0]
        == "error"
    )
    assert (
        sev(cli.rule_xrobots("a/x", {"x-robots-tag": "googlebot: noindex"}))[0][0]
        == "error"
    )
    assert cli.rule_xrobots("a/x", {"x-robots-tag": "all"}) == []
    assert cli.rule_xrobots("a/x", {}) == []


# ---------------------------------------------------------------- rule 5: robots vs API
API = "https://h.dev/api/v1/stats"


def test_robots_blocks_configured_api():
    f = cli.rule_robots("h.dev", API, "User-agent: *\nDisallow: /api/\n")
    assert sev(f) == [("error", f"robots.txt blocks the API the pages load: {API}")]
    assert "Soft 404" in f[0]["action"]
    assert (
        sev(cli.rule_robots("h.dev", API, "User-agent: Googlebot\nDisallow: /api/\n"))[
            0
        ][0]
        == "error"
    )  # one agent is enough
    assert cli.rule_robots("h.dev", API, fx("robots-open.txt")) == []
    assert cli.rule_robots("h.dev", API, "") == []


def test_robots_heuristic_without_api():
    f = cli.rule_robots(
        "h.dev", None, "User-agent: *\nDisallow: /api/v1/\nDisallow: /x\n"
    )
    assert sev(f) == [("warning", "robots.txt disallows /api/v1/")]
    assert "set api" in f[0]["action"]
    assert cli.rule_robots("h.dev", None, fx("robots-sitemaps.txt")) == []
    assert cli.rule_robots("h.dev", None, "User-agent: *\nDisallow: /apple\n") == []


# ---------------------------------------------------------------- rule 6: API header
def test_api_header():
    assert cli.rule_api_header(API, 200, {"x-robots-tag": "noindex"}) == []
    f = cli.rule_api_header(API, 200, {})
    assert sev(f) == [("warning", "API response has no X-Robots-Tag: noindex")]
    assert sev(cli.rule_api_header(API, 200, {"x-robots-tag": "all"}))[0][0] == "warning"
    assert sev(cli.rule_api_header(API, 503, {})) == [
        ("info", "API returned HTTP 503: header not checked")
    ]
    assert cli.rule_api_header(API, 0, {}) == []


# ---------------------------------------------------------------- rule 7: icons
def test_page_facts_collects_icon_links():
    p = cli.PageFacts("https://a.dev/x/y")
    p.feed(
        '<link rel="icon" href="/f.svg"><link rel="shortcut icon" href="f.ico"><link rel="apple-touch-icon" href="/t.png">'
        '<link rel="icon" href="/f.svg"><link rel="icon" href="data:image/png;base64,AAA">'
    )
    assert p.icons == ["https://a.dev/f.svg", "https://a.dev/x/f.ico"]
    h = cli.PageFacts("https://www.example.com/work")
    h.feed(fx("page.html"))
    assert h.icons == ["https://www.example.com/icon?abc123"]


def test_icons():
    ok, gone, shell = (
        (200, "image/x-icon"),
        (404, "text/html"),
        (200, "text/html; charset=utf-8"),
    )
    assert cli.rule_icons("h", {"https://h/a.png": ok}, None) == []
    assert (
        cli.rule_icons("h", {"https://h/a.png": ok}, gone) == []
    )  # a declared icon works: /favicon.ico is not looked at
    f = cli.rule_icons(
        "h",
        {
            "https://h/a.png": ok,
            "https://h/b.png": gone,
            "https://h/c.png": shell,
            "https://h/d.png": (0, ""),
        },
    )
    assert sev(f) == [
        ("warning", "declared icon does not resolve: https://h/b.png"),
        ("warning", "declared icon does not resolve: https://h/c.png"),
    ]
    assert sev(cli.rule_icons("h", {}, shell)) == [
        ("warning", "no icon: pages declare none and /favicon.ico is missing")
    ]
    assert cli.rule_icons("h", {}, ok) == []


def test_host_findings_fetches_each_declared_icon_once(cfg, monkeypatch):
    cfg("")
    seen = []

    def ff(url):
        seen.append(url)
        return (200, url, {"content-type": "image/png"}, "")

    monkeypatch.setattr(cli, "fetch_full", ff)
    assert (
        cli.host_findings(
            "https://h.dev", ["https://h.dev/a.png", "https://h.dev/b.png"]
        )
        == []
    )
    assert [u for u in seen if "robots" not in u] == [
        "https://h.dev/a.png",
        "https://h.dev/b.png",
    ]
    seen.clear()
    cli.host_findings("https://h.dev", [])
    assert [u for u in seen if "robots" not in u] == ["https://h.dev/favicon.ico"]


# ---------------------------------------------------------------- audit end to end on fixtures
def test_audit_with_fake_network(cfg, monkeypatch):
    cfg('[sites."api.example.com"]\napi = "https://api.example.com/api/stats"\n')
    html = {"content-type": "text/html"}
    shell, hub = fx("shell.html"), fx("page.html")
    fake_net(
        monkeypatch,
        {
            "https://u.dev/": (200, html, shell),
            "https://u.dev/about": (200, html, fx("shell.html")),
            "https://u.dev/gone": (404, html, "nope"),
            "https://u.dev/old": (200, "https://u.dev/new", html, hub),
            "https://u.dev/x": (200, {**html, "x-robots-tag": "noindex"}, hub),
            "https://u.dev/robots.txt": (200, {}, "User-agent: *\nDisallow: /api/\n"),
            "https://u.dev/favicon.svg": (200, {"content-type": "image/svg+xml"}, ""),
            "https://u.dev/favicon-32.png": (404, {"content-type": "text/html"}, ""),
            "https://api.example.com/": (200, html, fx("shell-no-h1.html")),
            "https://api.example.com/robots.txt": (200, {}, fx("robots-open.txt")),
            "https://api.example.com/api/stats": (
                200,
                {"x-robots-tag": "noindex"},
                "{}",
            ),
            "https://api.example.com/favicon.svg": (
                200,
                {"content-type": "image/svg+xml"},
                "",
            ),
            "https://api.example.com/favicon.ico": (
                200,
                {"content-type": "image/x-icon"},
                "",
            ),
        },
    )
    f = cli.audit_findings(
        [
            "https://u.dev/",
            "https://u.dev/about",
            "https://u.dev/gone",
            "https://u.dev/old",
            "https://u.dev/x",
            "https://api.example.com/",
        ]
    )
    got = {(x["where"], x["finding"].split(":")[0]) for x in f}
    assert ("u.dev/gone", "sitemap URL returns HTTP 404") in got
    assert ("u.dev/old", "sitemap URL redirects to https") in got
    assert ("u.dev/x", "X-Robots-Tag noindex in the response") in got
    assert ("u.dev/", "8 words of text in the raw HTML (threshold 50)") in got
    assert ("api.example.com/", "3 words of text in the raw HTML (threshold 50)") in got
    assert ("u.dev", "2 routes share one canonical") in got
    assert ("u.dev", "declared icon does not resolve") in got
    assert not [
        x for x in f if x["where"] == "api.example.com" and "icon" in x["finding"]
    ]
    assert not [x for x in f if "apple-touch" in x["finding"]]
    assert not [
        x
        for x in f
        if x["where"] == "u.dev/gone" and x["finding"] != "sitemap URL returns HTTP 404"
    ]  # HTML rules skipped
    assert not [
        x
        for x in f
        if x["where"].startswith("api.example.com/api") or "API" in x["finding"]
    ]  # honey API is fine
    assert [x["where"] for x in f if "robots.txt" in x["finding"]] == [
        "u.dev"
    ]  # only the no-api heuristic on u.dev


# ---------------------------------------------------------------- fetch_full
def test_fetch_full_http_error_and_failure(cfg, monkeypatch):
    cfg("")

    def raise_404(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 404, "nf", {"Content-Type": "text/html"}, io.BytesIO(b"gone")
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", raise_404)
    assert cli.fetch_full("https://a/x") == (
        404,
        "https://a/x",
        {"content-type": "text/html"},
        "gone",
    )
    assert cli.fetch("https://a/x") == "" and not cli.FAILS

    def boom(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    assert cli.fetch_full("https://a/x") == (0, "https://a/x", {}, "")
    assert len(cli.FAILS) == 1


# ---------------------------------------------------------------- plan_list
def plan(lines, sitemap):
    return cli.plan_list(lines, sitemap)


def test_plan_add_and_position():
    p = plan(
        ["https://a.dev/1", "https://b.dev/1", "https://a.dev/2"],
        ["https://a.dev/1", "https://a.dev/3", "https://b.dev/1", "https://c.dev/1"],
    )
    assert p["add"] == ["https://a.dev/3", "https://c.dev/1"]
    assert p["lines"] == [
        "https://a.dev/1",
        "https://b.dev/1",
        "https://a.dev/2",
        "https://a.dev/3",
        "https://c.dev/1",
    ]  # after the last a.dev line, new host at the end
    assert p["remove"] == [] and p["stale"] == ["https://a.dev/2"]


def test_plan_root_forms_are_equal():
    for have, sm in (
        ("https://x.dev/", "https://x.dev"),
        ("https://x.dev", "https://x.dev/"),
    ):
        p = plan([have], [sm])
        assert p == {"add": [], "remove": [], "stale": [], "lines": [have]}
    p = plan(["https://x.dev/", "https://x.dev"], ["https://x.dev/"])
    assert (
        p["remove"] == [{"line": "https://x.dev", "reason": "duplicate"}]
        and p["add"] == []
    )
    p = plan(["https://a.dev/en"], ["https://a.dev/en/"])
    assert p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]


def test_plan_annotated_line():
    line = "https://a.dev/1 <- from here"
    p = plan([line, "https://a.dev/old"], ["https://a.dev/1"])
    assert p["add"] == [] and p["remove"] == [] and p["stale"] == ["https://a.dev/old"]
    assert p["lines"] == [line, "https://a.dev/old"]


def test_plan_fragment_and_duplicate():
    p = plan(
        ["https://a.dev/1", "https://a.dev/#top", "https://a.dev/1"], ["https://a.dev/1"]
    )
    assert p["remove"] == [
        {"line": "https://a.dev/#top", "reason": "fragment"},
        {"line": "https://a.dev/1", "reason": "duplicate"},
    ]
    assert p["lines"] == ["https://a.dev/1"] and p["add"] == []


def test_plan_slash_variant_both_directions():
    # list has /en, sitemap has /en/: drop the list line, add the sitemap form
    p = plan(
        ["https://a.dev/en", "https://a.dev/z"], ["https://a.dev/en/", "https://a.dev/z"]
    )
    assert p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]
    assert p["lines"] == ["https://a.dev/z", "https://a.dev/en/"]
    # list has /en/, sitemap has /en: same the other way
    p = plan(["https://a.dev/en/"], ["https://a.dev/en"])
    assert p["remove"] == [
        {"line": "https://a.dev/en/", "reason": "slash variant"}
    ] and p["add"] == ["https://a.dev/en"]
    # both forms listed, the sitemap one is kept whichever comes first
    p = plan(["https://a.dev/en", "https://a.dev/en/"], ["https://a.dev/en/"])
    assert (
        p["remove"] == [{"line": "https://a.dev/en", "reason": "slash variant"}]
        and p["add"] == []
    )
    p = plan(["https://a.dev/en/", "https://a.dev/en"], ["https://a.dev/en"])
    assert p["remove"] == [{"line": "https://a.dev/en/", "reason": "slash variant"}]
    # neither form in a sitemap: the first occurrence stays (and is stale)
    p = plan(["https://a.dev/q/", "https://a.dev/q"], [])
    assert p["remove"] == [{"line": "https://a.dev/q", "reason": "slash variant"}] and p[
        "stale"
    ] == ["https://a.dev/q/"]


def test_plan_stale_kept_and_layout_preserved():
    p = plan(
        ["# note", "https://a.dev/on-purpose", "", "https://a.dev/1"],
        ["https://a.dev/1"],
    )
    assert (
        p["stale"] == ["https://a.dev/on-purpose"]
        and p["remove"] == []
        and p["add"] == []
    )
    assert p["lines"] == ["# note", "https://a.dev/on-purpose", "", "https://a.dev/1"]


def test_plan_nothing_to_do():
    p = plan(
        ["https://a.dev/1", "https://a.dev/2"], ["https://a.dev/2", "https://a.dev/1"]
    )
    assert p == {
        "add": [],
        "remove": [],
        "stale": [],
        "lines": ["https://a.dev/1", "https://a.dev/2"],
    }


# ---------------------------------------------------------------- list sync command
def run_sync(monkeypatch, path, sitemap, failed=(), apply=False):
    monkeypatch.setattr(cli, "sitemap_scan", lambda: (sitemap, list(failed)))
    a = argparse.Namespace(
        list=str(path), apply=apply, json=True, cmd="list", sub="sync"
    )
    return cli.cmd_list_sync(a)


def test_list_sync_apply(cfg, monkeypatch, tmp_path, capsys):
    cfg("")
    f = tmp_path / "list.txt"
    old = "https://a.dev/1\nhttps://b.dev/#x\nhttps://a.dev/keep\n"
    f.write_text(old)
    sm = ["https://a.dev/1", "https://a.dev/2"]
    assert run_sync(monkeypatch, f, sm) == 1  # dry run with work to do
    assert f.read_text() == old and not (tmp_path / "list.txt.bak").exists()
    doc = json.loads(capsys.readouterr().out)
    assert (
        doc["command"] == "list sync"
        and doc["add"] == ["https://a.dev/2"]
        and doc["exit"] == 1
    )
    assert run_sync(monkeypatch, f, sm, apply=True) == 0
    assert (tmp_path / "list.txt.bak").read_text() == old
    assert (
        f.read_text() == "https://a.dev/1\nhttps://a.dev/keep\nhttps://a.dev/2\n"
    )  # fragment gone, stale kept, add after the last a.dev line
    capsys.readouterr()
    assert run_sync(monkeypatch, f, sm, apply=True) == 0  # no-op
    assert f.read_text() == "https://a.dev/1\nhttps://a.dev/keep\nhttps://a.dev/2\n"
    assert run_sync(monkeypatch, f, sm) == 0
    assert not list(tmp_path.glob("*.tmp"))


def test_list_sync_failed_sitemap_exits_3_and_writes_nothing(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")
    assert (
        run_sync(monkeypatch, f, [], failed=["https://a.dev/sitemap.xml"], apply=True)
        == 3
    )
    assert (
        f.read_text() == "https://a.dev/1\n" and not (tmp_path / "list.txt.bak").exists()
    )


def test_list_findings(cfg, tmp_path):
    cfg("")
    f = tmp_path / "list.txt"
    f.write_text(
        "https://a.dev/1\nhttps://a.dev/#t\nhttps://a.dev/1\nhttps://a.dev/old\n"
    )
    got = cli.list_findings(f, ["https://a.dev/1", "https://a.dev/2"], [])
    assert [(x["severity"], x["source"]) for x in got] == [("warning", "List")] * 2 + [
        ("info", "List")
    ] * 2
    assert [x["finding"] for x in got] == [
        "1 list lines are fragment URLs",
        "1 list lines are duplicates or slash variants",
        "1 sitemap URLs missing from the Bing list",
        "1 list lines not in any sitemap",
    ]
    assert all("indexwatch list sync" in x["action"] for x in got)
    missing = cli.list_findings(tmp_path / "nope.txt", [], [])
    assert sev(missing) == [("info", "Bing URL list not found")]


def test_bing_status_urls_host_not_in_bing_is_not_exit_3(monkeypatch, tmp_path):
    f = tmp_path / "l.txt"
    f.write_text("https://other.dev/x <- note\n")
    monkeypatch.setattr(cli, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(
        cli,
        "bing",
        lambda m, *a, **k: (
            200,
            {"DailyQuota": 1, "MonthlyQuota": 2} if m == "GetUrlSubmissionQuota" else [],
        ),
    )
    monkeypatch.setattr(cli, "bing_site_of", lambda u, sites: None)
    a = argparse.Namespace(list=str(f), urls=True, json=True, cmd="bing", sub="status")
    assert cli.cmd_bing_status(a) == 0


# ---------------------------------------------------------------- bing_rows and failing reads
def failing_urlopen(monkeypatch, kind):
    def boom(req, timeout=None):
        if kind == "url":
            raise urllib.error.URLError("no route")
        raise urllib.error.HTTPError(
            req.full_url, 400, "bad", {}, io.BytesIO(b"bad request")
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)


@pytest.mark.parametrize("kind", ["url", "http400"])
def test_bing_rows_failure_is_empty_and_recorded(cfg, monkeypatch, kind):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)
    failing_urlopen(monkeypatch, kind)
    assert cli.bing_rows("GetCrawlStats", siteUrl="https://a/") == []
    assert len([x for x in cli.FAILS if x.startswith("Bing GetCrawlStats")]) == 1
    cli.bing_rows("GetCrawlStats", siteUrl="https://a/")
    assert len(set(cli.FAILS)) == 1  # one message, whatever bing() and bing_rows record


def test_bing_rows_only_a_list_is_success(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(cli, "bing", lambda m, **k: (200, [1]))
    assert cli.bing_rows("X") == [1] and not cli.FAILS
    monkeypatch.setattr(cli, "bing", lambda m, **k: (200, []))
    assert cli.bing_ok("X") == ([], True) and not cli.FAILS  # no rows is an answer
    for odd in (None, {}, {"a": 1}, "x"):  # an empty body, null, an object: failures
        cli.FAILS.clear()
        monkeypatch.setattr(cli, "bing", lambda m, odd=odd, **k: (200, odd))
        assert cli.bing_ok("X") == ([], False) and cli.FAILS == [
            "Bing X: unexpected answer"
        ]


def test_bing_findings_survives_failing_bing(cfg, monkeypatch):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)
    monkeypatch.setattr(cli, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(cli, "google_hosts", lambda: [])
    failing_urlopen(monkeypatch, "http400")
    assert cli.bing_findings() == []
    assert cli.finish(argparse.Namespace(json=True, cmd="issues"), {}, None) == 3


# ---------------------------------------------------------------- submit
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
    monkeypatch.setattr(cli, "bing", fb)
    monkeypatch.setattr(cli, "bing_sites", lambda: ["https://a.dev/", "https://b.dev/"])
    monkeypatch.setattr(
        cli,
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


def test_bing_submit_dry_run_makes_no_submit_call(cfg, monkeypatch, capsys):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    assert cli.cmd_submit(sub_args()) == 0
    assert fb.submits() == []
    doc = json.loads(capsys.readouterr().out)
    assert [x["sitemap"] for x in doc["bing"]["sitemaps"]] == [
        "https://a.dev/sitemap.xml",
        "https://b.dev/old.xml",
        "https://b.dev/new.xml",
    ]  # old.xml is stale (2023)


def test_bing_submit_apply_submits_only_planned_once_and_logs(cfg, monkeypatch, capsys):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(cli, "TODAY", cli.datetime.date(2026, 11, 13))
    monkeypatch.setattr(
        cli, "day", lambda s: cli.datetime.date(2026, 11, 10)
    )  # old.xml was crawled 3 days ago: not planned
    assert cli.cmd_submit(sub_args(apply=True)) == 0
    assert [(c[1]["siteUrl"], c[1]["feedUrl"]) for c in fb.submits()] == [
        ("https://a.dev/", "https://a.dev/sitemap.xml"),
        ("https://b.dev/", "https://b.dev/new.xml"),
    ]
    assert all(c[2] == 1 for c in fb.submits())  # a POST is tried once
    cap = capsys.readouterr()
    assert "SubmitFeed https://a.dev/ https://a.dev/sitemap.xml: submitted" in cap.err
    assert "SubmitFeed https://b.dev/ https://b.dev/new.xml: submitted" in cap.err


def test_bing_submit_failed_quota_does_not_crash(cfg, monkeypatch):
    cfg("")
    fb = FakeBing(quota=(400, "nope"))
    submit_setup(monkeypatch, fb)
    a = sub_args(apply=True, urls=True, reserve=5)
    d = cli.plan_bing_submit(a)
    assert [u["skipped"] for u in d["urls"]] == [
        "quota unavailable: URL submissions skipped"
    ] * 2
    assert not [c for c in fb.submits() if c[0] == "SubmitUrlBatch"]
    assert any(x.startswith("Bing GetUrlSubmissionQuota") for x in cli.FAILS)
    cli.show_bing_submit(d)  # renders the reason


def test_bing_status_failed_quota_does_not_crash(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(cli, "bing", lambda m, body=None, **k: (400, "nope"))
    a = argparse.Namespace(json=True, cmd="bing", sub="status", urls=False, list=None)
    assert cli.cmd_bing_status(a) == 3
    assert json.loads(capsys.readouterr().out)["quota"] is None


def test_submit_google_config_problem_fails_before_any_bing_write(cfg, monkeypatch):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(
        cli, "gsc", lambda write=False: cli.die("Google credentials not found")
    )
    a = sub_args(apply=True)
    a.bing_only = False
    with pytest.raises(SystemExit) as e:
        cli.cmd_submit(a)
    assert e.value.code == 2 and fb.calls == []


# ---------------------------------------------------------------- main(): exit codes and the JSON error document
def run_main(monkeypatch, capsys, argv, fn):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    monkeypatch.setattr(cli, "cmd_sites", fn)
    with pytest.raises(SystemExit) as e:
        cli.main()
    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


def test_main_die_json_document(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli, "_KEY", KEY)
    code, out, err = run_main(
        monkeypatch, capsys, ["sites", "--json"], lambda a: cli.die(f"bad {KEY}")
    )
    assert code == 2 and KEY not in err and "bad" in err
    assert json.loads(out) == {"command": "sites", "errors": ["bad ***"], "exit": 2}


def test_main_unexpected_exception_is_3_and_redacted(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli, "_KEY", KEY)

    def boom(a):
        raise TypeError(f"oops {KEY}")

    code, out, err = run_main(monkeypatch, capsys, ["sites", "--json"], boom)
    assert code == 3 and KEY not in err and KEY not in out
    assert (
        json.loads(out)["errors"] == ["TypeError: oops ***"]
        and json.loads(out)["exit"] == 3
    )


def test_main_ctrl_c_and_plain_mode(cfg, monkeypatch, capsys):
    cfg("")

    def stop(a):
        raise KeyboardInterrupt

    code, out, _ = run_main(monkeypatch, capsys, ["sites", "--json"], stop)
    assert code == 130 and json.loads(out)["exit"] == 130
    code, out, err = run_main(monkeypatch, capsys, ["sites"], lambda a: cli.die("nope"))
    assert (code, out, err) == (2, "", "nope\n")  # no JSON without --json


def test_main_bad_config_json(monkeypatch, capsys, tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("bogus = 1\n")
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(f))
    code, out, _ = run_main(monkeypatch, capsys, ["sites", "--json"], lambda a: 0)
    assert code == 2 and json.loads(out)["exit"] == 2


def test_google_hosts_without_credentials_or_a_property_list_does_not_die(
    cfg, monkeypatch, capsys
):
    cfg("")
    monkeypatch.setattr(
        cli, "gsc", lambda write=False: cli.die("Google credentials not found")
    )
    assert cli.google_hosts() == []
    assert "credentials" in capsys.readouterr().err
    monkeypatch.setattr(
        cli,
        "gsc",
        lambda write=False: type(
            "S",
            (),
            {"sites": lambda self: type("M", (), {"list": lambda self, **k: None})()},
        )(),
    )  # the property list cannot be read: recorded, not fatal
    assert cli.google_hosts() == []
    assert any("sites.list" in x for x in cli.FAILS)


# ---------------------------------------------------------------- sitemap parsing, fetch_full
def test_parse_sitemap_pretty_printed_and_entities():
    xml = "<urlset><url>\n  <loc>\n    https://a.dev/x?a=1&amp;b=2\n  </loc>\n  <lastmod> 2026-01-02 </lastmod>\n</url></urlset>"
    assert cli.parse_sitemap(xml) == [("https://a.dev/x?a=1&b=2", "2026-01-02")]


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


def test_fetch_full_non_ascii_url_is_percent_encoded(cfg, monkeypatch):
    cfg("")
    seen = []

    def ok(req, timeout=None):
        seen.append(req.full_url)
        return FakeResp(req.full_url)

    monkeypatch.setattr(cli.urllib.request, "urlopen", ok)
    st, final, _, _ = cli.fetch_full(
        "https://a.dev/za\u017c\u00f3\u0142\u0107?q=a%20b&x=1#f"
    )
    assert st == 200 and seen == [
        "https://a.dev/za%C5%BC%C3%B3%C5%82%C4%87?q=a%20b&x=1#f"
    ]


def test_fetch_full_schemeless_url_is_a_failure_not_a_crash(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not be called")
    )
    assert cli.fetch_full("a.dev/x") == (0, "a.dev/x", {}, "")
    assert len(cli.FAILS) == 1 and cli.FAILS[0].startswith("fetch a.dev/x")


def test_fetch_full_joins_repeated_headers(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda req, timeout=None: FakeResp(
            req.full_url, [("X-Robots-Tag", "all"), ("x-robots-tag", "noindex")]
        ),
    )
    _, _, hd, _ = cli.fetch_full("https://a.dev/")
    assert hd["x-robots-tag"] == "all, noindex"
    assert sev(cli.rule_xrobots("a", hd))[0][0] == "error"


def test_user_agents(cfg, monkeypatch):
    seen = []

    def ok(req, timeout=None):
        seen.append(req.get_header("User-agent"))
        return FakeResp(req.full_url, body=b"{}")

    monkeypatch.setattr(cli.urllib.request, "urlopen", ok)
    monkeypatch.setenv("BING_API_KEY", KEY)
    cfg("")
    cli.fetch_full("https://a.dev/")
    cli.bing("GetUserSites")
    assert seen == [
        f"Mozilla/5.0 (compatible; indexwatch/{cli.__version__}; +https://pypi.org/project/indexwatch/)",
        f"indexwatch/{cli.__version__}",
    ]
    cfg('user_agent = "mine/1"\n')
    cli.fetch_full("https://a.dev/")
    assert seen[-1] == "mine/1"


def test_fetch_full_host_is_skipped_after_three_network_failures(cfg, monkeypatch):
    cfg("")
    calls = []

    def boom(req, timeout=None):
        calls.append(req.full_url)
        raise urllib.error.URLError("down")

    monkeypatch.setattr(cli.urllib.request, "urlopen", boom)
    for n in range(3):
        assert cli.fetch_full(f"https://dead.dev/{n}")[0] == 0
    assert (
        len(calls) == 6 and len(cli.FAILS) == 3
    )  # tries=2 each; one failure never wrote the host off
    for n in range(2):
        assert cli.fetch_full(f"https://dead.dev/s{n}") == (
            0,
            f"https://dead.dev/s{n}",
            {},
            "",
        )
    assert len(calls) == 6
    assert cli.FAILS[3:] == [
        "dead.dev: 2 requests skipped after repeated network failures"
    ]
    assert cli.sitemap_urls("https://dead.dev/s.xml") == []
    assert cli.FAILS[3:] == [
        "dead.dev: 3 requests skipped after repeated network failures"
    ]  # one entry per host, no "HTTP 0"
    cli.fetch_full("https://alive.dev/")
    assert len(calls) == 8  # other hosts are still tried


def test_fetch_full_valueerror_from_urlopen_is_a_failure(cfg, monkeypatch):
    cfg("")

    def bad(req, timeout=None):
        raise ValueError("odd")

    monkeypatch.setattr(cli.urllib.request, "urlopen", bad)
    assert cli.fetch_full("https://a.dev/x") == (0, "https://a.dev/x", {}, "")
    assert cli.FAILS == ["fetch a.dev/x: ValueError: odd"] and not cli.DEAD


def test_fetch_full_encoded_url_is_not_a_redirect(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda req, timeout=None: FakeResp(req.full_url)
    )
    for u in (
        "https://a.dev/za\u017c\u00f3\u0142\u0107",
        "https://a.dev/a b|c",
        "https://a.dev/p?q=a|b",
    ):
        st, final, _, _ = cli.fetch_full(u)
        assert (st, final) == (200, u)
        assert cli.rule_status("w", u, st, final) == []
    seen = []
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda req, timeout=None: (
            seen.append(req.full_url) or FakeResp("https://a.dev/other")
        ),
    )
    assert (
        cli.fetch_full("https://a.dev/a b")[1] == "https://a.dev/other"
    )  # a real redirect is still reported
    assert seen == ["https://a.dev/a%20b"]


def test_sitemap_urls_non_200_is_recorded(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/s.xml": (404, {}, "nope"),
            "https://a.dev/t.xml": (200, {}, "<url><loc>https://a.dev/</loc></url>"),
        },
    )
    assert cli.sitemap_urls("https://a.dev/s.xml") == [] and cli.FAILS == [
        "sitemap https://a.dev/s.xml: HTTP 404"
    ]
    assert cli.sitemap_urls("https://a.dev/t.xml") == [("https://a.dev/", "")]


# ---------------------------------------------------------------- list sync: symlink and missing newline
def test_list_sync_apply_through_symlink_keeps_link_and_mode(cfg, monkeypatch, tmp_path):
    cfg("")
    target = tmp_path / "real.txt"
    target.write_text("https://a.dev/1")  # no trailing newline
    os.chmod(target, 0o640)
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    assert (
        run_sync(monkeypatch, link, ["https://a.dev/1", "https://a.dev/2"], apply=True)
        == 0
    )
    assert link.is_symlink()
    assert target.read_text() == "https://a.dev/1\nhttps://a.dev/2\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert (tmp_path / "real.txt.bak").read_text() == "https://a.dev/1"


def test_read_list_missing_exits_2(cfg, tmp_path, capsys):
    cfg("")
    with pytest.raises(SystemExit) as e:
        cli.read_list(tmp_path / "nope.txt")
    assert e.value.code == 2 and "nope.txt" in capsys.readouterr().err


# ---------------------------------------------------------------- audit details
def test_audit_relative_canonical_first_title_no_body_none_robots(cfg, monkeypatch):
    cfg("")
    page = (
        "<html lang=en><head><title>First</title><meta name=robots content='none'><link rel=canonical href='/p'></head>"
        "<svg><title>icon</title></svg> one two three four five"
    )
    p = cli.PageFacts()
    p.feed(page)
    assert (
        p.title == "First" and p.noindex and p.words == 5
    )  # the svg title is not text of the page
    fake_net(
        monkeypatch, {"https://a.dev/p": (200, {"content-type": "text/html"}, page)}
    )
    f = cli.audit_findings(["https://a.dev/p"])
    got = [x["finding"] for x in f]
    assert "meta robots noindex" in got
    assert not any(
        "canonical points elsewhere" in x for x in got
    )  # /p resolves to the page itself
    assert "title is 5 characters" in got


def test_none_in_x_robots_header():
    assert sev(cli.rule_xrobots("w", {"x-robots-tag": "none"}))[0][0] == "error"
    assert cli.rule_xrobots("w", {"x-robots-tag": "nonexistent"}) == []


# ---------------------------------------------------------------- B: description length
def audit_page(cfg, monkeypatch, desc):
    cfg("")
    page = (
        f'<html lang=en><head><title>{"t" * 55}</title><meta name=description content="{desc}"><meta name=viewport content=x>'
        '<link rel=canonical href="https://a.dev/p"><link rel=icon href="/i.png"></head><body><h1>h</h1>'
        + "word " * 60
        + "</body></html>"
    )
    fake_net(
        monkeypatch,
        {
            "https://a.dev/p": (200, {"content-type": "text/html"}, page),
            "https://a.dev/i.png": (200, {"content-type": "image/png"}, ""),
        },
    )
    return [
        x
        for x in cli.audit_findings(["https://a.dev/p"])
        if "description" in x["finding"]
    ]


def test_description_length_rule(cfg, monkeypatch):
    assert sev(audit_page(cfg, monkeypatch, "d" * 161)) == [
        ("warning", "description is 161 characters (over 160)")
    ]
    assert sev(audit_page(cfg, monkeypatch, "d" * 100)) == [
        ("info", "description is 100 characters (Bing suggests 150-160)")
    ]
    assert (
        audit_page(cfg, monkeypatch, "d" * 150) == []
        and audit_page(cfg, monkeypatch, "d" * 160) == []
    )


# ---------------------------------------------------------------- D: Bing crawl stats
def crow(ms, **kw):
    return {"Date": f"/Date({ms})/", **dict.fromkeys(cli.CRAWL_FIELDS, 0), **kw}


DAY = 86400000
T0 = 1_763_000_000_000


def test_subtract_children():
    parent = [crow(T0, Code4xx=5, CrawlErrors=3), crow(T0 + DAY, Code4xx=1)]
    kids = [
        crow(T0, Code4xx=2, CrawlErrors=1),
        crow(T0, Code4xx=1),
        crow(T0 + DAY, Code4xx=4),
    ]
    got = cli.subtract_children(parent, kids)
    assert [(r["Code4xx"], r["CrawlErrors"]) for r in got] == [
        (2, 2),
        (0, 0),
    ]  # floored at 0
    assert parent[0]["Code4xx"] == 5  # input untouched
    assert cli.subtract_children(parent, []) == parent


def bing_setup(monkeypatch, stats):
    monkeypatch.setattr(cli, "bing_sites", lambda: list(stats))
    monkeypatch.setattr(cli, "google_hosts", lambda: [])
    monkeypatch.setattr(
        cli,
        "bing_ok",
        lambda m, **k: (stats[k["siteUrl"]] if m == "GetCrawlStats" else [], True),
    )


def test_bing_findings_parent_is_own_and_wording(cfg, monkeypatch):
    cfg("")
    hub, kid = "https://a.dev/", "https://docs.a.dev/"
    bing_setup(
        monkeypatch,
        {
            hub: [crow(T0, Code4xx=3, CrawlErrors=3), crow(T0 + DAY, Code4xx=3)],
            kid: [
                crow(T0, Code4xx=3, CrawlErrors=2),
                crow(T0 + DAY, Code4xx=1, CrawlErrors=5),
            ],
        },
    )
    got = {(x["where"], x["finding"]): x["severity"] for x in cli.bing_findings()}
    own = " (own: subdomain rows subtracted)"
    assert (
        "a.dev/",
        "1 crawl errors in the last 14 days of data, latest 2025-11-13 (data runs to 2025-11-14)"
        + own,
    ) in got
    assert got[("a.dev/", "2 URLs return 4xx" + own)] == "error"
    assert (
        "docs.a.dev/",
        "7 crawl errors in the last 14 days of data, latest 2025-11-14 (data runs to 2025-11-14)",
    ) in got
    assert got[("docs.a.dev/", "1 URLs return 4xx")] == "error"


def test_bing_findings_error_severity_by_age(cfg, monkeypatch):
    cfg("")
    s = "https://a.dev/"
    bing_setup(
        monkeypatch,
        {s: [crow(T0, CrawlErrors=1), crow(T0 + 2 * DAY), crow(T0 + 3 * DAY)]},
    )  # latest error 3 days before the newest row
    assert [
        x["severity"] for x in cli.bing_findings() if "crawl errors" in x["finding"]
    ] == ["info"]
    bing_setup(
        monkeypatch, {s: [crow(T0, CrawlErrors=1), crow(T0 + DAY), crow(T0 + 2 * DAY)]}
    )
    assert [
        x["severity"] for x in cli.bing_findings() if "crawl errors" in x["finding"]
    ] == ["warning"]


def test_bing_status_prints_parent_note(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(cli, "bing", lambda m, body=None, **k: (200, []))
    a = argparse.Namespace(json=False, cmd="bing", sub="status", urls=False, list=None)
    cli.cmd_bing_status(a)
    assert "a parent site's row includes its subdomains" in capsys.readouterr().out


# ---------------------------------------------------------------- H: sitemap_scan records failures
def test_sitemap_scan_records_failed_sitemap_in_fails(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli, "all_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(cli, "sitemaps_of", lambda s: ["https://a.dev/s.xml"])
    fake_net(monkeypatch, {})
    assert cli.sitemap_scan() == ([], ["https://a.dev/s.xml"])
    cli.sitemap_scan()
    assert cli.FAILS == ["sitemap https://a.dev/s.xml: HTTP 404"]


def test_list_sync_failed_sitemap_with_plan_writes_nothing(
    cfg, monkeypatch, tmp_path, capsys
):
    cfg("")
    monkeypatch.setattr(cli, "all_sites", lambda: ["https://a.dev/", "https://b.dev/"])
    monkeypatch.setattr(cli, "sitemaps_of", lambda s: [s + "s.xml"])
    fake_net(
        monkeypatch,
        {"https://a.dev/s.xml": (200, {}, "<url><loc>https://a.dev/2</loc></url>")},
    )  # b.dev answers 404
    f = tmp_path / "list.txt"
    f.write_text("https://a.dev/1\n")
    a = argparse.Namespace(list=str(f), apply=True, json=True, cmd="list", sub="sync")
    assert cli.cmd_list_sync(a) == 3
    doc = json.loads(capsys.readouterr().out)
    assert doc["add"] == ["https://a.dev/2"] and doc["written"] is False
    assert doc["errors"] == ["sitemap https://b.dev/s.xml: HTTP 404"]
    assert (
        f.read_text() == "https://a.dev/1\n" and not (tmp_path / "list.txt.bak").exists()
    )


# ---------------------------------------------------------------- I, N
def test_help_says_3_beats_1():
    assert "3 takes precedence over 1" in cli.EPILOG


def test_stderr_console_does_not_wrap():
    assert cli.err.soft_wrap is True


# ---------------------------------------------------------------- J: robots directives
@pytest.mark.parametrize(
    "content,hit",
    [
        ("noindex", True),
        ("NONE", True),
        ("noindex, nofollow", True),
        ("nofollow,none", True),
        ("googlebot: noindex", True),
        ("bingbot:none", True),
        ("max-image-preview:none", False),
        ("index, max-image-preview:none, max-snippet:-1", False),
        ("nonexistent", False),
        ("noindexing", False),
        ("all", False),
        ("unavailable_after: 25 Jun 2030 15:00:00 PST", False),
        ("", False),
    ],
)
def test_noindex_directive(content, hit):
    assert cli.noindex(content) is hit
    assert (sev(cli.rule_xrobots("w", {"x-robots-tag": content})) != []) is hit
    p = cli.PageFacts()
    p.feed(f'<meta name="robots" content="{content}">')
    assert p.noindex is hit
    assert (
        sev(cli.rule_api_header("https://a/api", 200, {"x-robots-tag": content})) == []
    ) is hit


# ---------------------------------------------------------------- K: read_list
def test_read_list_splits_note_and_skips_comments(cfg, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text(
        "# a comment\nhttps://a.dev/1 <- note\n\n   \n  # indented http://x\nhttp://a.dev/2\nftp://x\n"
    )
    assert cli.read_list(f) == ["https://a.dev/1", "http://a.dev/2"]


def test_direct_children():
    sites = [
        "https://a.dev/",
        "https://docs.a.dev/",
        "https://app.a.dev/",
        "https://docs.app.a.dev/",
        "https://b.dev/",
    ]
    assert cli.direct_children("https://a.dev/", sites) == [
        "https://docs.a.dev/",
        "https://app.a.dev/",
    ]  # not docs.app: app's row has it
    assert cli.direct_children("https://app.a.dev/", sites) == [
        "https://docs.app.a.dev/"
    ]
    assert cli.direct_children("https://b.dev/", sites) == []


# ---------------------------------------------------------------- stage 2a
HTML = {"content-type": "text/html"}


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
            raise urllib.error.HTTPError(
                req.full_url, st, "x", http.client.HTTPMessage(), io.BytesIO(body)
            )
        return FakeResp(req.full_url, hd, body, st)

    monkeypatch.setattr(cli.urllib.request, "urlopen", uo)
    return seen


def test_every_finding_has_a_code():
    used = set(
        re.findall(
            r'fnd\(\s*"([a-z-]+)"', Path(cli.__file__).read_text(encoding="utf-8")
        )
    )
    assert used <= set(cli.CODES)
    assert all(re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", c) for c in cli.CODES)


# ---- 1. sitemaps
def idx(*locs):
    return (
        "<sitemapindex>"
        + "".join(f"<sitemap><loc>{x}</loc></sitemap>" for x in locs)
        + "</sitemapindex>"
    )


def urlset(*locs):
    return "<urlset>" + "".join(f"<url><loc>{x}</loc></url>" for x in locs) + "</urlset>"


def test_sitemap_index_is_followed_and_failed_child_recorded(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/i.xml": (
                200,
                {},
                idx(
                    "https://a.dev/1.xml",
                    "https://a.dev/2.xml",
                    "https://a.dev/gone.xml",
                ),
            ),
            "https://a.dev/1.xml": (200, {}, urlset("https://a.dev/a")),
            "https://a.dev/2.xml": (200, {}, urlset("https://a.dev/b")),
        },
    )
    failed = []
    assert cli.sitemap_urls("https://a.dev/i.xml", failed) == [
        ("https://a.dev/a", ""),
        ("https://a.dev/b", ""),
    ]
    assert failed == ["https://a.dev/gone.xml"]
    assert cli.FAILS == ["sitemap https://a.dev/gone.xml: HTTP 404"]


def test_sitemap_index_depth_and_child_cap(cfg, monkeypatch):
    cfg("")
    t = {
        "https://a.dev/i0": (200, {}, idx("https://a.dev/i1")),
        "https://a.dev/i1": (200, {}, idx("https://a.dev/i2")),
        "https://a.dev/i2": (200, {}, idx("https://a.dev/i3")),
        "https://a.dev/i3": (200, {}, urlset("https://a.dev/deep")),
        "https://a.dev/big": (
            200,
            {},
            idx(*[f"https://a.dev/c{n}" for n in range(250)]),
        ),
    }
    t.update(
        {
            f"https://a.dev/c{n}": (200, {}, urlset(f"https://a.dev/p{n}"))
            for n in range(250)
        }
    )
    fetched = []
    fake_net(monkeypatch, t)
    real = cli.fetch_full
    monkeypatch.setattr(
        cli, "fetch_full", lambda u, **k: fetched.append(u) or real(u, **k)
    )
    assert cli.sitemap_urls("https://a.dev/i0") == []  # i3 is three levels down
    assert "https://a.dev/i3" not in fetched
    fetched.clear()
    assert len(cli.sitemap_urls("https://a.dev/big")) == 200
    assert len(fetched) == 201


def test_gzip_sitemap_by_magic_bytes_and_size_cap(cfg, monkeypatch):
    cfg("")
    serve(
        monkeypatch,
        {
            "https://a.dev/s.xml": gzip.compress(
                urlset("https://a.dev/z").encode()
            ),  # plain URL, gzip body
            "https://a.dev/big.xml.gz": gzip.compress(
                b"<urlset>" + b" " * 2_000_000 + b"</urlset>"
            ),
        },
    )
    assert cli.sitemap_urls("https://a.dev/s.xml") == [("https://a.dev/z", "")]
    monkeypatch.setattr(cli, "SITEMAP_MAX", 1_000_000)
    assert cli.sitemap_urls("https://a.dev/big.xml.gz") == []
    assert any("decompressed size" in x for x in cli.FAILS)


def test_sitemap_without_urls_is_a_failure(cfg, monkeypatch):
    cfg("")
    fake_net(monkeypatch, {"https://a.dev/s.xml": (200, {}, "<urlset></urlset>")})
    failed = []
    assert cli.sitemap_urls("https://a.dev/s.xml", failed) == [] and failed == [
        "https://a.dev/s.xml"
    ]
    assert cli.FAILS == ["sitemap https://a.dev/s.xml: sitemap has no URLs"]


def test_sitemap_drops_non_http_locs(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/s.xml": (
                200,
                {},
                urlset(
                    "file:///etc/passwd",
                    "javascript:x",
                    "ftp://a/x",
                    "https://a.dev/ok",
                    "HTTP://a.dev/up",
                ),
            )
        },
    )
    assert [u for u, _ in cli.sitemap_urls("https://a.dev/s.xml")] == [
        "https://a.dev/ok",
        "HTTP://a.dev/up",
    ]


# ---- 2. schemes
def test_fetch_full_refuses_other_schemes(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not open")
    )
    for u in ("file:///etc/passwd", "ftp://a.dev/x", "FILE:///x"):
        assert cli.fetch_full(u) == (0, u, {}, "")
    assert len(cli.FAILS) == 3 and "only http and https" in cli.FAILS[0]


def test_bing_submit_urls_ignores_impossible_lastmod(cfg, monkeypatch):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(
        cli, "sitemap_urls", lambda sm: [("https://a.dev/x", "2024-02-30")]
    )
    monkeypatch.setattr(
        cli,
        "url_info",
        lambda site, u: (
            200,
            {
                "LastCrawledDate": "/Date(1700000000000)/",
                "DiscoveryDate": "/Date(1600000000000)/",
            },
        ),
    )
    monkeypatch.setattr(cli, "TODAY", cli.datetime.date(2023, 11, 15))
    d = cli.plan_bing_submit(sub_args(urls=True, reserve=5))
    assert d["urls"][0]["candidates"] == []


# ---- 4. non-HTML pages, size, charset
def audit_one(cfg, monkeypatch, headers, body, url="https://a.dev/p"):
    cfg("")
    serve(
        monkeypatch,
        {
            url: (200, body, headers),
            "https://a.dev/robots.txt": b"",
            "https://a.dev/favicon.ico": (200, b"", {"Content-Type": "image/x-icon"}),
        },
    )
    return cli.audit_findings([url])


def test_pdf_in_sitemap_gets_no_html_findings(cfg, monkeypatch):
    assert (
        audit_one(
            cfg, monkeypatch, {"Content-Type": "application/pdf"}, b"%PDF-1.4 not html"
        )
        == []
    )
    codes = {
        x["code"]
        for x in audit_one(
            cfg, monkeypatch, {"Content-Type": "text/html; charset=utf-8"}, b"<p>x</p>"
        )
    }
    assert "title-missing" in codes
    assert "title-missing" in {
        x["code"]
        for x in audit_one(
            cfg, monkeypatch, {"Content-Type": "application/xhtml+xml"}, b"<p>x</p>"
        )
    }


def test_fetch_full_reads_at_most_limit_and_uses_header_charset(cfg, monkeypatch):
    cfg("")
    serve(
        monkeypatch,
        {
            "https://a.dev/big": (200, b"a" * 6_000_000, HTML),
            "https://a.dev/l1": (
                200,
                "za\u017c\u00f3\u0142\u0107".encode("iso-8859-2"),
                {"Content-Type": "text/html; charset=ISO-8859-2"},
            ),
            "https://a.dev/bad": (
                200,
                b"ok \xff\xfe",
                {"Content-Type": "text/html; charset=nonsense"},
            ),
        },
    )
    assert len(cli.fetch_full("https://a.dev/big")[3]) == cli.PAGE_MAX
    assert cli.fetch_full("https://a.dev/l1")[3] == "za\u017c\u00f3\u0142\u0107"
    assert cli.fetch_full("https://a.dev/bad")[3] == "ok \ufffd\ufffd"


# ---- 5. data: icons
def test_data_icon_counts_as_declared(cfg, monkeypatch):
    cfg("")
    page = '<html><head><link rel="icon" href="data:image/png;base64,AAA"></head><body>x</body></html>'
    p = cli.PageFacts("https://a.dev/p")
    p.feed(page)
    assert p.icons == [] and p.icon_inline
    seen = serve(
        monkeypatch,
        {"https://a.dev/p": (200, page.encode(), HTML), "https://a.dev/robots.txt": b""},
    )
    f = cli.audit_findings(["https://a.dev/p"])
    assert "icon-none" not in {x["code"] for x in f}
    assert not [u for u in seen if "favicon" in u or u.startswith("data:")]


# ---- 6. empty description
@pytest.mark.parametrize("desc", ["", "   "])
def test_blank_description_is_missing(cfg, monkeypatch, desc):
    f = audit_page(cfg, monkeypatch, desc)
    assert (
        sev(f) == [("error", "no meta description")]
        and f[0]["code"] == "description-missing"
    )


# ---- 7. words without spaces
def test_cjk_and_thai_words():
    assert cli.count_words("hello world") == 2
    assert cli.count_words("\u3053\u3093\u306b\u3061\u306f") == 5
    assert cli.count_words("\u4f60\u597d\u4e16\u754c abc def") == 6
    assert cli.count_words("\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35") == 6
    p = cli.PageFacts()
    p.feed("<body><p>" + "\u4e2d" * 60 + "</p></body>")
    assert p.words == 60 and cli.rule_thin("w", p.words, 50) == []


# ---- 8. 429 and 5xx pages
@pytest.mark.parametrize("status", [429, 500, 503])
def test_page_that_stays_429_or_5xx_is_incomplete_not_a_finding(
    cfg, monkeypatch, status
):
    cfg("")
    serve(
        monkeypatch,
        {
            "https://a.dev/p": (status, b"busy"),
            "https://a.dev/robots.txt": b"",
            "https://a.dev/favicon.ico": (200, b"", {"Content-Type": "image/x-icon"}),
        },
    )
    assert cli.audit_findings(["https://a.dev/p"]) == []
    assert cli.FAILS and "fetch a.dev/p" in cli.FAILS[0]


def test_icon_miss_is_only_4xx_or_html_200():
    for st in (0, 429, 500, 503):
        assert cli.rule_icons("h", {"https://h/a.png": (st, "")}, None) == []
        assert cli.rule_icons("h", {}, (st, "")) == []
    assert len(cli.rule_icons("h", {"https://h/a.png": (410, "")}, None)) == 1
    assert len(cli.rule_icons("h", {}, (200, "text/html"))) == 1


# ---- 9. Google quota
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
    monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    return calls


OK_INSPECT = {"inspectionResult": {"indexStatusResult": {"verdict": "PASS"}}}


@pytest.mark.parametrize(
    "err",
    [
        GErr(429),
        GErr(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'),
        GErr(403, b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'),
    ],
)
def test_inspect_stops_when_quota_is_spent(cfg, monkeypatch, err):
    cfg("")
    calls = fake_gsc(monkeypatch, [OK_INSPECT, err])
    rows = cli.inspect_urls(
        ["https://a.dev/1", "https://a.dev/2", "https://a.dev/3", "https://a.dev/4"],
        "sc-domain:a.dev",
    )
    assert calls == [
        "https://a.dev/1",
        "https://a.dev/2",
    ]  # no retry of the quota answer, nothing after it
    assert [r["verdict"] for r in rows] == ["PASS", "SKIPPED", "SKIPPED", "SKIPPED"]
    assert {r["coverageState"] for r in rows[1:]} == {"quota spent"}


def test_inspect_other_errors_are_not_quota(cfg, monkeypatch):
    cfg("")
    calls = fake_gsc(
        monkeypatch,
        [
            GErr(
                403, b'{"error":{"message":"User does not have sufficient permission"}}'
            ),
            OK_INSPECT,
        ],
    )
    rows = cli.inspect_urls(["https://a.dev/1", "https://a.dev/2"], "sc-domain:a.dev")
    assert [r["verdict"] for r in rows] == ["ERROR", "PASS"] and len(calls) == 2
    assert not cli.quota_spent(GErr(500)) and not cli.quota_spent(ValueError("quota"))


# ---- 10. unverified Bing sites
def test_bing_sites_leaves_out_unverified(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        cli,
        "bing",
        lambda m, **k: (
            200,
            [
                {"Url": "https://a.dev/", "IsVerified": True},
                {"Url": "https://b.dev/", "IsVerified": False},
            ],
        ),
    )
    assert cli.bing_sites() == ["https://a.dev/"]


def test_declared_sitemap_that_404s_is_still_a_failure(cfg, monkeypatch):
    cfg("")
    serve(monkeypatch, {"https://a.dev/robots.txt": b"Sitemap: https://a.dev/s.xml\n"})
    monkeypatch.setattr(cli, "all_sites", lambda: ["https://a.dev/"])
    assert cli.sitemap_scan() == ([], ["https://a.dev/s.xml"])


# ---- 12. encodings
def test_bom_in_list_and_env_file(cfg, tmp_path, monkeypatch):
    f = tmp_path / "l.txt"
    f.write_bytes(b"\xef\xbb\xbfhttps://a.dev/1\nhttps://a.dev/2\n")
    cfg("")
    assert cli.read_list(f) == ["https://a.dev/1", "https://a.dev/2"]
    e = tmp_path / "e.env"
    e.write_bytes(b"\xef\xbb\xbfBING_API_KEY=abc\n")
    cfg(f'env_file = "{e}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert cli.bing_key() == "abc"


def test_list_sync_writes_utf8(cfg, monkeypatch, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("https://a.dev/1 \u017c\n", encoding="utf-8")
    named = []
    for name in ("read_text", "write_text"):
        real = getattr(Path, name)
        monkeypatch.setattr(
            Path,
            name,
            lambda self, *a, _r=real, **k: (
                named.append(k.get("encoding")) or _r(self, *a, **k)
            ),
        )
    assert (
        run_sync(
            monkeypatch, f, ["https://a.dev/1", "https://a.dev/z\u017c"], apply=True
        )
        == 0
    )
    assert f.read_bytes() == "https://a.dev/1 \u017c\nhttps://a.dev/z\u017c\n".encode()
    assert named == [
        "utf-8-sig",
        "utf-8",
    ]  # every text read and write names its encoding


def test_main_survives_a_console_that_cannot_encode(cfg, monkeypatch):
    cfg("")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    monkeypatch.setattr(sys, "argv", ["indexwatch", "sites"])
    monkeypatch.setattr(cli, "cmd_sites", lambda a: print("caf\u00e9 \u4e2d"))
    with pytest.raises(SystemExit) as e:
        cli.main()
    sys.stdout.flush()
    assert e.value.code == 0 and raw.getvalue() == b"caf? ?\n"


# ---- 13. small ones
def test_googlebot_meta_and_canonical_case():
    p = cli.PageFacts()
    p.feed('<meta name="googlebot" content="noindex"><link rel="Canonical" href="/x">')
    assert p.noindex and p.canonical == "/x"
    q = cli.PageFacts()
    q.feed('<meta name="googlebot" content="all"><link rel="CANONICAL" href="/y">')
    assert not q.noindex and q.canonical == "/y"


def test_site_matches_by_host_not_prefix():
    sites = ["https://x.dev/", "https://x.dev.evil.com/"]
    assert (
        cli.bing_site_of("https://x.dev.evil.com/a", sites) == "https://x.dev.evil.com/"
    )
    assert cli.bing_site_of("https://x.dev/a", sites) == "https://x.dev/"
    assert cli.bing_site_of("https://x.dev", ["https://x.dev/"]) == "https://x.dev/"
    assert cli.bing_site_of("https://x.dev.evil.com/a", ["https://x.dev"]) is None
    assert cli.bing_site_of("https://x.dev/blogger", ["https://x.dev/blog/"]) is None
    assert not cli.same_site("https://x.dev/", "http://x.dev/a")


def test_plan_list_and_read_list_agree_on_urls(cfg, tmp_path):
    cfg("")
    f = tmp_path / "l.txt"
    f.write_text("httpfoo\nhttps://a.dev/1\nhttp-note x\n")
    assert cli.read_list(f) == ["https://a.dev/1"]
    p = plan(["httpfoo", "http-note x", "https://a.dev/1"], ["https://a.dev/1"])
    assert (
        p["remove"] == []
        and p["stale"] == []
        and p["lines"][:2] == ["httpfoo", "http-note x"]
    )


@pytest.mark.parametrize(
    "line,key",
    [
        ("export BING_API_KEY=abc", "abc"),
        ("BING_API_KEY=abc  # my key", "abc"),
        ('export BING_API_KEY="a#b" # c', "a#b"),
        ("  BING_API_KEY='abc'", "abc"),
    ],
)
def test_env_file_export_and_comments(cfg, monkeypatch, tmp_path, line, key):
    e = tmp_path / "e.env"
    e.write_text(f"# c\n{line}\n")
    cfg(f'env_file = "{e}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    assert cli.bing_key() == key


def test_usage_error_with_json_prints_the_error_document(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["indexwatch", "bing", "nosuch", "--json"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    cap = capsys.readouterr()
    doc = json.loads(cap.out)
    assert (
        e.value.code == 2
        and doc["exit"] == 2
        and doc["command"] == "bing"
        and doc["errors"]
    )
    monkeypatch.setattr(sys, "argv", ["indexwatch", "bing", "nosuch"])
    with pytest.raises(SystemExit):
        cli.main()
    assert capsys.readouterr().out == ""


def test_fixture_clears_the_loaded_key():
    assert cli._KEY == ""
    cli._KEY = "leaks?"  # the next test must see "" again


def test_fixture_cleared_the_key_again():
    assert cli._KEY == ""


# ---------------------------------------------------------------- stage 2b: one engine, or none
def run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["indexwatch", *argv])
    with pytest.raises(SystemExit) as e:
        cli.main()
    cap = capsys.readouterr()
    return e.value.code, cap.out, cap.err


def test_bing_connected_from_env_or_file_and_never_dies(
    bare_env, monkeypatch, tmp_path, capsys
):
    assert cli.bing_connected() is False
    monkeypatch.setenv("BING_API_KEY", "x")
    assert cli.bing_connected() is True
    monkeypatch.delenv("BING_API_KEY")
    (tmp_path / "none").mkdir()
    (tmp_path / "none" / ".env").write_text("BING_API_KEY=abc\n")
    assert cli.bing_connected() is True
    (tmp_path / "none" / ".env").unlink()
    (tmp_path / "none" / ".env").mkdir()  # unreadable as a file
    assert cli.bing_connected() is False
    assert capsys.readouterr().err == ""


def fake_google_libs(monkeypatch):
    for name in (
        "google",
        "google.oauth2",
        "google.oauth2.service_account",
        "googleapiclient",
        "googleapiclient.discovery",
    ):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))


def test_google_connected_needs_a_file_and_the_libraries(
    bare_env, monkeypatch, tmp_path, capsys
):
    fake_google_libs(monkeypatch)
    assert cli.google_connected() is False  # no credentials file
    creds = tmp_path / "c.json"
    creds.write_text("{}")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    assert cli.google_connected() is True
    monkeypatch.setitem(sys.modules, "googleapiclient.discovery", None)  # not installed
    assert cli.google_connected() is False
    monkeypatch.undo()
    assert capsys.readouterr().err == ""


def test_google_connected_from_config_credentials(bare_env, cfg, monkeypatch, tmp_path):
    fake_google_libs(monkeypatch)
    creds = tmp_path / "cfg-creds.json"
    creds.write_text("{}")
    cfg(f'credentials = "{creds}"\n')
    assert cli.google_connected() is True


def test_all_sites_is_the_union_of_what_is_connected(cfg, monkeypatch):
    cfg('[sites."conf.dev"]\nnotes = "x"\n')
    monkeypatch.setattr(
        cli, "bing_sites", lambda: ["https://b.dev/", "https://conf.dev/"]
    )
    monkeypatch.setattr(
        cli, "google_hosts", lambda: ["https://g.dev/", "https://b.dev/"]
    )
    assert cli.all_sites() == ["https://b.dev/", "https://conf.dev/", "https://g.dev/"]
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    monkeypatch.setattr(cli, "bing_sites", lambda: pytest.fail("Bing is not connected"))
    assert cli.all_sites() == ["https://g.dev/", "https://b.dev/", "https://conf.dev/"]
    monkeypatch.setattr(cli, "google_connected", lambda: False)
    monkeypatch.setattr(
        cli, "google_hosts", lambda: pytest.fail("Google is not connected")
    )
    assert cli.all_sites() == ["https://conf.dev/"]


def test_all_sites_with_nothing_says_what_to_do(bare_env, capsys):
    cli.load_config()
    with pytest.raises(SystemExit) as e:
        cli.all_sites()
    err = capsys.readouterr().err
    assert e.value.code == 2
    assert "indexwatch check SITE" in err
    assert "indexwatch connect bing" in err and "indexwatch connect google" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["submit"],
    ],
)
def test_commands_that_need_sites_or_engines_exit_2_with_nothing(
    bare_env, monkeypatch, capsys, argv
):
    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network")
    )
    code, out, err = run_cli(monkeypatch, capsys, *argv, "--json")
    doc = json.loads(out)
    assert code == 2 and doc["exit"] == 2 and doc["errors"]
    assert "Traceback" not in err and err.strip()


@pytest.mark.parametrize(
    "argv, word",
    [
        (["bing", "status"], "Bing is not connected"),
        (["bing", "submit"], "Bing is not connected"),
        (["google", "perf"], "Google is not connected"),
    ],
)
def test_engine_commands_exit_2_when_their_engine_is_missing(
    bare_env, monkeypatch, capsys, argv, word
):
    code, out, err = run_cli(monkeypatch, capsys, *argv, "--json")
    assert code == 2 and word in err
    assert json.loads(out)["exit"] == 2


def test_submit_does_the_connected_half_and_says_so(cfg, monkeypatch, capsys):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(cli, "google_connected", lambda: False)
    monkeypatch.setattr(cli, "gsc", lambda write=False: pytest.fail("no Google"))
    a = sub_args(bing_only=False)
    assert cli.cmd_submit(a) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["bing"]["sitemaps"] and doc["google"] is None
    assert doc["not_connected"] == ["Google"]
    a = sub_args(bing_only=False, json=False)
    assert cli.cmd_submit(a) == 0
    assert "Google is not connected" in capsys.readouterr().out


def test_submit_exit_2_when_the_asked_for_or_every_engine_is_missing(
    cfg, monkeypatch, capsys
):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(cli, "google_connected", lambda: False)
    a = sub_args(bing_only=False, google_only=True)
    with pytest.raises(SystemExit) as e:
        cli.cmd_submit(a)
    assert e.value.code == 2 and "Google is not connected" in capsys.readouterr().err
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    with pytest.raises(SystemExit) as e:
        cli.cmd_submit(sub_args(bing_only=False))
    assert e.value.code == 2 and "neither engine" in capsys.readouterr().err
    monkeypatch.setattr(cli, "google_connected", lambda: True)
    monkeypatch.setattr(cli, "bing_key", lambda: cli.die("Bing is not connected"))
    with pytest.raises(SystemExit) as e:
        cli.cmd_submit(sub_args())  # bing_only
    assert e.value.code == 2


# ---------------------------------------------------------------- stage 2b: check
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


def test_check_with_no_config_no_keys_no_google_libs(bare_env, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "googleapiclient", None)
    monkeypatch.setitem(sys.modules, "google.oauth2", None)
    seen = serve(monkeypatch, world(["/", "/a"]))
    code, out, err = run_cli(monkeypatch, capsys, "check", "a.dev")
    assert code == 0 and "Traceback" not in err
    text = " ".join(out.split())
    assert "a.dev: 2 pages checked, 0 errors" in text
    assert "indexwatch connect bing" in text and "indexwatch connect google" in text
    assert "https://a.dev/s.xml" in seen and "https://a.dev/a" in seen


def test_check_json_shape_and_one_finding_per_sitemap_problem(
    bare_env, monkeypatch, capsys
):
    paths = ["/", "/a", "/b", "/c"]
    lm = {
        "https://a.dev/a": "2099-01-01",
        "https://a.dev/b": "2024-13-45",
        "https://a.dev/c": "2024-01-01",
    }
    serve(monkeypatch, world(paths, lastmods=lm))
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    doc = json.loads(out)  # exactly one document
    assert set(doc) == {"command", "sites", "connected", "errors", "exit"}
    assert doc["command"] == "check" and doc["exit"] == 0 and doc["errors"] == []
    assert doc["connected"] == {"bing": False, "google": False}
    (site,) = doc["sites"]
    assert {
        "site",
        "pages_total",
        "pages_checked",
        "sitemaps",
        "findings",
        "counts",
    } <= set(site)
    assert site["site"] == "https://a.dev"
    assert (site["pages_total"], site["pages_checked"]) == (4, 4)
    assert site["sitemaps"] == [{"sitemap": "https://a.dev/s.xml", "urls": 4}]
    by = {x["code"]: x for x in site["findings"]}
    assert by["lastmod-missing"]["finding"] == "1 of 4 URLs have no lastmod"
    assert by["lastmod-bad"]["finding"].startswith("1 of 4 URLs")
    assert by["lastmod-future"]["finding"].startswith("1 of 4 URLs")
    assert [x["code"] for x in site["findings"]].count("lastmod-missing") == 1
    assert site["counts"] == {
        "error": 0,
        "warning": 2,
        "info": 1,
    }


def test_check_empty_sitemap_is_a_finding_and_home_is_checked(
    bare_env, monkeypatch, capsys
):
    t = world(["/"])
    t["https://a.dev/s.xml"] = b"<urlset></urlset>"
    serve(monkeypatch, t)
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    doc = json.loads(out)
    assert "sitemap-empty" in {x["code"] for x in doc["sites"][0]["findings"]}
    assert doc["sites"][0]["pages_checked"] == 1
    assert code == 3  # an empty sitemap is recorded as a failure, as in lastmod


def test_check_site_without_a_sitemap_checks_the_home_page(
    bare_env, monkeypatch, capsys
):
    seen = serve(monkeypatch, world(["/"], robots="User-agent: *\n", sitemap=False))
    code, out, _ = run_cli(monkeypatch, capsys, "check", "https://a.dev", "--json")
    doc = json.loads(out)
    (site,) = doc["sites"]
    assert code == 0 and doc["errors"] == []
    assert [x["code"] for x in site["findings"] if x["code"] == "sitemap-missing"] == [
        "sitemap-missing"
    ]
    assert (site["pages_total"], site["pages_checked"], site["sitemaps"]) == (1, 1, [])
    assert "https://a.dev/" in seen and "https://a.dev/sitemap.xml" in seen


def test_check_single_page_does_not_read_sitemaps(bare_env, monkeypatch, capsys):
    seen = serve(monkeypatch, world(["/", "/blog/post"]))
    code, out, _ = run_cli(
        monkeypatch, capsys, "check", "https://a.dev/blog/post", "--json"
    )
    (site,) = json.loads(out)["sites"]
    assert code == 0 and site["sitemaps"] == []
    assert (site["pages_total"], site["pages_checked"]) == (1, 1)
    assert "https://a.dev/s.xml" not in seen and "https://a.dev/" not in seen
    assert "https://a.dev/blog/post" in seen
    assert not [x for x in site["findings"] if x["code"] == "sitemap-missing"]
    # a bare slash is the whole site
    seen.clear()
    run_cli(monkeypatch, capsys, "check", "https://a.dev/", "--json")
    assert "https://a.dev/s.xml" in seen


def test_check_limit_checks_the_first_n_and_says_so(bare_env, monkeypatch, capsys):
    paths = [f"/p{n}" for n in range(5)]
    seen = serve(monkeypatch, world(paths))
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--limit", "2")
    assert "checked 2 of 5 pages (raise with --limit)" in out
    pages = [u for u in seen if re.search(r"/p\d$", u)]
    assert pages == ["https://a.dev/p0", "https://a.dev/p1"]
    seen.clear()
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--limit", "0")
    assert "5 pages checked" in out and "--limit" not in out
    assert len([u for u in seen if re.search(r"/p\d$", u)]) == 5
    code, out, _ = run_cli(
        monkeypatch, capsys, "check", "a.dev", "--json"
    )  # default 200
    assert json.loads(out)["sites"][0]["pages_checked"] == 5
    code, out, _ = run_cli(
        monkeypatch, capsys, "check", "a.dev", "--limit", "2", "--json"
    )
    (site,) = json.loads(out)["sites"]
    assert (site["pages_total"], site["pages_checked"]) == (5, 2)


def test_check_unreachable_host_is_one_line_and_exit_3(bare_env, monkeypatch, capsys):
    seen = serve(
        monkeypatch,
        {
            "https://gone.invalid/robots.txt": urllib.error.URLError(
                "Name or service not known"
            )
        },
    )
    code, out, err = run_cli(monkeypatch, capsys, "check", "gone.invalid")
    assert code == 3 and "Traceback" not in err
    assert set(seen) == {"https://gone.invalid/robots.txt"}  # nothing else was tried
    assert "gone.invalid: could not connect, nothing checked" in out
    assert err.count("failed:") == 1 and "cannot connect" in err
    assert "Name or service not known" in err
    code, out, _ = run_cli(monkeypatch, capsys, "check", "gone.invalid", "--json")
    doc = json.loads(out)
    assert doc["exit"] == 3 and len(doc["errors"]) == 1
    assert (
        doc["sites"][0]["reachable"] is False and doc["sites"][0]["pages_checked"] == 0
    )


def test_check_several_sites_one_unreachable(bare_env, monkeypatch, capsys):
    t = world(["/"])
    t["https://gone.invalid/robots.txt"] = urllib.error.URLError("refused")
    serve(monkeypatch, t)
    code, out, _ = run_cli(
        monkeypatch, capsys, "check", "a.dev", "gone.invalid", "--json"
    )
    doc = json.loads(out)
    assert code == 3
    assert [s["site"] for s in doc["sites"]] == ["https://a.dev", "https://gone.invalid"]
    assert doc["sites"][0]["pages_checked"] == 1


def test_check_exit_codes(bare_env, monkeypatch, capsys):
    t = world(["/", "/gone"])
    t["https://a.dev/gone"] = (404, b"no", HTMLH)
    serve(monkeypatch, t)
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    doc = json.loads(out)
    assert code == 1 and doc["exit"] == 1 and doc["errors"] == []  # an error finding
    assert doc["sites"][0]["counts"]["error"] == 1
    t["https://a.dev/"] = (500, b"boom", HTMLH)  # a fetch that failed: 3 wins over 1
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    assert code == 3 and json.loads(out)["exit"] == 3
    assert json.loads(out)["sites"][0]["counts"]["error"] == 1


def test_check_api_rule_only_with_api_in_the_config(bare_env, cfg, monkeypatch, capsys):
    robots = "User-agent: *\nDisallow: /api/\nSitemap: https://a.dev/s.xml\n"
    t = world(["/"], robots=robots)
    serve(monkeypatch, t)
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    codes = {x["code"] for x in json.loads(out)["sites"][0]["findings"]}
    assert "robots-disallows-api" not in codes  # audit would guess; check does not
    cfg('[sites."a.dev"]\napi = "https://a.dev/api/stats"\n')
    t["https://a.dev/api/stats"] = (200, b"{}", {"X-Robots-Tag": "noindex"})
    code, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    codes = {x["code"] for x in json.loads(out)["sites"][0]["findings"]}
    assert "robots-blocks-api" in codes and code == 1


@pytest.mark.parametrize(
    "arg, want",
    [
        ("example.com", ("https://example.com", None)),
        ("https://example.com", ("https://example.com", None)),
        ("https://example.com/", ("https://example.com", None)),
        ("http://localhost:8000", ("http://localhost:8000", None)),
        ("localhost:8000", ("https://localhost:8000", None)),
        (
            "https://example.com/blog/post",
            ("https://example.com", "https://example.com/blog/post"),
        ),
        (
            "example.com/blog/post#top",
            ("https://example.com", "https://example.com/blog/post"),
        ),
    ],
)
def test_split_site(arg, want):
    assert cli.split_site(arg) == want


@pytest.mark.parametrize(
    "argv",
    [["ftp://a.dev"], ["http://"], ["a.dev:99999999"], ["a.dev", "--limit", "-1"]],
)
def test_check_bad_arguments_exit_2_before_any_fetch(
    bare_env, monkeypatch, capsys, argv
):
    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network")
    )
    code, _, err = run_cli(monkeypatch, capsys, "check", *argv)
    assert code == 2 and err.strip()


def test_check_without_arguments_is_a_usage_error(bare_env, monkeypatch, capsys):
    assert run_cli(monkeypatch, capsys, "check")[0] == 2


# ---------------------------------------------------------------- stage 2b: leftovers
def test_more_than_200_child_sitemaps_marks_the_run_incomplete(cfg, monkeypatch):
    cfg("")
    kids = [f"https://a.dev/c{n}" for n in range(250)]
    t = {"https://a.dev/big": (200, {}, idx(*kids))}
    t.update({k: (200, {}, urlset(k + "/p")) for k in kids})
    fake_net(monkeypatch, t)
    failed = []
    assert len(cli.sitemap_urls("https://a.dev/big", failed)) == 200
    assert cli.FAILS == [
        "sitemap https://a.dev/big: 50 of 250 child sitemaps not read (limit 200)"
    ]
    assert failed == ["https://a.dev/big"]
    cli.FAILS.clear()
    t["https://a.dev/ok"] = (200, {}, idx(*kids[:200]))
    assert len(cli.sitemap_urls("https://a.dev/ok")) == 200
    assert cli.FAILS == []  # exactly 200 is all of them


def test_redirect_handler_follows_only_http_and_https():
    h = cli.WebRedirects()
    req = cli.urllib.request.Request("https://a.dev/x")
    for bad in ("ftp://a.dev/x", "file:///etc/passwd", "gopher://a.dev/"):
        assert h.redirect_request(req, None, 302, "Found", {}, bad) is None
    new = h.redirect_request(req, None, 302, "Found", {}, "http://a.dev/y")
    assert new is not None and new.full_url == "http://a.dev/y"


def test_main_installs_the_redirect_handler(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(cli.urllib.request, "_opener", None)
    run_main(monkeypatch, capsys, ["sites"], lambda a: 0)
    handlers = cli.urllib.request._opener.handlers
    assert any(isinstance(x, cli.WebRedirects) for x in handlers)


def test_redirect_to_ftp_is_not_followed(cfg, monkeypatch):
    """A real loopback server: the 302 to ftp:// comes back as a 302, nothing tries ftp."""
    import http.server
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "ftp://127.0.0.1:1/x")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    cfg("")
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(cli.urllib.request, "_opener", None)
    cli.urllib.request.install_opener(cli.urllib.request.build_opener(cli.WebRedirects))
    try:
        st, final, _, _ = cli.fetch_full(f"http://127.0.0.1:{srv.server_port}/")
    finally:
        srv.shutdown()
        srv.server_close()
    assert st == 302 and cli.FAILS == [] and not cli.DEAD


# ---------------------------------------------------------------- stage 3a: history database and sync
D0 = datetime.date(2026, 11, 16)


@pytest.fixture
def today(monkeypatch):
    """A fixed today (sync reads cli.today() once per run); the returned function moves it n days after D0."""
    monkeypatch.setattr(
        cli, "TODAY", D0
    )  # sync sets it; this makes the teardown restore it

    def move(n):
        monkeypatch.setattr(cli, "today", lambda: D0 + datetime.timedelta(days=n))

    move(0)
    return move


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
    """Sites, Bing and Google for sync tests. Pages and Bing go through a mocked urlopen (so the real cli.bing runs,
    with the key in its URLs); Google is a fake service behind cli.gsc."""

    def __init__(self, monkeypatch, hosts=("a.dev",), paths=("/", "/a", "/b")):
        self.hosts, self.paths, self.bing_sites = (
            list(hosts),
            {h: list(paths) for h in hosts},
            list(hosts),
        )
        self.table = {}
        self.bing_calls, self.inspected, self.bodies = [], [], []
        self.lookup_fail = {}  # url -> HTTP status Bing answers with
        self.on_lookup = None  # called with the url before a lookup answers
        self.answers = {}  # url -> Google inspection answer or exception
        self.g_traffic = {"https://a.dev/a": (2, 10)}
        self.rebuild()
        self.seen = serve(monkeypatch, self.table)
        site_open = cli.urllib.request.urlopen

        def urlopen(req, timeout=None):
            if req.full_url.startswith(cli.BING):
                return self.bing_answer(req.full_url)
            return site_open(req, timeout)

        monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(cli, "gsc", lambda write=False: self.service())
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
            d = [{"Url": f"https://{h}/", "IsVerified": True} for h in self.bing_sites]
        elif method == "GetCrawlStats":
            d = [
                {
                    **dict.fromkeys(cli.CRAWL_FIELDS, 0),
                    "Date": msd(cli.TODAY - datetime.timedelta(days=2)),
                    "InIndex": 10,
                    "CrawledPages": 3,
                }
            ]
        elif method == "GetPageStats":
            d = [
                {
                    "Query": f"https://{h}/a",
                    "Date": msd(cli.TODAY - datetime.timedelta(days=3)),
                    "Clicks": 1,
                    "Impressions": 5,
                }
                for h in self.hosts
            ]
        elif method == "GetUrlInfo":
            if self.on_lookup:
                self.on_lookup(q["url"])
            if q["url"] in self.lookup_fail:
                raise urllib.error.HTTPError(
                    url,
                    self.lookup_fail[q["url"]],
                    "x",
                    http.client.HTTPMessage(),
                    io.BytesIO(f"boom {KEY}".encode()),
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
                    {"keys": [str(cli.TODAY - datetime.timedelta(days=n))]}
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


def sync(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "sync", *argv, "--json")
    return code, (json.loads(out) if out else None), err


def test_sync_first_run_from_nothing(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    code, doc, err = sync(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and (doc["snapshot"], doc["resumed"]) == (1, False)
    )
    assert doc["database"] == str(tmp_path / "data" / "history.db")
    (s,) = doc["sites"]
    assert (
        s["host"] == "a.dev"
        and s["pages"] == 3
        and s["audit"] == {"fetched": 3, "incomplete": 0}
    )
    assert (
        s["google"]["inspected"] == 3
        and s["bing"]["looked_up"] == 3
        and s["not_connected"] == []
    )
    assert s["google"]["traffic"] == {
        "days": 28,
        "through": str(D0 - datetime.timedelta(days=3)),
    }
    assert s["bing"]["through"] == {
        "crawl_stats": str(D0 - datetime.timedelta(days=2)),
        "traffic": str(D0 - datetime.timedelta(days=3)),
    }
    assert s["bing"]["crawl"]["in_index"] == 10
    (snap,) = db(tmp_path, "SELECT * FROM snapshot")
    assert snap["finished"] and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", snap["started"]
    )
    a = pages_of(tmp_path, 1)["/a"]
    assert (
        (a["status"], a["h1"], a["a_checked"]) == (200, 1, str(D0))
        and a["title"]
        and a["canonical"] == "https://a.dev/a"
    )
    assert (a["g_indexed"], a["g_state"], a["g_crawled"], a["g_checked"]) == (
        1,
        "Submitted and indexed",
        "2026-11-10",
        str(D0),
    )
    assert (
        a["g_link"].startswith("https://search.google.com/")
        and a["g_canonical"] == "https://a.dev/a"
    )
    assert (a["b_known"], a["b_seen"], a["b_crawled"], a["b_checked"]) == (
        1,
        "2026-01-01",
        "2026-02-01",
        str(D0),
    )
    assert (a["g_clicks"], a["g_impressions"], a["b_clicks"], a["b_impressions"]) == (
        2,
        10,
        1,
        5,
    )
    assert pages_of(tmp_path, 1)["/b"]["g_clicks"] == 0
    assert all(b["dataState"] == "final" for b in w.bodies)
    codes = {
        r["code"] for r in db(tmp_path, "SELECT code FROM finding WHERE snapshot_id=1")
    }
    assert "list-file-missing" in codes


def test_second_sync_the_same_day_asks_the_engines_nothing_again(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    first = pages_of(tmp_path, 1)
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["snapshot"] == 2 and doc["resumed"] is False
    assert w.lookups() == [] and w.inspected == []
    assert "https://a.dev/s.xml" in w.seen  # the sitemaps and the pages are read again
    assert pages_of(tmp_path, 2) == {
        k: {**v, "snapshot_id": 2} for k, v in first.items()
    }


def test_sync_a_day_later_checks_again_and_fresh_ignores_the_dates(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.forget()
    sync(monkeypatch, capsys)
    assert (
        sorted(w.lookups())
        == sorted(w.inspected)
        == [f"https://a.dev{p}" for p in ("/", "/a", "/b")]
    )
    d1 = str(D0 + datetime.timedelta(days=1))
    assert {
        (r["g_checked"], r["b_checked"], r["a_checked"])
        for r in pages_of(tmp_path, 2).values()
    } == {(d1, d1, d1)}
    w.forget()
    sync(monkeypatch, capsys)  # the same day again: nothing to do
    assert w.lookups() == [] and w.inspected == []
    sync(monkeypatch, capsys, "--fresh")
    assert len(w.lookups()) == len(w.inspected) == 3


def test_interrupted_bing_lookups_resume_without_repeating_any(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    def stop_at_the_third(url):
        if len(w.lookups()) == 3:
            raise KeyboardInterrupt

    w.paths["a.dev"] = ["/", "/a", "/b", "/c"]
    w.rebuild()
    w.on_lookup = stop_at_the_third
    code, _, _ = sync(monkeypatch, capsys)
    assert code == 130
    assert db(tmp_path, "SELECT finished FROM snapshot") == [{"finished": None}]
    assert sum(r["b_checked"] is not None for r in pages_of(tmp_path, 1).values()) == 2
    done = list(w.lookups()[:2])
    w.on_lookup = None
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 1
    assert w.inspected == []  # Google was done before the interruption
    assert len(w.lookups()) == 2 and not set(w.lookups()) & set(done)
    assert db(tmp_path, "SELECT count(*) AS n FROM snapshot WHERE finished IS NULL") == [
        {"n": 0}
    ]
    assert all(r["b_checked"] == str(D0) for r in pages_of(tmp_path, 1).values())


def test_inspect_budget_oldest_first_and_the_budget_is_per_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 2\n")
    w = World(monkeypatch)
    code, doc, _ = sync(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and w.inspected == ["https://a.dev/", "https://a.dev/a"]
    )
    g = doc["sites"][0]["google"]
    assert (g["inspected"], g["left"], g["stopped"]) == (2, 1, "inspect_budget")
    assert doc["skipped"] == [
        {"host": "a.dev", "what": "1 Google inspections", "why": "inspect_budget"}
    ]
    assert (
        pages_of(tmp_path, 1)["/b"]["g_checked"] is None
        and pages_of(tmp_path, 1)["/b"]["g_indexed"] is None
    )
    w.forget()
    sync(monkeypatch, capsys)  # the same day: the budget is spent
    assert w.inspected == []
    today(1)
    sync(monkeypatch, capsys)  # the page never inspected first, then the oldest
    assert w.inspected == ["https://a.dev/b", "https://a.dev/"]


def test_quota_spent_stops_inspecting_keeps_old_values_and_is_not_a_failure(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.forget()
    w.answers = {
        "https://a.dev/": indexed("https://a.dev/", "Indexed, changed"),
        "https://a.dev/a": GErr(
            403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'
        ),
    }
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []
    assert w.inspected == [
        "https://a.dev/",
        "https://a.dev/a",
    ]  # nothing after the quota answer, no retry
    p = pages_of(tmp_path, 2)
    d1 = str(D0 + datetime.timedelta(days=1))
    assert (p["/"]["g_state"], p["/"]["g_checked"]) == ("Indexed, changed", d1)
    for k in ("/a", "/b"):
        assert (p[k]["g_state"], p[k]["g_checked"], p[k]["g_indexed"]) == (
            "Submitted and indexed",
            str(D0),
            1,
        )
    g = doc["sites"][0]["google"]
    assert (g["left"], g["stopped"], g["failed"]) == (2, "quota spent", 0)
    assert doc["skipped"][0]["why"] == "quota spent"


@pytest.mark.parametrize("breakage", ["sitemap", "robots"])
def test_unreadable_sitemap_carries_the_site_forward_and_exits_3(
    breakage, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    sync(monkeypatch, capsys)
    first, old_findings = (
        pages_of(tmp_path, 1),
        db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1 AND host='a.dev'"),
    )
    assert any(f["code"] == "google-not-indexed" for f in old_findings)
    today(1)
    w.forget()
    w.table[
        "https://a.dev/s.xml" if breakage == "sitemap" else "https://a.dev/robots.txt"
    ] = (500, b"down")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3 and doc["exit"] == 3 and doc["errors"]
    assert pages_of(tmp_path, 2) == {
        k: {**v, "snapshot_id": 2} for k, v in first.items()
    }
    assert (
        w.lookups() == []
        and w.inspected == []
        and not [u for u in w.seen if u.endswith(("/a", "/b"))]
    )
    (s,) = doc["sites"]
    assert s["carried"]["from"] == 1 and "could not be read" in s["carried"]["why"]
    assert doc["skipped"][0]["what"] == "the whole site, carried forward"
    new = db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2 AND host='a.dev'")
    assert [{k: v for k, v in f.items() if k != "snapshot_id"} for f in new] == [
        {k: v for k, v in f.items() if k != "snapshot_id"} for f in old_findings
    ]
    assert db(tmp_path, "SELECT finished IS NOT NULL AS f FROM snapshot WHERE id=2") == [
        {"f": 1}
    ]


@pytest.mark.parametrize("status", [500, 400])
def test_a_failed_lookup_keeps_the_old_value_and_date(
    status, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    sync(monkeypatch, capsys)
    today(1)
    w.forget()
    w.lookup_fail = {"https://a.dev/a": status}
    w.answers = {"https://a.dev/b": GErr(500)}
    code, doc, err = sync(monkeypatch, capsys)
    assert code == 3 and KEY not in json.dumps(doc) + err
    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["b_known"], p["/a"]["b_checked"], p["/b"]["b_checked"]) == (
        1,
        str(D0),
        d1,
    )
    assert (p["/b"]["g_indexed"], p["/b"]["g_state"], p["/b"]["g_checked"]) == (
        0,
        "Crawled - currently not indexed",
        str(D0),
    )
    assert p["/a"]["g_checked"] == d1
    assert any(e.startswith("Bing GetUrlInfo: 1 of") for e in doc["errors"])
    assert any(e.startswith("Google URL inspection: 1 of") for e in doc["errors"])
    google = [
        f["place"]
        for f in db(
            tmp_path, "SELECT * FROM finding WHERE snapshot_id=2 AND source='Google'"
        )
    ]
    assert google == [
        "a.dev/b"
    ]  # the finding of the page whose inspection failed is carried forward
    g, b = doc["sites"][0]["google"], doc["sites"][0]["bing"]
    assert (g["failed"], b["failed"]) == (1, 1)


def bing_4xx(w):
    """Make the fake Bing report 4 URLs with 4xx, so that every sync has a Bing finding."""
    orig = w.bing_answer

    def answer(url):
        if "GetCrawlStats" in url:
            row = {
                **dict.fromkeys(cli.CRAWL_FIELDS, 0),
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


def test_an_engine_that_is_not_connected_leaves_its_columns_empty(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    bing_4xx(w)
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    code, doc, _ = sync(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and doc["sites"][0]["not_connected"] == ["bing"]
    )
    assert "bing" not in doc["sites"][0] and not w.bing_calls
    p = pages_of(tmp_path, 1)["/a"]
    assert (
        p["b_known"],
        p["b_seen"],
        p["b_crawled"],
        p["b_checked"],
        p["b_clicks"],
    ) == (None,) * 5
    assert p["g_checked"] == str(D0)
    assert finding_keys(tmp_path, 1, "Bing") == []
    google = finding_keys(tmp_path, 1, "Google")
    assert ("google-not-indexed", "a.dev/b") in google
    monkeypatch.setattr(cli, "bing_connected", lambda: True)
    monkeypatch.setattr(cli, "google_connected", lambda: False)
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys)
    assert (  # 1: Bing's 4xx error is new in this snapshot, so something got worse
        code == 1
        and doc["sites"][0]["not_connected"] == ["google"]
        and w.inspected == []
    )
    p = pages_of(tmp_path, 2)["/a"]
    assert p["b_checked"] == str(D0) and p["g_checked"] == str(
        D0
    )  # the old Google values are carried on
    assert finding_keys(tmp_path, 2, "Google") == google  # and so are the findings
    bing = finding_keys(tmp_path, 2, "Bing")
    assert ("bing-client-errors", "a.dev/") in bing
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    code, doc, _ = sync(
        monkeypatch, capsys
    )  # neither engine: both sets of findings stay
    assert code == 0 and doc["sites"][0]["not_connected"] == ["bing", "google"]
    assert finding_keys(tmp_path, 3, "Bing") == bing
    assert finding_keys(tmp_path, 3, "Google") == google


def test_no_engine_no_config_still_syncs_a_tracked_host_with_the_audit_only(
    bare_env, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "c.toml"))
    (tmp_path / "c.toml").write_text(f'data_dir = "{tmp_path / "data"}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    monkeypatch.setattr(cli, "TODAY", D0)
    monkeypatch.setattr(cli, "today", lambda: D0)
    code, _, err = run_cli(monkeypatch, capsys, "sync", "--json")
    assert code == 2 and "no sites to sync" in err
    serve(monkeypatch, page_table("c.dev", ["/", "/x"]))
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--only", "c.dev", "--json")
    assert code == 0
    assert json.loads(out)["sites"] == [
        {"host": "c.dev", "tracked": True, "engines": [], "pages": None}
    ]
    code, doc, _ = sync(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and doc["sites"][0]["not_connected"] == ["bing", "google"]
    )
    assert pages_of(tmp_path, 1, "c.dev")["/x"]["status"] == 200
    assert pages_of(tmp_path, 1, "c.dev")["/x"]["g_checked"] is None


def test_sync_site_reads_only_that_site_and_carries_the_others(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    sync(monkeypatch, capsys)
    b_before = pages_of(tmp_path, 1, "b.dev")
    today(1)
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys, "a.dev")
    assert code == 0 and doc["snapshot"] == 2
    assert not [u for u in w.seen + w.inspected + w.lookups() if "b.dev" in u]
    assert pages_of(tmp_path, 2, "b.dev") == {
        k: {**v, "snapshot_id": 2} for k, v in b_before.items()
    }
    assert pages_of(tmp_path, 2, "a.dev")["/a"]["a_checked"] == str(
        D0 + datetime.timedelta(days=1)
    )
    by = {s["host"]: s for s in doc["sites"]}
    assert by["b.dev"]["carried"] == {"from": 1, "why": "not named on the command line"}
    assert doc["skipped"] == [
        {
            "host": "b.dev",
            "what": "the whole site, carried forward",
            "why": "not named on the command line",
        }
    ]
    assert db(
        tmp_path,
        "SELECT count(*) AS n FROM finding WHERE snapshot_id=2 AND host='b.dev'",
    ) == db(
        tmp_path,
        "SELECT count(*) AS n FROM finding WHERE snapshot_id=1 AND host='b.dev'",
    )
    code, _, err = run_cli(monkeypatch, capsys, "sync", "c.dev")
    assert code == 2 and "not a tracked site" in err


def test_sites_only_all_and_the_listing(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path, '[sites."c.dev"]\nnotes = "x"\n')
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.bing_sites = ["a.dev"]  # b.dev is only in Search Console
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["chosen"] is False
    assert doc["sites"] == [
        {"host": "a.dev", "tracked": True, "engines": ["bing", "google"], "pages": None},
        {"host": "b.dev", "tracked": True, "engines": ["google"], "pages": None},
        {"host": "c.dev", "tracked": True, "engines": [], "pages": None},
    ]
    code, out, _ = run_cli(
        monkeypatch, capsys, "sites", "--only", "b.dev", "https://c.dev/", "--json"
    )
    doc = json.loads(out)
    assert doc["chosen"] is True and [s["tracked"] for s in doc["sites"]] == [
        False,
        True,
        True,
    ]
    assert db(tmp_path, "SELECT host FROM tracked ORDER BY host") == [
        {"host": "b.dev"},
        {"host": "c.dev"},
    ]
    w.table.update(page_table("c.dev", ["/"]))
    sync(monkeypatch, capsys)
    assert {r["host"] for r in db(tmp_path, "SELECT DISTINCT host FROM page")} == {
        "b.dev",
        "c.dev",
    }
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--json")
    assert {s["host"]: s["pages"] for s in json.loads(out)["sites"]} == {
        "a.dev": None,
        "b.dev": 3,
        "c.dev": 1,
    }
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--all", "--json")
    assert (
        json.loads(out)["chosen"] is False
        and db(tmp_path, "SELECT * FROM tracked") == []
    )
    code, out, _ = run_cli(monkeypatch, capsys, "sites")
    assert code == 0 and "known to" in out and "every site is tracked" in out
    code, _, _ = run_cli(monkeypatch, capsys, "sites", "--only", "a.dev", "--all")
    assert code == 2


def test_a_page_added_to_and_removed_from_a_sitemap(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.paths["a.dev"] = ["/", "/a", "/new"]
    w.rebuild()
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["sites"][0]["pages"] == 3
    assert sorted(pages_of(tmp_path, 2)) == ["/", "/a", "/new"]
    assert sorted(pages_of(tmp_path, 1)) == [
        "/",
        "/a",
        "/b",
    ]  # history keeps the removed page
    assert pages_of(tmp_path, 2)["/new"]["g_checked"] == str(
        D0 + datetime.timedelta(days=1)
    )
    assert "https://a.dev/new" in w.lookups()
    assert not [
        f
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2")
        if f["place"] == "a.dev/b"
    ]
    assert [
        r["snapshot_id"]
        for r in db(tmp_path, "SELECT snapshot_id FROM page WHERE url='https://a.dev/b'")
    ] == [1]


def test_the_page_audit_and_the_findings_across_pages(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, paths=("/", "/a", "/b"))
    same = good_page("https://a.dev/a")
    w.table["https://a.dev/b"] = (
        200,
        same.replace(b"https://a.dev/a", b"https://a.dev/b"),
        HTMLH,
    )
    w.table["https://a.dev/"] = (404, b"gone", HTMLH)
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0
    p = pages_of(tmp_path, 1)
    assert (p["/"]["status"], p["/"]["title"], p["/"]["h1"]) == (404, None, None)
    found = {
        (f["code"], f["place"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1")
    }
    assert ("page-status", "a.dev/") in found
    # a page whose audit fails keeps its old facts, its old date and its old findings
    today(1)
    w.table["https://a.dev/"] = (503, b"x", HTMLH)
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3
    q = pages_of(tmp_path, 2)
    assert (q["/"]["status"], q["/"]["a_checked"]) == (404, str(D0))
    assert ("page-status", "a.dev/") in {
        (f["code"], f["place"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2")
    }
    assert doc["sites"][0]["audit"] == {"fetched": 2, "incomplete": 1}


def test_findings_of_both_engines_are_stored(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    orig = w.bing_answer

    def bing_with_errors(url):
        if "GetCrawlStats" in url:
            return FakeResp(
                url,
                [],
                json.dumps(
                    {
                        "d": [
                            {
                                **dict.fromkeys(cli.CRAWL_FIELDS, 0),
                                "Code4xx": 4,
                                "Date": msd(D0),
                                "InIndex": 1,
                                "CrawledPages": 1,
                            }
                        ]
                    }
                ).encode(),
            )
        return orig(url)

    w.bing_answer = bing_with_errors
    sync(monkeypatch, capsys)
    got = {
        (f["source"], f["code"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1")
    }
    assert ("Google", "google-not-indexed") in got and (
        "Bing",
        "bing-client-errors",
    ) in got
    assert db(tmp_path, "SELECT DISTINCT host FROM finding WHERE source='Bing'") == [
        {"host": "a.dev"}
    ]


# ---- the store
def test_schema_version_wal_and_directory_mode(tmp_path):
    folder = tmp_path / "deep" / "indexwatch"
    old = os.umask(0o022)
    try:
        conn = store.open_db(folder)
    finally:
        os.umask(old)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.VERSION == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    cols = [r[1] for r in conn.execute("PRAGMA table_info(page)")]
    assert tuple(cols) == store.PAGE_COLS
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == {"snapshot", "tracked", "site", "page", "finding"}
    idx = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert idx == {"page_url", "finding_snapshot"}
    store.open_snapshot(
        conn, "2026-11-01T00:00:00Z"
    )  # a write: the -wal and -shm files exist
    names = sorted(f.name for f in folder.iterdir())
    assert names == ["history.db", "history.db-shm", "history.db-wal"]
    for name in names:
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600, name
    conn.close()
    store.open_db(folder).close()  # opening again is fine
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_database_from_a_newer_version_is_refused_with_exit_2(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    store.open_db(tmp_path / "data").close()
    c = sqlite3.connect(tmp_path / "data" / "history.db")
    c.execute("PRAGMA user_version = 99")
    c.close()
    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    assert code == 2 and "schema version 99" in err and json.loads(out)["exit"] == 2


def test_sync_makes_the_data_directory_private(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync(monkeypatch, capsys)
    assert stat.S_IMODE((tmp_path / "data").stat().st_mode) == 0o700


def test_no_credential_text_reaches_the_database(
    cfg, monkeypatch, capsys, tmp_path, today
):
    secret = "SECRETSECRET"
    creds = tmp_path / "creds.json"
    creds.write_text(
        json.dumps(
            {
                "client_email": "robot@fake-project.iam.gserviceaccount.com",
                "private_key": f"-----BEGIN PRIVATE KEY-----\n{secret}\n-----END PRIVATE KEY-----",
            }
        )
    )
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    fake_google_libs(monkeypatch)
    read = []

    def from_file(path, scopes):  # the real gsc() reads the file through this
        read.append(Path(path).read_text())
        return types.SimpleNamespace(creds=read[-1])

    sys.modules["google.oauth2.service_account"].Credentials = types.SimpleNamespace(
        from_service_account_file=from_file
    )
    sys.modules["googleapiclient.discovery"].build = lambda *a, **k: w.service()
    monkeypatch.setattr(cli, "gsc", REAL_GSC)  # not the World's shortcut
    w.lookup_fail = {"https://a.dev/a": 500}  # an error answer that echoes the key
    pem = json.loads(creds.read_text())["private_key"]
    w.answers = {"https://a.dev/b": GErr(500, f"apikey={KEY} {pem}".encode())}
    code, doc, err = sync(monkeypatch, capsys)
    assert code == 3
    assert read and secret in read[0]  # the credentials file was read by the code path
    files = list((tmp_path / "data").iterdir())
    assert {f.name for f in files} >= {"history.db"}
    blob = b"".join(f.read_bytes() for f in files)  # the database and its -wal file
    assert len(blob) > 1000
    for text in (KEY, secret, "PRIVATE KEY", "apikey=", "fake-project", str(creds)):
        assert text.encode() not in blob
    assert KEY not in json.dumps(doc) + err and secret not in json.dumps(doc) + err


def test_a_new_page_row_is_a_copy_of_the_urls_latest_earlier_row(tmp_path):
    conn = store.open_db(tmp_path)
    s1, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, s1, "a.dev", {"https://a.dev/x": "2026-01-01"})
    store.update_page(
        conn, s1, "https://a.dev/x", g_state="indexed", g_checked="2026-11-01", title="T"
    )
    store.finish_snapshot(conn, s1, "2026-11-01T00:01:00Z")
    s2, resumed = store.open_snapshot(conn, "2026-11-02T00:00:00Z")
    assert (s2, resumed) == (2, False)
    store.set_pages(conn, s2, "a.dev", {})  # the page leaves the sitemap
    store.finish_snapshot(conn, s2, "x")
    s3, _ = store.open_snapshot(conn, "2026-11-03T00:00:00Z")
    store.set_pages(
        conn, s3, "a.dev", {"https://a.dev/x": "2026-11-02", "https://a.dev/y": ""}
    )
    x = {
        r["url"]: dict(r) for r in conn.execute("SELECT * FROM page WHERE snapshot_id=3")
    }
    assert (
        x["https://a.dev/x"]["g_state"],
        x["https://a.dev/x"]["g_checked"],
        x["https://a.dev/x"]["title"],
    ) == ("indexed", "2026-11-01", "T")
    assert (
        x["https://a.dev/x"]["lastmod"] == "2026-11-02"
    )  # the sitemap's value, not the copy's
    assert x["https://a.dev/y"]["g_checked"] is None
    assert (
        conn.execute("SELECT count(*) FROM page WHERE snapshot_id=2").fetchone()[0] == 0
    )
    with pytest.raises(ValueError):
        store.update_page(conn, s3, "https://a.dev/x", nope="evil")
    conn.close()


def test_sync_text_output_and_progress_on_stderr(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    code, out, err = run_cli(monkeypatch, capsys, "sync")
    text = " ".join(out.split())
    assert code == 0
    assert "a.dev: 3 pages, audited 3, Google inspected 3, Bing looked up 3" in text
    assert f"snapshot 1 finished; data in {tmp_path / 'data' / 'history.db'}" in text
    assert (
        "a.dev: auditing pages 1/3" in err and "Google: inspecting 6 of 6 pages" in err
    )
    assert "Bing: looking up pages 1/6" in err
    today(1)
    w.table["https://b.dev/s.xml"] = (500, b"down")
    code, out, err = run_cli(monkeypatch, capsys, "sync")
    text = " ".join(out.split())
    assert (
        code == 3
        and "b.dev: 3 pages carried forward from snapshot 1: the sitemaps could not be read"
        in text
    )
    assert "failed:" in err


def test_failures_are_recorded_in_the_sites_data(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.lookup_fail = {"https://a.dev/a": 500}
    w.answers = {"https://a.dev/b": GErr(500)}
    w.table["https://a.dev/"] = (503, b"x", HTMLH)
    sync(monkeypatch, capsys)
    (row,) = db(tmp_path, "SELECT data FROM site WHERE snapshot_id=1")
    data = json.loads(row["data"])
    assert data["errors"] == [
        "1 pages could not be fetched",
        "1 Google inspections failed",
        "1 Bing lookups failed",
    ]
    assert data["sitemaps"] == [{"url": "https://a.dev/s.xml", "urls": 3}]


def test_config_keys_for_the_history(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    cfg("")
    assert cli.CFG["data_dir"] == tmp_path / "xdg" / "indexwatch"
    assert (cli.CFG["max_age_days"], cli.CFG["inspect_budget"]) == (1, 1800)
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg("")
    assert cli.CFG["data_dir"] == tmp_path / ".local" / "share" / "indexwatch"
    cfg('data_dir = "~/d"\nmax_age_days = 3\ninspect_budget = 0\n')
    assert (cli.CFG["data_dir"], cli.CFG["max_age_days"], cli.CFG["inspect_budget"]) == (
        tmp_path / "d",
        3,
        0,
    )
    for bad in (
        'max_age_days = "x"\n',
        "inspect_budget = -1\n",
        "max_age_days = true\n",
    ):
        with pytest.raises(SystemExit) as e:
            cfg(bad)
        assert e.value.code == 2


def test_max_age_days_decides_when_a_value_is_old(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "max_age_days = 2\n")
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.forget()
    sync(monkeypatch, capsys)
    assert w.lookups() == [] and w.inspected == []  # one day old, younger than 2
    today(2)
    sync(monkeypatch, capsys)
    assert len(w.lookups()) == len(w.inspected) == 3


# ---- stage 3a review: defects found by an independent reviewer
def codes_of(tmp_path, snap, source=None):
    q, args = "SELECT source, code, place FROM finding WHERE snapshot_id=?", [snap]
    if source:
        q, args = q + " AND source=?", [*args, source]
    return sorted((r["source"], r["code"], r["place"]) for r in db(tmp_path, q, *args))


def no_description(url):
    return good_page(url).replace(b'<meta name="description"', b'<meta name="x"')


def test_a_fixed_page_and_a_newly_indexed_page_lose_their_findings(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/a"] = (200, no_description("https://a.dev/a"), HTMLH)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    sync(monkeypatch, capsys)
    assert ("Page", "description-missing", "a.dev/a") in codes_of(tmp_path, 1)
    assert ("Google", "google-not-indexed", "a.dev/b") in codes_of(tmp_path, 1)
    today(1)
    w.table["https://a.dev/a"] = (200, good_page("https://a.dev/a"), HTMLH)  # fixed
    w.answers = {}  # and the other page is indexed now
    code, _, _ = sync(monkeypatch, capsys)
    assert code == 0
    assert not [x for x in codes_of(tmp_path, 2) if x[2] in ("a.dev/a", "a.dev/b")]
    assert pages_of(tmp_path, 2)["/b"]["g_indexed"] == 1


@pytest.mark.parametrize("answer", ["403", "html"])
def test_a_robots_answer_that_is_neither_a_page_nor_a_404_is_a_failure(
    answer, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/robots.txt"] = (
        (403, b"waf") if answer == "403" else (200, b"<html>app</html>", HTMLH)
    )
    w.table.pop("https://a.dev/s.xml")  # and no /sitemap.xml either
    code, doc, _ = sync(monkeypatch, capsys)  # the first run: nothing to keep
    assert doc["sites"][0]["pages"] == 0
    if (
        answer == "403"
    ):  # an HTML answer is a 2xx: on a first run it is a site without a sitemap
        assert code == 3 and any("HTTP 403" in e for e in doc["errors"])
    w.rebuild()
    today(1)
    sync(monkeypatch, capsys)
    first = pages_of(tmp_path, 2)
    assert len(first) == 3
    today(2)
    w.table["https://a.dev/robots.txt"] = (
        (403, b"waf") if answer == "403" else (200, b"<html>app</html>", HTMLH)
    )
    w.table.pop("https://a.dev/s.xml")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3 and doc["errors"]
    assert pages_of(tmp_path, 3) == {
        k: {**v, "snapshot_id": 3} for k, v in first.items()
    }
    assert doc["sites"][0]["carried"]["from"] == 2


def test_a_site_that_lost_its_sitemap_keeps_its_pages_and_says_so(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.table["https://a.dev/robots.txt"] = (
        404,
        b"none",
    )  # nothing declared, nothing at /sitemap.xml
    w.table.pop("https://a.dev/s.xml")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3
    assert "a.dev: no sitemap found; the previous pages were kept" in doc["errors"]
    assert sorted(pages_of(tmp_path, 2)) == ["/", "/a", "/b"]
    assert doc["sites"][0]["pages"] == 3
    # a site that never had pages and has no sitemap is simply empty, not a failure
    w2 = tmp_path / "other"
    assert not w2.exists()


def test_a_site_that_never_had_a_sitemap_is_not_a_failure(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/robots.txt"] = (404, b"none")
    w.table.pop("https://a.dev/s.xml")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == [] and doc["sites"][0]["pages"] == 0


@pytest.mark.parametrize("how", ["discovery fails", "not connected"])
def test_hosts_known_only_through_an_engine_stay_tracked(
    how, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.bing_sites = ["a.dev"]  # b.dev is only in Search Console
    sync(monkeypatch, capsys)
    before = pages_of(tmp_path, 1, "b.dev")
    assert before
    today(1)
    w.forget()
    if how == "not connected":
        monkeypatch.setattr(cli, "google_connected", lambda: False)
    else:
        svc = w.service()
        svc.sitemaps = lambda: types.SimpleNamespace(
            list=lambda siteUrl: types.SimpleNamespace(
                execute=lambda: (_ for _ in ()).throw(GErr(403, b"nope"))
            )
        )
        monkeypatch.setattr(cli, "gsc", lambda write=False: svc)
    code, doc, _ = sync(monkeypatch, capsys)
    assert [s["host"] for s in doc["sites"]] == ["a.dev", "b.dev"]
    assert code == (3 if how == "discovery fails" else 0)
    assert (how == "discovery fails") == any("sitemaps.list" in e for e in doc["errors"])
    assert pages_of(tmp_path, 2, "b.dev").keys() == before.keys()
    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2 ORDER BY host") == [
        {"host": "a.dev"},
        {"host": "b.dev"},
    ]
    # an explicit choice is not widened
    run_cli(monkeypatch, capsys, "sites", "--only", "a.dev", "--json")
    today(2)
    code, doc, _ = sync(monkeypatch, capsys)
    assert [s["host"] for s in doc["sites"]] == ["a.dev"]


@pytest.mark.parametrize("body", [b"", b"{}", b'{"d": null}', b'{"d": {}}'])
def test_a_bing_answer_without_a_list_is_a_failure_not_zero_traffic(
    body, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    bing_4xx(w)
    sync(monkeypatch, capsys)
    assert pages_of(tmp_path, 1)["/a"]["b_clicks"] == 1
    bing = codes_of(tmp_path, 1, "Bing")
    assert ("Bing", "bing-client-errors", "a.dev/") in bing
    good = w.bing_answer
    today(1)

    def odd(
        url,
    ):  # every list call answers 200 with something else; GetUrlInfo and GetUserSites are fine
        if "GetUrlInfo" in url or "GetUserSites" in url:
            return good(url)
        return FakeResp(url, [], body)

    w.bing_answer = odd
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3
    assert "Bing: the traffic could not be read" in doc["sites"][0]["errors"]
    assert "Bing: GetCrawlStats failed" in doc["sites"][0]["errors"]
    p = pages_of(tmp_path, 2)["/a"]
    assert (p["b_clicks"], p["b_impressions"]) == (1, 5)  # kept, not 0
    assert codes_of(tmp_path, 2, "Bing") == bing  # the findings are kept too


def test_a_bing_empty_list_is_still_an_answer(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    good = w.bing_answer

    def empty(url):
        if "GetPageStats" in url:
            return FakeResp(url, [], b'{"d": []}')
        return good(url)

    w.bing_answer = empty
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []
    assert pages_of(tmp_path, 1)["/a"]["b_clicks"] == 0


def test_has_site_looks_at_the_site_table_only(tmp_path):
    conn = store.open_db(tmp_path)
    snap, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, snap, "b.dev", {"https://b.dev/x": ""})
    assert not store.has_site(conn, snap, "b.dev")
    store.put_site(conn, snap, "b.dev", {"pages": 1})
    assert store.has_site(conn, snap, "b.dev")
    conn.close()


def test_an_interrupt_followed_by_a_named_sync_gives_the_other_host_its_rows(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.table["https://b.dev/a"] = (200, no_description("https://b.dev/a"), HTMLH)
    sync(monkeypatch, capsys)
    today(1)

    def stop(url):
        raise KeyboardInterrupt

    w.on_lookup = stop
    code, _, _ = sync(
        monkeypatch, capsys
    )  # both hosts have page rows now, and no site row
    assert code == 130
    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2") == []
    assert pages_of(tmp_path, 2, "b.dev")
    w.on_lookup = None
    code, doc, _ = sync(monkeypatch, capsys, "a.dev")
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 2
    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2 ORDER BY host") == [
        {"host": "a.dev"},
        {"host": "b.dev"},
    ]
    assert codes_of(tmp_path, 2, "Page") == codes_of(tmp_path, 1, "Page")
    assert ("Page", "description-missing", "b.dev/a") in codes_of(tmp_path, 2)
    assert db(tmp_path, "SELECT finished IS NOT NULL AS f FROM snapshot WHERE id=2") == [
        {"f": 1}
    ]
    assert sorted(pages_of(tmp_path, 2, "b.dev")) == sorted(
        pages_of(tmp_path, 1, "b.dev")
    )


def test_an_inspection_without_a_verdict_is_a_failed_lookup_for_that_url(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.forget()
    w.answers = {"https://a.dev/a": {"inspectionResult": {}}}
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3
    assert sorted(w.inspected) == [
        f"https://a.dev{p}" for p in ("/", "/a", "/b")
    ]  # went on
    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["g_checked"], p["/a"]["g_indexed"]) == (str(D0), 1)  # the old value
    assert p["/b"]["g_checked"] == p["/"]["g_checked"] == d1
    assert any(
        e.startswith("Google URL inspection: 1 of 3 failed") for e in doc["errors"]
    )
    assert doc["sites"][0]["google"]["failed"] == 1


def test_a_bing_date_too_large_for_a_timestamp_is_a_failed_lookup_for_that_url(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    good = w.bing_answer

    def odd(url):
        if "GetUrlInfo" in url and "a.dev%2Fa" in url:
            info = {
                "DiscoveryDate": "/Date(99999999999999999999)/",
                "LastCrawledDate": "/Date(0)/",
            }
            return FakeResp(url, [], json.dumps({"d": info}).encode())
        return good(url)

    w.bing_answer = odd
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3
    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["b_checked"], p["/a"]["b_seen"]) == (str(D0), "2026-01-01")
    assert p["/b"]["b_checked"] == p["/"]["b_checked"] == d1  # the loop went on
    assert any(e.startswith("Bing GetUrlInfo: 1 of 3") for e in doc["errors"])


def test_bings_never_date_is_stored_as_null(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    good = w.bing_answer
    never = "/Date(-62135596800000)/"

    def answer(url):
        info = {
            "a.dev%2Fa": {
                "DiscoveryDate": msd(datetime.date(2026, 1, 1)),
                "LastCrawledDate": never,
            },
            "a.dev%2Fb": {"DiscoveryDate": never, "LastCrawledDate": never},
        }
        for key, d in info.items():
            if "GetUrlInfo" in url and key in url:
                return FakeResp(url, [], json.dumps({"d": d}).encode())
        return good(url)

    w.bing_answer = answer
    code, _, _ = sync(monkeypatch, capsys)
    p = pages_of(tmp_path, 1)
    assert code == 0
    assert (p["/a"]["b_known"], p["/a"]["b_seen"], p["/a"]["b_crawled"]) == (
        1,
        "2026-01-01",
        None,
    )
    assert (p["/b"]["b_known"], p["/b"]["b_seen"], p["/b"]["b_crawled"]) == (
        0,
        None,
        None,
    )
    assert (p["/"]["b_seen"], p["/"]["b_crawled"]) == ("2026-01-01", "2026-02-01")


def test_no_write_transaction_stays_open_while_the_network_is_used(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c"))
    w.rebuild()
    path = tmp_path / "data" / "history.db"
    blocked, probes = [], []

    def probe(what):  # another process could write right now
        c = sqlite3.connect(path, timeout=0)
        try:
            c.execute("BEGIN IMMEDIATE")
            c.rollback()
        except sqlite3.OperationalError:
            blocked.append(what)
        finally:
            c.close()
        probes.append(what)

    real_audit = cli.audit_page
    monkeypatch.setattr(cli, "audit_page", lambda u: (probe("page"), real_audit(u))[1])
    monkeypatch.setattr(
        cli.time, "sleep", lambda s: probe("lookup")
    )  # after each Bing/Google call
    code, _, _ = sync(monkeypatch, capsys)
    assert code == 0 and blocked == []
    assert probes.count("page") == 4 and probes.count("lookup") >= 8


def test_the_connection_waits_30_seconds_and_a_lock_is_one_clear_message(
    cfg, monkeypatch, capsys, tmp_path, today
):
    assert store.BUSY_SECONDS == 30
    conn = store.open_db(tmp_path / "x")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    conn.close()
    conf(cfg, tmp_path)
    World(monkeypatch)
    holder = store.open_db(tmp_path / "data")
    holder.execute("BEGIN IMMEDIATE")  # another indexwatch is writing
    monkeypatch.setattr(store, "BUSY_SECONDS", 0.1)
    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    holder.rollback()
    holder.close()
    assert code == 3
    assert err.strip() == (
        "another indexwatch is writing the history database; try again when it has finished"
    )
    assert json.loads(out)["exit"] == 3 and "locked" not in err


def test_two_processes_starting_together_share_one_new_snapshot(tmp_path):
    one, two = store.open_db(tmp_path), store.open_db(tmp_path)
    assert store.open_snapshot(one, "2026-11-01T00:00:00Z") == (1, False)
    assert store.open_snapshot(two, "2026-11-01T00:00:01Z") == (1, True)
    assert one.execute("SELECT count(*) FROM snapshot").fetchone()[0] == 1
    one.execute("BEGIN IMMEDIATE")  # the check and the insert are one write transaction
    two.execute("PRAGMA busy_timeout=50")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store.open_snapshot(two, "2026-11-01T00:00:02Z")
    one.rollback()
    one.close()
    two.close()


def test_only_a_snapshot_younger_than_24_hours_is_resumed(tmp_path):
    conn = store.open_db(tmp_path)
    old, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, old, "a.dev", {"https://a.dev/x": ""})
    store.put_site(conn, old, "a.dev", {"pages": 1})
    store.replace_findings(
        conn,
        old,
        "a.dev",
        [
            {
                "code": "c",
                "severity": "info",
                "source": "Page",
                "where": "w",
                "finding": "f",
                "action": "a",
            }
        ],
    )
    conn.commit()
    snap, resumed = store.open_snapshot(conn, "2026-11-01T23:59:59Z")
    assert (snap, resumed) == (old, True)
    snap, resumed = store.open_snapshot(conn, "2026-11-02T00:00:01Z")
    assert resumed is False
    assert [tuple(r) for r in conn.execute("SELECT id, started FROM snapshot")] == [
        (snap, "2026-11-02T00:00:01Z")
    ]
    for table in ("page", "site", "finding"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    conn.close()


def test_sync_deletes_an_old_unfinished_snapshot_and_starts_a_new_one(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(cli, "utc_now", lambda: "2026-11-16T12:00:00Z")
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-15T11:59:59Z')")
    conn.execute(
        "INSERT INTO page(snapshot_id, url, host) VALUES (1, 'https://a.dev/old', 'a.dev')"
    )
    conn.commit()
    conn.close()
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is False
    (snap,) = db(tmp_path, "SELECT started FROM snapshot")
    assert snap["started"] == "2026-11-16T12:00:00Z"
    assert not db(tmp_path, "SELECT * FROM page WHERE url='https://a.dev/old'")


def test_a_changed_tracked_set_on_resume_removes_the_untracked_host(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))

    def stop(url):
        raise KeyboardInterrupt

    w.on_lookup = stop
    code, _, _ = sync(monkeypatch, capsys)
    assert code == 130
    assert {r["host"] for r in db(tmp_path, "SELECT host FROM page")} == {
        "a.dev",
        "b.dev",
    }
    w.on_lookup = None
    run_cli(monkeypatch, capsys, "sites", "--only", "b.dev", "--json")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 1
    assert [s["host"] for s in doc["sites"]] == ["b.dev"]
    assert db(tmp_path, "SELECT DISTINCT host FROM page") == [{"host": "b.dev"}]
    assert db(tmp_path, "SELECT host FROM site") == [{"host": "b.dev"}]
    assert {r["host"] for r in db(tmp_path, "SELECT host FROM finding")} <= {"b.dev", ""}


def test_the_inspection_budget_is_per_property_and_day_not_per_run(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 4\n")
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    code, doc, _ = sync(monkeypatch, capsys, "a.dev")
    assert code == 0 and len(w.inspected) == 3
    w.forget()
    code, doc, _ = sync(
        monkeypatch, capsys, "b.dev"
    )  # 3 pages of a.dev were inspected today
    assert code == 0 and len(w.inspected) == 1
    g = [s for s in doc["sites"] if s["host"] == "b.dev"][0]["google"]
    assert (g["inspected"], g["left"], g["stopped"]) == (1, 2, "inspect_budget")
    today(1)
    w.forget()
    sync(monkeypatch, capsys, "b.dev")  # the next day it starts again
    assert len(w.inspected) == 3


def test_today_is_taken_once_per_run_from_the_clock(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    days = iter([D0, D0 + datetime.timedelta(days=5)])
    monkeypatch.setattr(cli, "today", lambda: next(days))
    sync(monkeypatch, capsys)
    assert cli.TODAY == D0 and {
        r["a_checked"] for r in db(tmp_path, "SELECT a_checked FROM page")
    } == {str(D0)}
    sync(monkeypatch, capsys)
    assert cli.TODAY == D0 + datetime.timedelta(days=5)


@pytest.mark.parametrize(
    "arg, host",
    [
        ("A.DEV", "a.dev"),
        ("A.DEV:443", "a.dev"),
        ("a.dev.", "a.dev"),
        ("https://A.dev:443/x/y?q=1", "a.dev"),
        ("HTTP://a.dev:80", "a.dev"),
        ("http://a.dev:8080/", "a.dev:8080"),
        ("https://a.dev:80", "a.dev:80"),
    ],
)
def test_a_site_given_by_the_user_is_normalised(
    arg, host, cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    assert cli.site_host(arg) == host
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--only", arg, "--json")
    assert code == 0 and db(tmp_path, "SELECT host FROM tracked") == [{"host": host}]


def test_a_url_in_two_sitemaps_belongs_to_the_host_processed_first(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("b.dev", "a.dev"))  # discovered in the other order
    w.table["https://b.dev/s.xml"] = (
        "<urlset>"
        + "".join(
            f"<url><loc>https://{u}</loc></url>"
            for u in ("b.dev/", "a.dev/a", "b.dev/b")
        )
        + "</urlset>"
    ).encode()
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0
    rows = {r["url"]: r["host"] for r in db(tmp_path, "SELECT url, host FROM page")}
    assert rows["https://a.dev/a"] == "a.dev"
    for s in doc["sites"]:
        assert s["pages"] == sum(h == s["host"] for h in rows.values())
        assert (
            s["pages"]
            == db(tmp_path, "SELECT count(*) AS n FROM page WHERE host=?", s["host"])[0][
                "n"
            ]
        )
    assert [s["pages"] for s in doc["sites"]] == [3, 2]
    sync(monkeypatch, capsys)  # again: the same owner
    assert db(
        tmp_path, "SELECT host FROM page WHERE snapshot_id=2 AND url='https://a.dev/a'"
    ) == [{"host": "a.dev"}]


def test_a_page_whose_audit_failed_everywhere_keeps_the_hosts_findings(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    for u in (
        "/",
        "/a",
        "/b",
    ):  # no og:image on any page, and one icon that does not resolve
        w.table["https://a.dev" + u] = (
            200,
            good_page("https://a.dev" + u).replace(
                b'<meta property="og:image" content="https://a.dev/og.png">', b""
            ),
            HTMLH,
        )
    sync(monkeypatch, capsys)
    first = [x for x in codes_of(tmp_path, 1, "Page") if x[1] in cli.HOST_CODES]
    assert ("Page", "og-image-missing", "a.dev") in first
    today(1)
    for u in ("/", "/a", "/b"):
        w.table["https://a.dev" + u] = (503, b"down", HTMLH)
    w.table["https://a.dev/i.png"] = (503, b"down")
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3 and doc["sites"][0]["audit"] == {"fetched": 0, "incomplete": 3}
    assert [x for x in codes_of(tmp_path, 2, "Page") if x[1] in cli.HOST_CODES] == first
    assert not [x for x in codes_of(tmp_path, 2) if x[1] == "icon-none"]


# ---------------------------------------------------------------- stage 3b: changes, status, issues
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
                    cli.fnd(c, sev, "Page", where, f"text {finished}", "act")
                    for c, sev, where in (findings or {}).get(host, [])
                ],
            )
        conn.commit()
        return snap
    finally:
        conn.close()


T1, T2, T3 = "2026-11-01T08:00:00Z", "2026-11-10T08:00:00Z", "2026-11-16T08:00:00Z"


def changes(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "changes", *argv, "--json")
    return code, json.loads(out), err


def test_changes_reports_every_kind_once(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "Submitted and indexed", "b_known": 1}
    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/gone": ix,
                "/lost": ix,
                "/gain": {**ix, "g_indexed": 0, "g_state": "Discovered"},
                "/state": {"g_indexed": 0, "g_state": "Discovered"},
                "/bl": ix,
                "/bg": {"b_known": 0},
                "/st": {"status": 200, "title": "Same", "a_checked": "2026-11-10"},
                "/ti": {
                    "title": "Old title",
                    "canonical": "https://a.dev/ti",
                    "a_checked": "2026-11-10",
                },
                "/same": ix,
            },
            "b.dev": {"/": ix},
        },
        {
            "a.dev": [
                ("title-length", "warning", "a.dev/same"),
                ("canonical-missing", "info", "a.dev/ti"),
            ]
        },
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/lost": {
                    **ix,
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                },
                "/gain": ix,
                "/state": {"g_indexed": 0, "g_state": "Crawled - currently not indexed"},
                "/bl": {**ix, "b_known": 0},
                "/bg": {"b_known": 1},
                "/st": {"status": 404, "title": "Same", "a_checked": "2026-11-16"},
                "/ti": {
                    "title": "New title",
                    "canonical": "https://a.dev/other",
                    "a_checked": "2026-11-16",
                },
                "/same": ix,
                "/new": {
                    "g_indexed": 0,
                    "g_state": "URL is unknown to Google",
                    "b_known": 0,
                },
            },
            "b.dev": {"/": ix},
        },
        {
            "a.dev": [
                (
                    "title-length",
                    "warning",
                    "a.dev/same",
                ),  # same code + place, other text
                ("page-status", "error", "a.dev/st"),
            ]
        },
    )
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 1 and d["exit"] == 1 and d["worse"] is True
    assert (d["from"], d["to"]) == (
        {"id": 1, "finished": T2},
        {"id": 2, "finished": T3},
    )
    assert d["days"] == 6 and d["note"] is None
    assert [s["host"] for s in d["sites"]] == ["a.dev", "b.dev", ""]
    a = d["sites"][0]
    assert a["pages_added"] == [
        {
            "url": "https://a.dev/new",
            "google_indexed": 0,
            "google_state": "URL is unknown to Google",
            "bing_known": 0,
        }
    ]
    assert a["pages_removed"] == [{"url": "https://a.dev/gone"}]
    assert a["google_gained"] == [
        {"url": "https://a.dev/gain", "state": "Submitted and indexed"}
    ]
    assert a["google_lost"] == [
        {"url": "https://a.dev/lost", "state": "Crawled - currently not indexed"}
    ]
    assert a["google_state_changed"] == [
        {
            "url": "https://a.dev/state",
            "old": "Discovered",
            "new": "Crawled - currently not indexed",
        }
    ]
    assert a["bing_gained"] == [{"url": "https://a.dev/bg"}]
    assert a["bing_lost"] == [{"url": "https://a.dev/bl"}]
    assert a["status_changed"] == [{"url": "https://a.dev/st", "old": 200, "new": 404}]
    assert a["title_changed"] == [
        {"url": "https://a.dev/ti", "old": "Old title", "new": "New title"}
    ]
    assert a["canonical_changed"] == [
        {
            "url": "https://a.dev/ti",
            "old": "https://a.dev/ti",
            "new": "https://a.dev/other",
        }
    ]
    assert [(f["code"], f["where"]) for f in a["findings_appeared"]] == [
        ("page-status", "a.dev/st")
    ]
    assert [(f["code"], f["where"]) for f in a["findings_resolved"]] == [
        ("canonical-missing", "a.dev/ti")
    ]
    assert a["count"] == 12 and d["sites"][1]["count"] == 0
    assert d["counts"]["total"] == 12 and d["counts"]["sites"] == 1
    assert d["counts"]["google_lost"] == 1 and d["new_sites"] == d["gone_sites"] == []
    assert set(a["traffic"]) == {"google", "bing"}
    assert set(a["traffic"]["google"]) == {"impressions", "clicks"}


def test_changes_text_is_short_and_worst_news_first(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "Submitted and indexed", "b_known": 1}

    def t(i, c):
        return {"g_impressions": i, "g_clicks": c, "b_impressions": 5, "b_clicks": 1}

    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/gain": {**ix, "g_indexed": 0, **t(10, 2)},
                "/lost": ix,
                "/old": ix,
            },
            "b.dev": {"/": ix},
        },
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/gain": {**ix, **t(14, 3)},
                "/lost": {
                    **ix,
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                },
            },
            "b.dev": {"/": ix},
        },
        {"a.dev": [("page-status", "error", "a.dev/lost")]},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    lines = out.splitlines()
    assert code == 1
    assert lines[0] == (
        "changes from 2026-11-10 08:00 to 2026-11-16 08:00 UTC (6 days apart): 4 changes on 1 site"
    )
    body = [x.strip() for x in lines[2:]]
    assert body[0] == "a.dev"
    kinds = [x.split("  ")[0] for x in body[1:4]]
    assert kinds == ["Google lost", "removed", "new finding"]  # bad news first
    assert body[4].startswith("Google gained")
    assert (
        body[-1]
        == "traffic       Google impressions 10 -> 14 (+4), clicks 2 -> 3 (+1); Bing impressions 5 (same), clicks 1 (same)"
    )
    assert "b.dev" not in out  # a site without changes is left out


def test_changes_nothing_changed_is_one_line_and_exit_0(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1, "g_state": "ok", "title": "T", "status": 200}
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/")]},
    )
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/")]},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0
    assert out.splitlines() == [
        "changes from 2026-11-10 08:00 to 2026-11-16 08:00 UTC (6 days apart): nothing changed"
    ]


def test_a_value_missing_on_one_side_is_not_a_change(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/a": {},  # nothing known yet
                "/b": {
                    "status": 200,
                    "title": "T",
                    "canonical": "c",
                    "g_indexed": 1,
                    "g_state": "s",
                    "b_known": 1,
                },
            }
        },
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/a": {
                    "g_indexed": 0,
                    "g_state": "x",
                    "b_known": 0,
                    "status": 500,
                    "title": "N",
                    "canonical": "d",
                },
                "/b": {},  # the lookups failed or the engine is not connected
            }
        },
    )
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["counts"]["total"] == 0 and d["worse"] is False


def test_a_new_page_is_added_once_and_not_gained_and_a_removed_one_once(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/old": {"g_indexed": 1, "b_known": 1}}})
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/new": {
                    "g_indexed": 1,
                    "g_state": "Submitted and indexed",
                    "b_known": 1,
                }
            }
        },
    )
    code, d, _ = changes(monkeypatch, capsys)
    a = d["sites"][0]
    assert code == 0 and d["counts"]["total"] == 2
    assert (
        a["pages_added"][0]["google_indexed"] == 1
        and a["pages_added"][0]["bing_known"] == 1
    )
    assert (
        a["google_gained"]
        == a["bing_gained"]
        == a["google_lost"]
        == a["bing_lost"]
        == []
    )
    assert a["pages_removed"] == [{"url": "https://a.dev/old"}]


@pytest.mark.parametrize(
    "old, new, finding, code",
    [
        ({"g_indexed": 1}, {"g_indexed": 0}, None, 1),
        ({"b_known": 1}, {"b_known": 0}, None, 1),
        ({"status": 200}, {"status": 500}, None, 1),
        ({"status": 301}, {"status": 200}, None, 0),
        ({"status": 404}, {"status": 410}, None, 0),
        ({"g_indexed": 0}, {"g_indexed": 1}, None, 0),
        ({}, {}, ("title-length", "warning"), 1),
        ({}, {}, ("page-status", "error"), 1),
        ({}, {}, ("canonical-missing", "info"), 0),
        ({"title": "a"}, {"title": "b"}, None, 0),
    ],
)
def test_changes_exit_1_only_when_something_got_worse(
    cfg, monkeypatch, capsys, tmp_path, old, new, finding, code
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {**old, "a_checked": "2026-11-10"}}})
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": {**new, "a_checked": "2026-11-16"}}},
        {"a.dev": [(finding[0], finding[1], "a.dev/")]} if finding else None,
    )
    got, d, _ = changes(monkeypatch, capsys)
    assert got == code and d["exit"] == code and d["worse"] is bool(code)


def test_changes_since_a_number_of_days_or_a_date(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    for t, title in ((T1, "one"), (T2, "two"), (T3, "three")):
        put_snapshot(
            tmp_path, t, {"a.dev": {"/": {"title": title, "a_checked": t[:10]}}}
        )

    def base(*argv):
        code, d, _ = changes(monkeypatch, capsys, *argv)
        return (
            code,
            d["from"]["id"],
            d["to"]["id"],
            d["note"],
            d["sites"][0]["title_changed"][0]["old"],
        )

    assert base() == (0, 2, 3, None, "two")
    assert base("--since", "7")[1:3] == (1, 3)  # the 10th is only 6 days older
    assert base("--since", "6")[1:3] == (2, 3)
    assert base("--since", "5")[1:3] == (2, 3)
    assert base("--since", "2026-11-05")[1:3] == (1, 3)
    assert base("--since", "2026-11-10")[1:3] == (2, 3)  # finished on that day
    assert base("--since", "2026-11-09")[1:3] == (1, 3)
    # none that old: the oldest one, and it says so
    code, d, _ = changes(monkeypatch, capsys, "--since", "30")
    assert d["from"]["id"] == 1 and "oldest" in d["note"]
    code, d, _ = changes(monkeypatch, capsys, "--since", "2026-10-01")
    assert d["from"]["id"] == 1 and "oldest" in d["note"]
    out = run_cli(monkeypatch, capsys, "changes", "--since", "30")[1]
    assert out.splitlines()[0].startswith("no snapshot is as old as 30")
    code, out, err = run_cli(monkeypatch, capsys, "changes", "--since", "soon")
    assert code == 2 and "number of days or a date" in err


def test_changes_with_one_snapshot_or_none_has_nothing_to_compare(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0 and "no snapshot yet" in out
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["to"] is None and d["from"] is None and d["sites"] == []
    put_snapshot(tmp_path, T3, {"a.dev": {"/": {}}})
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0 and "nothing to compare with yet" in out
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["from"] is None and d["to"] == {"id": 1, "finished": T3}
    assert d["worse"] is False and d["counts"]["total"] == 0


def two_syncs(cfg, monkeypatch, capsys, tmp_path, today, lose="/a"):
    """A first snapshot, then one a day later in which `lose` is no longer indexed in Google."""
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    today(1)
    w.answers = {
        f"https://a.dev{lose}": indexed(
            f"https://a.dev{lose}", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    return w


def test_sync_prints_the_changes_and_exits_1_when_something_got_worse(
    cfg, monkeypatch, capsys, tmp_path, today
):
    two_syncs(cfg, monkeypatch, capsys, tmp_path, today)
    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert code == 1
    assert "snapshot 2 finished" in out
    tail = out[out.index("changes from") :]
    assert "2 changes on 1 site" in tail and "Google lost   a.dev/a" in tail
    assert "(Crawled - currently not indexed)" in tail
    # the same text `changes` prints for the same two snapshots
    again = run_cli(monkeypatch, capsys, "changes")[1]
    assert again == tail


def test_sync_json_has_a_changes_object_and_the_first_sync_has_nothing_to_compare(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 0 and doc["changes"]["from"] is None
    assert doc["changes"]["to"]["id"] == 1 and doc["changes"]["worse"] is False
    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert code == 0 and "nothing changed" in out  # a second run the same day


def test_sync_exit_codes_3_beats_1_beats_0(cfg, monkeypatch, capsys, tmp_path, today):
    w = two_syncs(cfg, monkeypatch, capsys, tmp_path, today)
    code, doc, _ = sync(monkeypatch, capsys)
    assert (
        code == 1
        and doc["changes"]["counts"]["google_lost"] == 1
        and doc["errors"] == []
    )
    today(2)
    w.lookup_fail = {"https://a.dev/b": 500}  # a failure, and nothing new got worse
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3 and doc["changes"]["worse"] is False
    today(3)
    w.answers["https://a.dev/b"] = indexed(
        "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
    )
    code, doc, _ = sync(monkeypatch, capsys)
    assert code == 3 and doc["changes"]["worse"] is True  # both: 3 wins


def status(monkeypatch, capsys, *argv):
    code, out, err = run_cli(monkeypatch, capsys, "status", *argv, "--json")
    return code, json.loads(out), err


def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the network was used")

    monkeypatch.setattr(cli.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(cli, "gsc", refuse)


def test_status_one_screen_from_the_latest_snapshot(
    cfg, monkeypatch, capsys, tmp_path, today
):
    two_syncs(cfg, monkeypatch, capsys, tmp_path, today)
    run_cli(monkeypatch, capsys, "sync")
    no_network(monkeypatch)
    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"]["id"] == 2 and d["unfinished"] is None
    through = str(D0 + datetime.timedelta(days=1 - 3))  # the second sync ran a day later
    assert d["through"] == {"google": through, "bing": through}
    assert d["not_connected"] == []
    (row,) = d["sites"]
    assert (row["host"], row["pages"]) == ("a.dev", 3)
    assert (row["google_indexed"], row["google_looked_up"]) == (2, 3)
    assert (row["bing_known"], row["bing_looked_up"]) == (3, 3)
    assert (row["google_impressions"], row["google_clicks"]) == (10, 2)
    assert (row["bing_impressions"], row["bing_clicks"]) == (5, 1)
    assert d["total"]["pages"] == 3 and d["total"]["google_impressions"] == 10
    assert d["google_not_indexed"] == [
        {"url": "https://a.dev/a", "state": "Crawled - currently not indexed"}
    ]
    assert d["bing_unknown"] == []
    assert row["findings"]["warning"] >= 1
    code, out, _ = run_cli(monkeypatch, capsys, "status")
    lines = out.splitlines()
    assert code == 0
    assert re.match(r"snapshot 2 taken .* UTC \((just now|.+ ago)\); ", lines[0])
    assert "Google traffic to 2026-11-14, Bing traffic to 2026-11-14" in lines[0]
    assert "not connected" not in lines[0]
    assert any(x.startswith("|a.dev") and "2/3" in x for x in lines)
    assert any(x.startswith("|total") for x in lines)
    assert "not indexed in Google (1):" in out
    assert "a.dev/a  Crawled - currently not indexed" in out
    assert "unknown to Bing" not in out


def test_status_with_one_engine_not_connected(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(cli, "bing_connected", lambda: False)
    assert sync(monkeypatch, capsys)[0] == 0
    no_network(monkeypatch)
    code, d, _ = status(monkeypatch, capsys)
    assert d["not_connected"] == ["bing"] and d["through"]["bing"] is None
    assert d["sites"][0]["bing_known"] == 0 and d["sites"][0]["bing_looked_up"] == 0
    assert d["sites"][0]["bing_impressions"] is None and d["bing_unknown"] == []
    out = run_cli(monkeypatch, capsys, "status")[1]
    assert "Bing traffic to -; Bing not connected" in out.splitlines()[0]
    assert "Google not connected" not in out


def test_status_says_when_the_newest_snapshot_is_unfinished(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync(monkeypatch, capsys)
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-17T08:00:00Z')")
    conn.commit()
    conn.close()
    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"]["id"] == 1 and d["unfinished"] == 2
    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert out[0] == (
        "snapshot 2 was interrupted; showing the latest finished one. Run indexwatch sync to continue."
    )
    assert out[1].startswith("snapshot 1 taken ")


def test_status_with_no_snapshot_at_all(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    no_network(monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys, "status")
    assert code == 0 and out.startswith("no snapshot yet. Run: indexwatch sync")
    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"] is None and d["exit"] == 0


def test_status_cuts_the_lists_at_ten_lines(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    gone = {
        "g_indexed": 0,
        "g_state": "Discovered - currently not indexed",
        "b_known": 0,
    }
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {f"/{n:02d}": gone for n in range(12)}
            | {"/ok": {"g_indexed": 1, "b_known": 1}}
        },
    )
    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    i = out.index("not indexed in Google (12):")
    assert out[i + 1 : i + 10] == [
        f"  a.dev/{n:02d}  Discovered - currently not indexed" for n in range(9)
    ]
    assert out[i + 10] == "  and 3 more"
    j = out.index("unknown to Bing (12):")
    assert out[j + 10] == "  and 3 more" and len(out[j:]) == 11
    code, d, _ = status(monkeypatch, capsys)
    assert len(d["google_not_indexed"]) == len(d["bing_unknown"]) == 12  # JSON is whole


def test_issues_reads_the_stored_findings_without_network(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1}
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/old")]},
    )
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": page}, "b.dev": {"/": page}},
        {
            "a.dev": [("title-length", "warning", "a.dev/x")],
            "b.dev": [
                ("page-status", "error", "b.dev/y"),
                ("lang-missing", "info", "b.dev/z"),
            ],
        },
    )
    no_network(monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)
    assert code == 1 and d["exit"] == 1
    assert d["snapshot"] == {"id": 2, "started": T3, "finished": T3}
    assert [(x["severity"], x["where"]) for x in d["findings"]] == [
        ("error", "b.dev/y"),
        ("warning", "a.dev/x"),
        ("info", "b.dev/z"),
    ]
    assert d["counts"] == {"error": 1, "warning": 1, "info": 1}
    assert all(
        {"code", "severity", "source", "where", "finding", "action"} <= x.keys()
        for x in d["findings"]
    )
    argv = ("issues", "--site", "https://a.dev/", "--json")
    code, out, _ = run_cli(monkeypatch, capsys, *argv)
    assert code == 0 and [x["where"] for x in json.loads(out)["findings"]] == ["a.dev/x"]
    code, out, err = run_cli(monkeypatch, capsys, "issues", "--site", "x.dev")
    assert code == 2 and "x.dev is not in snapshot 2" in err
    out = run_cli(monkeypatch, capsys, "issues")[1]
    assert out.startswith("findings of snapshot 2, finished 2026-11-16 08:00 UTC")
    assert "b.dev/y" in out and "a.dev/old" not in out


@pytest.mark.parametrize("off", ["bing", "google"])
def test_issues_shows_an_engine_that_was_not_connected_as_one_info_line(
    cfg, monkeypatch, capsys, tmp_path, today, off
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(cli, f"{off}_connected", lambda: False)
    sync(monkeypatch, capsys)
    monkeypatch.setattr(
        cli, "bing_connected", lambda: True
    )  # now both are, the snapshot still says
    monkeypatch.setattr(cli, "google_connected", lambda: True)
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    got = [
        x for x in json.loads(out)["findings"] if x["code"].endswith("-not-connected")
    ]
    assert [(x["code"], x["severity"]) for x in got] == [
        (f"{off}-not-connected", "info")
    ]
    assert code == 0


def test_issues_with_no_snapshot(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 0 and out.startswith("no snapshot yet")
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)
    assert code == 0 and d["snapshot"] is None and d["findings"] == []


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


def test_a_resumed_run_has_the_findings_of_the_pages_the_interrupted_run_inspected(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync(monkeypatch, capsys)
    assert google_places(tmp_path, 1) == set()
    today(1)
    w.forget()
    w.answers = {
        "https://a.dev/": indexed(
            "https://a.dev/", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    def stop_after_the_first(seconds):  # inspect_urls sleeps after saving each URL
        if len(w.inspected) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", stop_after_the_first)
    code, _, _ = sync(monkeypatch, capsys)
    assert code == 130
    # the interrupted run stored the finding in the same commit as the values
    assert not_indexed(tmp_path, 2) == {"a.dev/"}
    assert google_places(tmp_path, 2) == {"a.dev/"}
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    w.forget()
    code, doc, _ = sync(monkeypatch, capsys)
    assert doc["resumed"] is True and doc["snapshot"] == 2
    assert "https://a.dev/" not in w.inspected  # not asked again, the old process had it
    assert not_indexed(tmp_path, 2) == {"a.dev/"}
    assert google_places(tmp_path, 2) == {
        "a.dev/"
    }  # the old bug: the previous finding (none) was used
    assert code == 1 and doc["changes"]["counts"]["google_lost"] == 1


def test_a_page_not_looked_up_keeps_the_previous_findings_with_its_values(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 1\n")
    w = World(monkeypatch)
    w.answers = {
        u: indexed(u, "Soft 404", "NEUTRAL")
        for u in ("https://a.dev/", "https://a.dev/a")
    }
    sync(monkeypatch, capsys)  # the budget lets one page through: "/"
    assert not_indexed(tmp_path, 1) == google_places(tmp_path, 1) == {"a.dev/"}
    today(1)
    w.forget()
    sync(
        monkeypatch, capsys
    )  # never inspected pages come first: "/a"; "/" is not asked again
    assert w.inspected == ["https://a.dev/a"]
    assert pages_of(tmp_path, 2)["/"]["g_checked"] == str(D0)
    assert (
        not_indexed(tmp_path, 2) == google_places(tmp_path, 2) == {"a.dev/", "a.dev/a"}
    )


def test_a_new_page_copies_the_google_findings_of_the_row_it_copies(tmp_path):
    conn = store.open_db(tmp_path)
    s1, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    x = "https://a.dev/x"
    store.set_pages(conn, s1, "a.dev", {x: ""})
    store.update_page(conn, s1, x, g_indexed=0, g_checked="2026-11-01")
    keep = cli.fnd("google-not-indexed", "warning", "Google", "a.dev/x", "s", "a")
    sitemap = cli.fnd("google-sitemap-errors", "error", "Google", "a.dev/x", "s", "a")
    other = cli.fnd("title-length", "warning", "Page", "a.dev/x", "s", "a")
    store.replace_findings(conn, s1, "a.dev", [keep, sitemap, other])
    store.finish_snapshot(conn, s1, "2026-11-01T00:01:00Z")
    s2, _ = store.open_snapshot(conn, "2026-11-02T00:00:00Z")
    store.set_pages(conn, s2, "a.dev", {x: ""})
    assert [f["code"] for f in store.get_findings(conn, s2)] == ["google-not-indexed"]
    store.set_pages(conn, s2, "a.dev", {x: ""})  # again (a resume): not copied twice
    assert len(store.get_findings(conn, s2)) == 1
    store.replace_url_findings(
        conn, s2, "a.dev", "a.dev/x", []
    )  # a new lookup replaces them
    assert store.get_findings(conn, s2) == []
    conn.close()


def test_no_arguments_shows_the_status_when_there_is_a_snapshot(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync(monkeypatch, capsys)
    no_network(monkeypatch)
    code, home, _ = run_cli(monkeypatch, capsys)
    assert code == 0
    assert home == run_cli(monkeypatch, capsys, "status")[1]
    code, out, _ = run_cli(monkeypatch, capsys, "--json")
    d = json.loads(out)
    assert code == 0 and d["command"] == "status" and d["snapshot"]["id"] == 1


def test_no_arguments_without_a_snapshot_says_how_to_start(
    bare_env, cfg, monkeypatch, capsys, tmp_path
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    no_network(monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys)
    assert code == 0
    order = (
        "indexwatch check example.com",
        "indexwatch connect bing",
        "indexwatch connect google",
        "indexwatch doctor",
        "indexwatch sync",
    )
    steps = [out.find(x) for x in order]
    assert min(steps) >= 0 and steps == sorted(
        steps
    )  # in the order a new user takes them
    assert "BING_API_KEY" in out and "property" not in out
    code, out, _ = run_cli(monkeypatch, capsys, "--json")
    assert code == 0 and json.loads(out)["snapshot"] is None


@pytest.mark.parametrize(
    "argv",
    [["visibility"], ["report"], ["audit"], ["lastmod"], ["google", "index"]],
)
def test_the_old_commands_are_gone(monkeypatch, capsys, argv):
    code, _, err = run_cli(monkeypatch, capsys, *argv)
    assert code == 2 and "invalid choice" in err


# ---------------------------------------------------------------- the reviewed defects
def finding(code, where, severity="warning", text="text"):
    return {"code": code, "where": where, "severity": severity, "finding": text}


def test_findings_are_matched_with_multiplicity_and_severity():
    """Item 1."""
    a, b = (
        finding("icon-broken", "a.dev", text="1 of 2"),
        finding("icon-broken", "a.dev"),
    )
    d = cli.diff_findings([a, b], [b])
    assert (len(d["findings_resolved"]), d["findings_appeared"]) == (1, [])
    d = cli.diff_findings([b], [a, b])
    assert (d["findings_resolved"], len(d["findings_appeared"])) == ([], 1)
    d = cli.diff_findings([b], [finding("icon-broken", "a.dev", "error")])
    assert [x["severity"] for x in d["findings_resolved"]] == ["warning"]
    assert [x["severity"] for x in d["findings_appeared"]] == ["error"]
    d = cli.diff_findings([a], [finding("icon-broken", "a.dev", text="other 99")])
    assert d == {
        "findings_appeared": [],
        "findings_resolved": [],
    }  # the text never matters


def test_read_commands_create_nothing(bare_env, cfg, monkeypatch, capsys, tmp_path):
    """Item 4: no directory, file or schema; a missing database is no snapshot yet."""
    conf(cfg, tmp_path)
    monkeypatch.setattr(cli, "has_terminal", lambda: False)
    for argv in (("status",), ("changes",), ("issues",), ("sites",), (), ("ui",)):
        code, out, _ = run_cli(monkeypatch, capsys, *argv)
        assert code == 0 and not (tmp_path / "data").exists(), argv
    assert "no snapshot yet" in run_cli(monkeypatch, capsys, "status")[1]


def test_read_commands_work_on_a_read_only_data_directory(
    bare_env, cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {}}})
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": {}}},
        {"a.dev": [("page-status", "error", "a.dev/")]},
    )
    folder = tmp_path / "data"
    before = sorted(x.name for x in folder.iterdir())
    folder.chmod(0o500)
    try:
        for argv, code in (
            (("status",), 0),
            (("changes",), 1),
            (("issues",), 1),
            (("sites",), 0),
        ):
            got, out, err = run_cli(monkeypatch, capsys, *argv)
            assert got == code and out and "cannot" not in err, argv
        assert sorted(x.name for x in folder.iterdir()) == before
    finally:
        folder.chmod(0o700)


def test_a_removed_canonical_or_title_is_a_change_when_both_were_audited(
    cfg, monkeypatch, capsys, tmp_path
):
    """Item 5: no canonical tag is a value; a page never audited is still not compared."""
    conf(cfg, tmp_path)
    old = {
        "status": 200,
        "title": "T",
        "canonical": "https://a.dev/x",
        "a_checked": "2026-11-10",
    }
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/x": old, "/n": {"title": "T"}, "/up": {**old, "canonical": None}}},
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/x": {
                    **old,
                    "canonical": None,
                    "title": None,
                    "a_checked": "2026-11-16",
                },
                "/n": {"title": None},
                "/up": {**old, "a_checked": "2026-11-16"},
            }
        },
    )
    code, d, _ = changes(monkeypatch, capsys)
    s = d["sites"][0]
    assert [(e["url"], e["new"]) for e in s["canonical_changed"]] == [
        ("https://a.dev/up", "https://a.dev/x"),
        ("https://a.dev/x", None),
    ]
    assert [e["url"] for e in s["title_changed"]] == ["https://a.dev/x"]


def traffic_pages(old, new):
    return (
        {"/": {"g_impressions": old[0], "g_clicks": old[1]}},
        {"/": {"g_impressions": new[0], "g_clicks": new[1]}},
    )


def test_changes_prints_a_site_traffic_line_exactly_when_traffic_differs(
    cfg, monkeypatch, capsys, tmp_path
):
    """Items 10: all four kinds of site, and the human text."""
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "ok"}
    put_snapshot(
        tmp_path,
        T2,
        {
            "both.dev": {"/": {**ix, "g_impressions": 10, "g_clicks": 1}, "/gone": ix},
            "only.dev": {"/": {"g_impressions": 5, "g_clicks": 0}},
            "pages.dev": {"/": {**ix, "g_impressions": 3, "g_clicks": 0}, "/gone": ix},
            "quiet.dev": {"/": {"g_impressions": 1, "g_clicks": 1}},
        },
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "both.dev": {"/": {**ix, "g_impressions": 14, "g_clicks": 1}},
            "only.dev": {"/": {"g_impressions": 9, "g_clicks": 0}},
            "pages.dev": {"/": {**ix, "g_impressions": 3, "g_clicks": 0}},
            "quiet.dev": {"/": {"g_impressions": 1, "g_clicks": 1}},
            "new.dev": {"/": {**ix}},
        },
    )
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    lines = [x.strip() for x in out.splitlines()]
    assert lines[0].endswith("2 changes on 2 sites")
    blocks = {}
    for x in lines[1:]:
        if x and not x.startswith("sites new"):
            blocks.setdefault(x if "  " not in x else list(blocks)[-1], []).append(x)
    assert list(blocks) == ["both.dev", "only.dev", "pages.dev"]
    assert any(
        x.startswith("traffic") and "impressions 10 -> 14 (+4)" in x
        for x in blocks["both.dev"]
    )
    assert [x.split("  ")[0] for x in blocks["only.dev"][1:]] == ["traffic"]
    assert not any(x.startswith("traffic") for x in blocks["pages.dev"])
    assert "quiet.dev" not in out
    assert lines[-1] == "sites new in the later snapshot, not compared: new.dev"


def test_changes_header_when_only_traffic_moved(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    old, new = traffic_pages((5, 0), (9, 0))
    put_snapshot(tmp_path, T2, {"a.dev": old})
    put_snapshot(tmp_path, T3, {"a.dev": new})
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert (
        code == 0 and "no page or finding changes, only traffic" in out.splitlines()[0]
    )
    assert "Google impressions 5 -> 9 (+4)" in out


def test_since_is_checked_before_the_history_is(cfg, monkeypatch, capsys, tmp_path):
    """Item 11."""
    conf(cfg, tmp_path)
    for argv in (("--since", "garbage"), ("--since", "2026-13-45"), ("--since", "-3")):
        assert run_cli(monkeypatch, capsys, "changes", *argv)[0] == 2
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {}}})
    code, _, err = run_cli(monkeypatch, capsys, "changes", "--since", "garbage")
    assert code == 2 and "--since takes" in err
    assert run_cli(monkeypatch, capsys, "changes", "--since", "7")[0] == 0


def test_sync_goes_on_when_the_google_client_cannot_be_used(
    cfg, monkeypatch, capsys, tmp_path, today
):
    """Item 14: a revoked login is a failure of this run, not the end of it."""
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    assert sync(monkeypatch, capsys)[0] == 0
    today(2)

    def revoked(write=False):
        cli.die(
            "the stored Google login has expired or was withdrawn.\nLog in again with: indexwatch connect google --oauth CLIENT_SECRETS"
        )

    monkeypatch.setattr(cli, "gsc", revoked)
    capsys.readouterr()
    code, doc, err = sync(monkeypatch, capsys, "--fresh")
    assert code == 3 and doc["snapshot"] == 2
    assert any("indexwatch connect google again" in x for x in doc["errors"])
    snaps = db(tmp_path, "SELECT finished FROM snapshot ORDER BY id")
    assert all(x["finished"] for x in snaps)
    a = pages_of(tmp_path, 2)["/a"]
    assert a["g_indexed"] == 1 and a["g_checked"] == str(D0)  # the old values stay
    assert a["b_checked"] == str(D0 + datetime.timedelta(days=2))  # Bing went on
    assert w.lookups()


def test_the_suite_never_uses_the_developers_own_home():
    home = Path("~").expanduser()
    assert "pytest" in str(home) and not (home / ".config" / "indexwatch").exists()
    assert not any(os.environ.get(v) for v in ("BING_API_KEY", "INDEXWATCH_CONFIG"))
