"""robots.txt and sitemap reading: sitemaps_of, parse_sitemap, sitemap_urls."""

import gzip
import json
import time
import urllib.error
import urllib.request

import pytest
from helpers import (
    HTML,
    HTMLH,
    KEY,
    FakeResp,
    fake_net,
    fx,
    http_error,
    idx,
    run_cli,
    serve,
    sev,
    urlset,
    world,
)

import indexwatch
from indexwatch import audit, bing_api, engines, output, submit, urltools, web

pytestmark = pytest.mark.usefixtures("engines_connected")

NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


# ---------------------------------------------------------------- parse_sitemap
@pytest.mark.parametrize(
    "xml",
    [
        "<ns0:urlset xmlns:ns0='http://www.sitemaps.org/schemas/sitemap/0.9'>"
        "<ns0:url><ns0:loc>https://a.dev/x</ns0:loc><ns0:lastmod>2026-01-02</ns0:lastmod></ns0:url></ns0:urlset>",
        f"<urlset {NS}><url><loc><![CDATA[https://a.dev/x]]></loc><lastmod>2026-01-02</lastmod></url></urlset>",
        f'<urlset {NS}><url id="1"><loc>https://a.dev/x</loc><lastmod>2026-01-02</lastmod></url></urlset>',
        f"<urlset {NS}><url><loc>https://a.dev/x</loc><changefreq>daily</changefreq>"
        "<lastmod>2026-01-02</lastmod></url></urlset>",
        f"<urlset {NS} xmlns:image='http://www.google.com/schemas/sitemap-image/1.1'><url><image:image>"
        "<image:loc>https://a.dev/i.png</image:loc></image:image><loc>https://a.dev/x</loc>"
        "<lastmod>2026-01-02</lastmod></url></urlset>",
        f"<urlset {NS}><!-- <url><loc>https://a.dev/old</loc></url> -->"
        "<url><loc>https://a.dev/x</loc><lastmod>2026-01-02</lastmod></url></urlset>",
        f'\ufeff<?xml version="1.0" encoding="UTF-8"?>\n<urlset {NS}><url><loc>https://a.dev/x</loc>'
        "<lastmod>2026-01-02</lastmod></url></urlset>",
    ],
)
def test_parse_sitemap_reads_valid_xml_by_local_name(xml):
    assert web.parse_sitemap(xml) == [("https://a.dev/x", "2026-01-02")]


def test_parse_sitemap_reads_index_entries_by_tag():
    xml = idx("https://a.dev/1.xml", "https://a.dev/2.xml")
    assert web.parse_sitemap(xml) == []
    assert web.parse_sitemap(xml, "sitemap") == [
        ("https://a.dev/1.xml", ""),
        ("https://a.dev/2.xml", ""),
    ]


@pytest.mark.parametrize("decl", ["<!DOCTYPE urlset>", '<!ENTITY a "b">'])
def test_parse_sitemap_refuses_doctype_and_entities(decl):
    xml = f"<?xml version='1.0'?>{decl}<urlset><url><loc>https://a.dev/x</loc></url></urlset>"
    with pytest.raises(ValueError, match="DOCTYPE or ENTITY"):
        web.parse_sitemap(xml)


def test_parse_sitemap_does_not_expand_entities():
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY a "https://a.dev/&b;"><!ENTITY b "x">]>'
        "<urlset><url><loc>&a;</loc></url></urlset>"
    )
    with pytest.raises(ValueError):
        web.parse_sitemap(bomb)


def test_parse_sitemap_of_text_that_is_not_xml_is_an_error():
    with pytest.raises(ValueError, match="not valid XML"):
        web.parse_sitemap(
            "<urlset><url><loc>https://a.dev/?a=1&b=2</loc></url></urlset>"
        )
    assert web.parse_sitemap("  ") == []


@pytest.mark.parametrize(
    "loc",
    [
        "http://a.dev/my page",
        "http://a.dev/p&#10;http://evil.example/x",
        "http://a.dev/a&#9;b",
        "http://a.dev/a&#127;b",
        "/relative",
        "ftp://a.dev/x",
        "file:///etc/passwd",
        "",
    ],
)
def test_parse_sitemap_leaves_out_locs_that_are_no_clean_http_address(loc):
    skipped = []
    xml = f"<urlset><url><loc>{loc}</loc></url><url><loc>https://a.dev/ok</loc></url></urlset>"
    assert web.parse_sitemap(xml, skipped=skipped) == [("https://a.dev/ok", "")]
    assert len(skipped) == 1


# ---------------------------------------------------------------- sitemap_urls
def test_sitemap_urls_reads_a_namespace_prefixed_sitemap(cfg, monkeypatch):
    cfg("")
    xml = (
        "<ns0:urlset xmlns:ns0='http://www.sitemaps.org/schemas/sitemap/0.9'>"
        "<ns0:url><ns0:loc>https://a.dev/x</ns0:loc></ns0:url></ns0:urlset>"
    )
    fake_net(monkeypatch, {"https://a.dev/s.xml": (200, {}, xml)})

    assert web.sitemap_urls("https://a.dev/s.xml") == [("https://a.dev/x", "")]
    assert output.FAILS == []


def test_sitemap_urls_reports_bad_locs_and_marks_the_sitemap_failed(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/s.xml": (
                200,
                {},
                urlset("https://a.dev/ok", "http://a.dev/my page", "/rel"),
            )
        },
    )

    failed = []
    assert web.sitemap_urls("https://a.dev/s.xml", failed) == [("https://a.dev/ok", "")]
    assert failed == ["https://a.dev/s.xml"]
    assert output.FAILS == [
        "sitemap https://a.dev/s.xml: 2 addresses left out, they are not http(s) URLs without spaces"
    ]


def test_sitemap_of_only_bad_locs_is_one_failure_not_two(cfg, monkeypatch):
    cfg("")
    fake_net(monkeypatch, {"https://a.dev/s.xml": (200, {}, urlset("/rel"))})
    failed = []
    assert web.sitemap_urls("https://a.dev/s.xml", failed) == []
    assert failed == ["https://a.dev/s.xml"] and len(output.FAILS) == 1


def test_sitemap_urls_names_a_doctype_and_invalid_xml(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/d.xml": (200, {}, "<!DOCTYPE urlset><urlset/>"),
            "https://a.dev/b.xml": (200, {}, "<urlset><url>"),
        },
    )

    failed = []
    assert web.sitemap_urls("https://a.dev/d.xml", failed) == []
    assert web.sitemap_urls("https://a.dev/b.xml", failed) == []
    assert failed == ["https://a.dev/d.xml", "https://a.dev/b.xml"]
    assert "DOCTYPE or ENTITY" in output.FAILS[0] and "not valid XML" in output.FAILS[1]


def test_sitemap_over_the_size_cap_is_a_failure_not_a_complete_list(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(web, "SITEMAP_MAX", 2_000)
    body = urlset(*[f"https://a.dev/p{n}" for n in range(100)]).encode()
    assert len(body) > 2_000
    serve(monkeypatch, {"https://a.dev/s.xml": body})

    failed = []
    assert web.sitemap_urls("https://a.dev/s.xml", failed) == []
    assert failed == ["https://a.dev/s.xml"]
    assert any("over 50 MB" in x for x in output.FAILS)


def test_a_page_over_the_page_cap_is_still_cut_silently(cfg, monkeypatch):
    cfg("")
    serve(monkeypatch, {"https://a.dev/big": (200, b"a" * 6_000_000, HTMLH)})
    assert len(web.fetch_full("https://a.dev/big")[3]) == web.PAGE_MAX
    assert output.FAILS == []


def test_sitemap_index_that_lists_itself_is_one_loop_and_urls_count_once(
    cfg, monkeypatch
):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/self.xml": (
                200,
                {},
                idx("https://a.dev/self.xml", "https://a.dev/leaf.xml"),
            ),
            "https://a.dev/leaf.xml": (200, {}, urlset("https://a.dev/")),
        },
    )

    failed = []
    assert web.sitemap_urls("https://a.dev/self.xml", failed) == [("https://a.dev/", "")]
    assert output.FAILS == [
        "sitemap https://a.dev/self.xml: index lists https://a.dev/self.xml, which is above it: a loop"
    ]
    assert failed == []  # everything else was read


def test_sitemap_listed_by_two_indexes_is_read_once(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://a.dev/i.xml": (
                200,
                {},
                idx("https://a.dev/a.xml", "https://a.dev/b.xml"),
            ),
            "https://a.dev/a.xml": (200, {}, idx("https://a.dev/leaf.xml")),
            "https://a.dev/b.xml": (200, {}, idx("https://a.dev/leaf.xml")),
            "https://a.dev/leaf.xml": (200, {}, urlset("https://a.dev/x")),
        },
    )

    assert web.sitemap_urls("https://a.dev/i.xml") == [("https://a.dev/x", "")]
    assert output.FAILS == []


def test_sitemap_listed_by_a_parent_and_its_child_index_is_read_once(cfg, monkeypatch):
    cfg("")
    fetched = []
    table = {
        "https://a.dev/i.xml": idx("https://a.dev/c1.xml", "https://a.dev/c2.xml"),
        "https://a.dev/c1.xml": idx("https://a.dev/c2.xml"),
        "https://a.dev/c2.xml": urlset("https://a.dev/p1"),
    }

    def ff(url, **kw):
        fetched.append(url)
        return 200, url, {}, table[url]

    monkeypatch.setattr(web, "fetch_full", ff)
    assert web.sitemap_urls("https://a.dev/i.xml") == [("https://a.dev/p1", "")]
    assert fetched.count("https://a.dev/c2.xml") == 1
    assert output.FAILS == []


def test_sitemap_index_past_the_depth_limit_says_so(cfg, monkeypatch):
    cfg("")
    t = {
        f"https://a.dev/i{n}": (200, {}, idx(f"https://a.dev/i{n + 1}"))
        for n in range(4)
    }
    t["https://a.dev/i4"] = (200, {}, urlset("https://a.dev/deep"))
    fake_net(monkeypatch, t)

    failed = []
    assert web.sitemap_urls("https://a.dev/i0", failed) == []
    assert output.FAILS == [
        "sitemap https://a.dev/i2: index nested deeper than 2 levels, not read"
    ]
    assert failed == ["https://a.dev/i2"]


# ---------------------------------------------------------------- a guessed /sitemap.xml
def test_guessed_sitemap_answered_with_a_page_is_no_sitemap(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {"https://a.dev/sitemap.xml": (200, HTMLH, "<!doctype html><html></html>")},
    )

    failed = []
    assert web.sitemap_urls("https://a.dev/sitemap.xml", failed, optional=True) is None
    assert output.FAILS == [] and failed == []
    assert (
        web.sitemap_urls("https://a.dev/sitemap.xml", failed) == []
    )  # declared: a failure
    assert failed == ["https://a.dev/sitemap.xml"]


def test_guessed_sitemap_with_a_prefixed_root_is_read(cfg, monkeypatch):
    cfg("")
    xml = (
        "<s:urlset xmlns:s='x'><s:url><s:loc>https://a.dev/x</s:loc></s:url></s:urlset>"
    )
    fake_net(monkeypatch, {"https://a.dev/sitemap.xml": (200, {}, xml)})

    assert web.sitemap_urls("https://a.dev/sitemap.xml", optional=True) == [
        ("https://a.dev/x", "")
    ]


def test_check_site_whose_server_answers_every_path_with_a_page_has_no_sitemap(
    bare_env, monkeypatch, capsys
):
    t = world(["/"], robots="User-agent: *\n", sitemap=False)
    t["https://a.dev/sitemap.xml"] = (200, b"<!doctype html><html></html>", HTMLH)
    serve(monkeypatch, t)

    code, out, _ = run_cli(monkeypatch, capsys, "check", "https://a.dev", "--json")
    doc = json.loads(out)
    (site,) = doc["sites"]

    assert code == 0 and doc["errors"] == []
    assert "sitemap-missing" in {x["code"] for x in site["findings"]}
    assert "sitemap-empty" not in {x["code"] for x in site["findings"]}


# ---------------------------------------------------------------- robots.txt
def robots_sitemaps(monkeypatch, text, site="https://a.dev/"):
    fake_net(monkeypatch, {"https://a.dev/robots.txt": (200, {}, text)})
    return web.sitemaps_of(site)


def test_robots_bom_before_a_sitemap_on_the_first_line(cfg, monkeypatch):
    cfg("")
    text = "\ufeffSitemap: https://a.dev/sm.xml\r\nUser-agent: *\r\n"
    assert robots_sitemaps(monkeypatch, text) == ["https://a.dev/sm.xml"]


def test_robots_field_name_is_case_insensitive_and_lines_are_not_crossed(
    cfg, monkeypatch
):
    cfg("")
    text = (
        "SITEMAP: https://a.dev/1.xml\nsitemap:https://a.dev/2.xml\nSitemap:\nUser-agent: *\n"
        "Sitemap: https://a.dev/1.xml\n"
    )
    got = robots_sitemaps(monkeypatch, text)
    assert got == ["https://a.dev/1.xml", "https://a.dev/2.xml"]
    assert output.FAILS == []


def test_robots_relative_sitemap_is_read_against_the_robots_url(cfg, monkeypatch):
    cfg("")
    text = "Sitemap: /rel.xml\nSitemap: more.xml\nSitemap: //cdn.a.dev/c.xml\n"
    assert robots_sitemaps(monkeypatch, text, "https://a.dev/blog/") == [
        "https://a.dev/rel.xml",
        "https://a.dev/more.xml",
        "https://cdn.a.dev/c.xml",
    ]
    assert output.FAILS == []


def test_robots_sitemap_that_is_no_http_address_is_recorded_once(cfg, monkeypatch):
    cfg("")
    text = "Sitemap: ftp://a.dev/s.xml\nSitemap: mailto:a@a.dev\nSitemap: https://a.dev/ok.xml\n"
    assert robots_sitemaps(monkeypatch, text) == ["https://a.dev/ok.xml"]
    assert web.sitemaps_of("https://a.dev/") == ["https://a.dev/ok.xml"]
    assert output.FAILS == [
        "sitemap ftp://a.dev/s.xml: not an http(s) address",
        "sitemap mailto:a@a.dev: not an http(s) address",
    ]


def test_a_bad_sitemap_line_on_a_dead_host_is_still_recorded(cfg, monkeypatch):
    cfg("")
    web.SKIPPED["a.dev"] = 1
    robots_sitemaps(monkeypatch, "Sitemap: ftp://a.dev/s.xml\n")
    assert output.FAILS == ["sitemap ftp://a.dev/s.xml: not an http(s) address"]


def test_retry_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("slow")
        return "ok"

    assert web.retry(fn) == "ok"
    assert sleeps == [2.0, 4.0]


def test_retry_gives_up(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    calls = []

    def fn():
        calls.append(1)
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        web.retry(fn, tries=4, base=2.0, cap=5.0)
    assert len(calls) == 4
    assert sleeps == [2.0, 4.0, 5.0]


def test_retry_not_retriable_passes_through(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("must not sleep"))
    calls = []

    def fn():
        calls.append(1)
        raise http_error("u", 404, "nf")

    with pytest.raises(urllib.error.HTTPError):
        web.retry(fn)
    assert len(calls) == 1


def test_transient():
    assert web.transient(http_error("u", 429))
    assert web.transient(http_error("u", 503))
    assert not web.transient(http_error("u", 403))

    e = http_error("u", 400)
    e.body = '{"Message":"Throttle user"}'
    assert web.transient(e)
    assert web.transient(urllib.error.URLError("dns"))


def test_parse_sitemap():
    xml = (
        "<urlset><url><loc>https://a/1</loc><lastmod>2026-01-02</lastmod></url>"
        "<url>\n <loc>https://a/2</loc>\n</url></urlset>"
    )
    assert web.parse_sitemap(xml) == [("https://a/1", "2026-01-02"), ("https://a/2", "")]
    assert web.parse_sitemap("") == []


def test_parse_two_sitemaps():
    one = "<url><loc>https://a/1</loc></url>"
    two = "<url><loc>https://b/1</loc><lastmod>2026-02-03T10:00:00Z</lastmod></url>"
    assert [loc for loc, _ in web.parse_sitemap(one) + web.parse_sitemap(two)] == [
        "https://a/1",
        "https://b/1",
    ]


def test_parse_hub_sitemap():
    rows = web.parse_sitemap(fx("sitemap.xml"))
    assert len(rows) == 5
    assert rows[0] == ("https://www.example.com", "2026-10-12")
    assert ("https://www.example.com/about", "") == rows[3]  # no lastmod


def test_fetch_full_http_error_and_failure(cfg, monkeypatch):
    cfg("")

    def raise_404(req, timeout=None):
        raise http_error(req.full_url, 404, "nf", b"gone", {"Content-Type": "text/html"})

    monkeypatch.setattr(urllib.request, "urlopen", raise_404)
    assert web.fetch_full("https://a/x") == (
        404,
        "https://a/x",
        {"content-type": "text/html"},
        "gone",
    )
    assert web.fetch("https://a/x") == "" and not output.FAILS

    def boom(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert web.fetch_full("https://a/x") == (0, "https://a/x", {}, "")
    assert len(output.FAILS) == 1


@pytest.mark.parametrize("status", [404, 503])
def test_fetch_full_closes_the_answer_of_an_http_error(cfg, monkeypatch, status):
    cfg("")
    errors = []

    def refuse(req, timeout=None):
        errors.append(http_error(req.full_url, status, body=b"no"))
        raise errors[-1]

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert web.fetch_full("https://a/x")[0] == status
    assert errors and all(e.fp.closed for e in errors)


def test_parse_sitemap_pretty_printed_and_entities():
    xml = "<urlset><url>\n  <loc>\n    https://a.dev/x?a=1&amp;b=2\n  </loc>\n  <lastmod> 2026-01-02 </lastmod>\n</url></urlset>"
    assert web.parse_sitemap(xml) == [("https://a.dev/x?a=1&b=2", "2026-01-02")]


def test_fetch_full_non_ascii_url_is_percent_encoded(cfg, monkeypatch):
    cfg("")
    seen = []

    def ok(req, timeout=None):
        seen.append(req.full_url)
        return FakeResp(req.full_url)

    monkeypatch.setattr(urllib.request, "urlopen", ok)
    st, final, _, _ = web.fetch_full(
        "https://a.dev/za\u017c\u00f3\u0142\u0107?q=a%20b&x=1#f"
    )
    assert st == 200 and seen == [
        "https://a.dev/za%C5%BC%C3%B3%C5%82%C4%87?q=a%20b&x=1#f"
    ]


def test_fetch_full_schemeless_url_is_a_failure_not_a_crash(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not be called")
    )
    assert web.fetch_full("a.dev/x") == (0, "a.dev/x", {}, "")
    assert len(output.FAILS) == 1 and output.FAILS[0].startswith("fetch a.dev/x")


def test_fetch_full_joins_repeated_headers(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: FakeResp(
            req.full_url, [("X-Robots-Tag", "all"), ("x-robots-tag", "noindex")]
        ),
    )

    _, _, hd, _ = web.fetch_full("https://a.dev/")
    assert hd["x-robots-tag"] == "all, noindex"
    assert sev(audit.rule_xrobots("a", hd))[0][0] == "error"


def test_user_agents(cfg, monkeypatch):
    seen = []

    def ok(req, timeout=None):
        seen.append(req.get_header("User-agent"))
        return FakeResp(req.full_url, body=b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", ok)
    monkeypatch.setenv("BING_API_KEY", KEY)
    cfg("")
    web.fetch_full("https://a.dev/")
    bing_api.bing("GetUserSites")
    assert seen == [
        f"Mozilla/5.0 (compatible; indexwatch/{indexwatch.__version__}; +https://pypi.org/project/indexwatch/)",
        f"indexwatch/{indexwatch.__version__}",
    ]

    cfg('user_agent = "mine/1"\n')
    web.fetch_full("https://a.dev/")
    assert seen[-1] == "mine/1"


def test_fetch_full_host_is_skipped_after_three_network_failures(cfg, monkeypatch):
    cfg("")
    calls = []

    def boom(req, timeout=None):
        calls.append(req.full_url)
        raise urllib.error.URLError("down")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    for n in range(3):
        assert web.fetch_full(f"https://dead.dev/{n}")[0] == 0

    assert (
        len(calls) == 6 and len(output.FAILS) == 3
    )  # tries=2 each; one failure never wrote the host off

    for n in range(2):
        assert web.fetch_full(f"https://dead.dev/s{n}") == (
            0,
            f"https://dead.dev/s{n}",
            {},
            "",
        )

    assert len(calls) == 6
    assert output.FAILS[3:] == [
        "dead.dev: 2 requests skipped after repeated network failures"
    ]
    assert web.sitemap_urls("https://dead.dev/s.xml") == []
    assert output.FAILS[3:] == [
        "dead.dev: 3 requests skipped after repeated network failures"
    ]  # one entry per host, no "HTTP 0"

    web.fetch_full("https://alive.dev/")
    assert len(calls) == 8  # other hosts are still tried


def test_fetch_full_valueerror_from_urlopen_is_a_failure(cfg, monkeypatch):
    cfg("")

    def bad(req, timeout=None):
        raise ValueError("odd")

    monkeypatch.setattr(urllib.request, "urlopen", bad)
    assert web.fetch_full("https://a.dev/x") == (0, "https://a.dev/x", {}, "")
    assert output.FAILS == ["fetch a.dev/x: ValueError: odd"] and not web.DEAD


def test_fetch_full_unencodable_url_is_a_failure_and_not_sent(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not be called")
    )
    url = "http://a.dev/\ud800"
    assert web.fetch_full(url) == (0, url, {}, "")
    assert len(output.FAILS) == 1 and output.FAILS[0].startswith("fetch a.dev/")
    assert "UnicodeEncodeError" in output.FAILS[0] and not web.DEAD


def test_fetch_full_encoded_url_is_not_a_redirect(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: FakeResp(req.full_url)
    )

    for u in (
        "https://a.dev/za\u017c\u00f3\u0142\u0107",
        "https://a.dev/a b|c",
        "https://a.dev/p?q=a|b",
    ):
        st, final, _, _ = web.fetch_full(u)
        assert (st, final) == (200, u)
        assert audit.rule_status("w", u, st, final) == []

    seen = []
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: (
            seen.append(req.full_url) or FakeResp("https://a.dev/other")
        ),
    )

    assert (
        web.fetch_full("https://a.dev/a b")[1] == "https://a.dev/other"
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

    assert web.sitemap_urls("https://a.dev/s.xml") == [] and output.FAILS == [
        "sitemap https://a.dev/s.xml: HTTP 404"
    ]
    assert web.sitemap_urls("https://a.dev/t.xml") == [("https://a.dev/", "")]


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
    assert web.sitemap_urls("https://a.dev/i.xml", failed) == [
        ("https://a.dev/a", ""),
        ("https://a.dev/b", ""),
    ]
    assert failed == ["https://a.dev/gone.xml"]
    assert output.FAILS == ["sitemap https://a.dev/gone.xml: HTTP 404"]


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
    real = web.fetch_full
    monkeypatch.setattr(
        web, "fetch_full", lambda u, **k: fetched.append(u) or real(u, **k)
    )

    assert web.sitemap_urls("https://a.dev/i0") == []  # i3 is three levels down
    assert "https://a.dev/i3" not in fetched

    fetched.clear()
    assert len(web.sitemap_urls("https://a.dev/big")) == 200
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

    assert web.sitemap_urls("https://a.dev/s.xml") == [("https://a.dev/z", "")]
    monkeypatch.setattr(web, "SITEMAP_MAX", 1_000_000)
    assert web.sitemap_urls("https://a.dev/big.xml.gz") == []
    assert any("decompressed size" in x for x in output.FAILS)


def test_sitemap_without_urls_is_a_failure(cfg, monkeypatch):
    cfg("")
    fake_net(monkeypatch, {"https://a.dev/s.xml": (200, {}, "<urlset></urlset>")})
    failed = []
    assert web.sitemap_urls("https://a.dev/s.xml", failed) == [] and failed == [
        "https://a.dev/s.xml"
    ]
    assert output.FAILS == ["sitemap https://a.dev/s.xml: sitemap has no URLs"]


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

    assert [u for u, _ in web.sitemap_urls("https://a.dev/s.xml")] == [
        "https://a.dev/ok",
        "HTTP://a.dev/up",
    ]


# ---- schemes
def test_fetch_full_refuses_other_schemes(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not open")
    )
    for u in ("file:///etc/passwd", "ftp://a.dev/x", "FILE:///x"):
        assert web.fetch_full(u) == (0, u, {}, "")
    assert len(output.FAILS) == 3 and "only http and https" in output.FAILS[0]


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

    assert len(web.fetch_full("https://a.dev/big")[3]) == web.PAGE_MAX
    assert web.fetch_full("https://a.dev/l1")[3] == "za\u017c\u00f3\u0142\u0107"
    assert web.fetch_full("https://a.dev/bad")[3] == "ok \ufffd\ufffd"


def test_declared_sitemap_that_404s_is_still_a_failure(cfg, monkeypatch):
    cfg("")
    serve(monkeypatch, {"https://a.dev/robots.txt": b"Sitemap: https://a.dev/s.xml\n"})
    monkeypatch.setattr(engines, "all_sites", lambda: ["https://a.dev/"])
    assert submit.sitemap_scan() == ([], ["https://a.dev/s.xml"])


def test_site_matches_by_host_not_prefix():
    sites = ["https://x.dev/", "https://x.dev.evil.com/"]
    assert (
        bing_api.bing_site_of("https://x.dev.evil.com/a", sites)
        == "https://x.dev.evil.com/"
    )
    assert bing_api.bing_site_of("https://x.dev/a", sites) == "https://x.dev/"
    assert bing_api.bing_site_of("https://x.dev", ["https://x.dev/"]) == "https://x.dev/"
    assert bing_api.bing_site_of("https://x.dev.evil.com/a", ["https://x.dev"]) is None
    assert (
        bing_api.bing_site_of("https://x.dev/blogger", ["https://x.dev/blog/"]) is None
    )
    assert not urltools.same_site("https://x.dev/", "http://x.dev/a")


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
    assert web.split_site(arg) == want


def test_a_malformed_address_is_a_failed_fetch_and_no_sitemap_url(cfg):
    cfg("")
    assert web.fetch_full("http://[x")[0] == 0
    assert output.FAILS == ["fetch [x: ValueError: Invalid IPv6 URL"]

    skipped = []
    xml = "<urlset><url><loc>http://[x</loc></url><url><loc>https://a.dev/</loc></url></urlset>"
    assert web.parse_sitemap(xml, skipped=skipped) == [("https://a.dev/", "")]
    assert skipped == ["http://[x"]


def test_a_page_address_with_a_space_is_one_page():
    assert web.split_site("https://a.dev/my page?q=a b") == (
        "https://a.dev",
        "https://a.dev/my page?q=a b",
    )


@pytest.mark.parametrize("arg", ["a.dev b.dev", "https://a.dev/ https://b.dev/"])
def test_several_sites_in_one_argument_are_a_usage_error(arg):
    with pytest.raises(output.Die) as e:
        web.split_site(arg)

    assert e.value.code == 2


def test_more_than_200_child_sitemaps_marks_the_run_incomplete(cfg, monkeypatch):
    cfg("")
    kids = [f"https://a.dev/c{n}" for n in range(250)]
    t = {"https://a.dev/big": (200, {}, idx(*kids))}
    t.update({k: (200, {}, urlset(k + "/p")) for k in kids})
    fake_net(monkeypatch, t)

    failed = []
    assert len(web.sitemap_urls("https://a.dev/big", failed)) == 200
    assert output.FAILS == [
        "sitemap https://a.dev/big: 50 of 250 child sitemaps not read (limit 200)"
    ]
    assert failed == ["https://a.dev/big"]

    output.FAILS.clear()
    t["https://a.dev/ok"] = (200, {}, idx(*kids[:200]))
    assert len(web.sitemap_urls("https://a.dev/ok")) == 200
    assert output.FAILS == []  # exactly 200 is all of them


def test_redirect_handler_follows_only_http_and_https():
    h = web.WebRedirects()
    req = urllib.request.Request("https://a.dev/x")
    for bad in ("ftp://a.dev/x", "file:///etc/passwd", "gopher://a.dev/"):
        assert h.redirect_request(req, None, 302, "Found", {}, bad) is None

    new = h.redirect_request(req, None, 302, "Found", {}, "http://a.dev/y")
    assert new is not None and new.full_url == "http://a.dev/y"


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
    monkeypatch.setattr(urllib.request, "_opener", None)
    urllib.request.install_opener(urllib.request.build_opener(web.WebRedirects))

    try:
        st, final, _, _ = web.fetch_full(f"http://127.0.0.1:{srv.server_port}/")
    finally:
        srv.shutdown()
        srv.server_close()

    assert st == 302 and output.FAILS == [] and not web.DEAD


# ---------------------------------------------------------------- hreflang pairs in a sitemap
BLOG = "https://blog.example.dev"


def test_parse_sitemap_collects_the_hreflang_pairs_of_each_url():
    xml = fx("gsc/sitemap-hreflang.xml")
    alternates = {}
    rows = web.parse_sitemap(xml, alternates=alternates)

    assert [r[0] for r in rows] == [
        f"{BLOG}/02-eda/",
        f"{BLOG}/en/02-eda/",
        f"{BLOG}/about/",
    ]

    both = [
        ("pl", f"{BLOG}/02-eda/"),
        ("en", f"{BLOG}/en/02-eda/"),
        ("x-default", f"{BLOG}/02-eda/"),
    ]
    assert alternates == {
        f"{BLOG}/02-eda/": both,
        f"{BLOG}/en/02-eda/": both,
        f"{BLOG}/about/": [
            ("pl", f"{BLOG}/about/")
        ],  # once; no stylesheet, no language, no mailto
    }

    assert web.parse_sitemap(xml) == rows  # asking for no pairs changes nothing


def test_the_pairs_of_a_prefixed_xhtml_namespace_and_of_a_dropped_loc():
    xml = (
        "<ns0:urlset xmlns:ns0='http://www.sitemaps.org/schemas/sitemap/0.9' xmlns:x='http://www.w3.org/1999/xhtml'>"
        "<ns0:url><ns0:loc>https://a.dev/x</ns0:loc>"
        "<x:link rel='alternate nofollow' hreflang='de' href='https://a.dev/de/x'/></ns0:url>"
        "<ns0:url><ns0:loc>https://a.dev/ with space</ns0:loc>"
        "<x:link rel='alternate' hreflang='de' href='https://a.dev/de/y'/></ns0:url></ns0:urlset>"
    )

    alternates = {}
    assert web.parse_sitemap(xml, alternates=alternates) == [("https://a.dev/x", "")]
    assert alternates == {"https://a.dev/x": [("de", "https://a.dev/de/x")]}


def test_a_blank_hreflang_in_a_sitemap_is_no_pair():
    xml = (
        "<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9' xmlns:xhtml='http://www.w3.org/1999/xhtml'>"
        "<url><loc>https://a.dev/x</loc>"
        "<xhtml:link rel='alternate' hreflang=' ' href='https://a.dev/de/x'/>"
        "<xhtml:link rel='alternate' hreflang='' href='https://a.dev/fr/x'/>"
        "<xhtml:link rel='alternate' hreflang='it' href='https://a.dev/it/x'/></url>"
        "<url><loc>https://a.dev/y</loc>"
        "<xhtml:link rel='alternate' hreflang=' ' href='https://a.dev/de/y'/></url></urlset>"
    )

    alternates = {}
    assert web.parse_sitemap(xml, alternates=alternates) == [
        ("https://a.dev/x", ""),
        ("https://a.dev/y", ""),
    ]
    assert alternates == {"https://a.dev/x": [("it", "https://a.dev/it/x")]}


@pytest.mark.parametrize(
    "rel, lang, href, link",
    [
        ("alternate", " de ", "https://a.dev/de/", ("de", "https://a.dev/de/")),
        ("Nofollow ALTERNATE", "de", "https://a.dev/de/", ("de", "https://a.dev/de/")),
        ("alternate", " ", "https://a.dev/de/", None),
        ("alternate", None, "https://a.dev/de/", None),
        ("alternate", "de", "mailto:x@a.dev", None),
        ("stylesheet", "de", "https://a.dev/de/", None),
        (None, "de", "https://a.dev/de/", None),
    ],
)
def test_alternate_link_needs_rel_alternate_a_language_and_a_url(rel, lang, href, link):
    assert web.alternate_link(rel, lang, href) == link


def test_site_sitemaps_collects_the_pairs_through_an_index(cfg, monkeypatch):
    cfg("")
    fake_net(
        monkeypatch,
        {
            "https://blog.example.dev/robots.txt": (
                200,
                {},
                "Sitemap: https://blog.example.dev/i.xml\n",
            ),
            "https://blog.example.dev/i.xml": (
                200,
                {},
                idx("https://blog.example.dev/1.xml", "https://blog.example.dev/2.xml"),
            ),
            "https://blog.example.dev/1.xml": (200, {}, fx("gsc/sitemap-hreflang.xml")),
            "https://blog.example.dev/2.xml": (
                200,
                {},
                urlset("https://blog.example.dev/b"),
            ),
        },
    )

    alternates = {}
    (got,) = web.site_sitemaps("https://blog.example.dev/", alternates=alternates)
    assert [loc for loc, _ in got[1]] == [
        f"{BLOG}/02-eda/",
        f"{BLOG}/en/02-eda/",
        f"{BLOG}/about/",
        f"{BLOG}/b",
    ]
    assert set(alternates) == {f"{BLOG}/02-eda/", f"{BLOG}/en/02-eda/", f"{BLOG}/about/"}
    assert output.FAILS == []
