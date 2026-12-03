"""Page fetching and the page audit: charset, control characters, noindex scope, redirects, canonicals, robots."""

import pytest
from helpers import HTML, facts, fake_net, fx, serve, sev

from indexwatch import audit, config, output, web

pytestmark = pytest.mark.usefixtures("engines_connected")

PAGE = "https://example.com/a"


def html(head="", body="<h1>Hi</h1>"):
    return f"<html lang=en><head>{head}</head><body>{body}</body></html>"


def audit_html(monkeypatch, text, url=PAGE, headers=None, **kw):
    fake_net(
        monkeypatch,
        {url: (200, {"content-type": "text/html", **(headers or {})}, text)},
    )
    config.CFG.setdefault("min_words", 0)
    return audit.audit_page(url)


def codes(result):
    return [x["code"] for x in result[1]]


def test_text_of_uses_meta_charset_without_header_charset():
    body = '<meta charset="iso-8859-1"><title>Grüße</title>'.encode("latin-1")
    assert "Grüße" in web.text_of(body, "text/html")
    http_equiv = (
        '<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1">Äpfel'
    ).encode("latin-1")
    assert "Äpfel" in web.text_of(http_equiv, "text/html")


def test_text_of_header_charset_wins_over_meta():
    body = '<meta charset="iso-8859-1">Äpfel'.encode()
    assert "Äpfel" in web.text_of(body, "text/html; charset=utf-8")


def test_control_characters_do_not_reach_facts_or_findings(monkeypatch):
    head = (
        "<title>T\x1b]0;x\x07itle</title>"
        '<meta name=description content="D\x1b[31mesc">'
        '<link rel=canonical href="https://example.com/a\x1b[2J">'
    )
    facts, f, _ = audit_html(monkeypatch, html(head))
    assert facts["title"] == "T]0;xitle"
    assert facts["description"] == "D[31mesc"
    assert facts["canonical"] == "https://example.com/a[2J"
    assert "\x1b" not in str(f)


def test_redirect_target_and_short_are_printable():
    assert (
        "\x1b"
        not in audit.rule_status("w", PAGE, 200, "https://x/\x1b[2J")[0]["finding"]
    )
    assert output.short("https://x/a\x1b[31mb") == "x/a[31mb"


def test_noindex_only_for_google_bing_or_everyone():
    assert audit.noindex("noindex")
    assert audit.noindex("Googlebot: noindex")
    assert audit.noindex("bingbot: noindex, nofollow")
    assert not audit.noindex("AdsBot-Google: noindex")
    assert not audit.noindex("otherbot: noindex")
    assert not audit.noindex("max-image-preview:none")


def test_meta_bingbot_noindex_is_found():
    p = audit.PageFacts()
    p.feed('<meta name="bingbot" content="noindex">')
    assert p.noindex


def test_redirect_loop_is_not_reported_as_plain_http_status(monkeypatch):
    fake_net(monkeypatch, {PAGE: (302, {}, "")})
    result = audit.audit_page(PAGE)
    detail = result[1][0]["finding"]
    assert "redirects without reaching a page" in detail


def test_canonical_compare_ignores_case_and_default_port(monkeypatch):
    for canon in ("https://Example.com/a", "https://example.com:443/a", "/a/"):
        head = f'<link rel=canonical href="{canon}">'
        assert "canonical-elsewhere" not in codes(audit_html(monkeypatch, html(head)))
    other = audit_html(
        monkeypatch, html('<link rel=canonical href="https://example.com/b">')
    )
    assert "canonical-elsewhere" in codes(other)


@pytest.mark.parametrize("port", ["abc", "99999"])
def test_canonical_with_a_bad_port_is_elsewhere_not_a_crash(monkeypatch, port):
    head = f'<link rel=canonical href="https://example.com:{port}/a">'
    assert "canonical-elsewhere" in codes(audit_html(monkeypatch, html(head)))


def test_empty_canonical_href_says_it_has_no_url(monkeypatch):
    result = audit_html(monkeypatch, html('<link rel=canonical href="">'))
    (x,) = [x for x in result[1] if x["code"] == "canonical-missing"]
    assert x["finding"] == "canonical link has no URL"
    assert result[0]["canonical"] is None


def test_relative_canonical_follows_base_href(monkeypatch):
    head = '<base href="/x/"><link rel=canonical href="a">'
    result = audit_html(monkeypatch, html(head), url="https://example.com/y/b")
    assert result[0]["canonical"] == "https://example.com/x/a"


def test_robots_fallback_respects_groups_and_path_boundary():
    def run(robots):
        return [x["finding"] for x in audit.rule_robots("h", None, robots)]

    assert run("User-agent: SomeScraper\nDisallow: /api") == []
    assert run("User-agent: *\nDisallow: /apiary") == []
    assert run("User-agent: *\nDisallow: /api/v1/") == ["robots.txt disallows /api/v1/"]
    assert run("User-agent: Googlebot\nDisallow: /api") == ["robots.txt disallows /api"]


@pytest.mark.parametrize(
    "robots",
    [
        "User-agent: *\r\nDisallow: /api\r\n",
        "User-agent: *\nDisallow: /api # the data\n",
        "User-agent: *\r\nDisallow: /api/v1 # the data\r\n",
    ],
)
def test_robots_fallback_reads_crlf_files_and_trailing_comments(robots):
    [f] = audit.rule_robots("h", None, robots)
    assert f["code"] == "robots-disallows-api"


def test_words_shell_and_server_rendered():
    portal, hub = facts("shell.html"), facts("page.html")
    assert 5 <= portal.words < 50
    assert 60 <= hub.words <= 200
    assert facts("shell-no-h1.html").words < 10


def test_words_ignore_script_style_template_but_count_noscript():
    p = audit.PageFacts()
    p.feed(
        "<html><head><title>t t t</title><style>a b c</style></head><body><script>var x = 'one two three'</script>"
        "<template><p>hidden words here</p></template><style>d e f</style><p>one two</p><noscript>three four five</noscript></body></html>"
    )
    assert p.words == 5


def test_words_without_head_or_body_tags():
    p = audit.PageFacts()
    p.feed(
        "<title>a b c</title><meta charset=utf-8><h1>one two</h1><p>three four five six</p><script>x y z</script>"
    )
    assert p.words == 6
    q = audit.PageFacts()
    q.feed(
        "<html><head><title>a b</title><meta name=description content='x y'><body><p>one two three</p>"
    )  # no </head>
    assert q.words == 3


def test_rule_thin():
    f = audit.rule_thin("app.example.com/", 8, 50)
    assert sev(f) == [("warning", "8 words of text in the raw HTML (threshold 50)")]
    assert "prerender" in f[0]["action"]
    assert audit.rule_thin("w", 50, 50) == [] and audit.rule_thin("w", 400, 50) == []
    assert (
        audit.rule_thin("hub/work", facts("page.html").words, 50) == []
    )  # short real pages are not shells
    assert (
        audit.rule_thin("app.example.com/", facts("shell.html").words, 50)[0]["severity"]
        == "warning"
    )


def test_shared_canonical_portal_routes():
    home, about = facts("shell.html"), facts("shell.html")
    assert home.canonical == about.canonical
    canons = {}
    for w, p in (
        ("app.example.com/", home),
        ("app.example.com/about", about),
        ("www.example.com/work", facts("page.html")),
    ):
        canons.setdefault((w.split("/")[0], p.canonical), []).append(w)
    f = audit.rule_shared_canonical(canons)
    assert len(f) == 1 and f[0]["severity"] == "warning"
    assert f[0]["finding"] == f"2 routes share one canonical: {home.canonical}"
    assert "self-referencing canonical" in f[0]["action"]


def test_shared_canonical_distinct_is_quiet():
    assert (
        audit.rule_shared_canonical(
            {("a", "https://a/1"): ["a/1"], ("a", "https://a/2"): ["a/2"]}
        )
        == []
    )
    assert audit.rule_shared_canonical({("a", "https://a/1"): ["a/1", "a/1"]}) == []


def test_rule_status():
    assert sev(audit.rule_status("a/x", "https://a/x", 404, "https://a/x")) == [
        ("error", "sitemap URL returns HTTP 404")
    ]
    assert sev(audit.rule_status("a/x", "https://a/x", 200, "https://a/y")) == [
        ("error", "sitemap URL redirects to https://a/y")
    ]
    assert audit.rule_status("a/x", "https://a/x", 200, "https://a/x") == []


def test_rule_xrobots():
    assert (
        sev(audit.rule_xrobots("a/x", {"x-robots-tag": "NoIndex, nofollow"}))[0][0]
        == "error"
    )
    assert (
        sev(audit.rule_xrobots("a/x", {"x-robots-tag": "googlebot: noindex"}))[0][0]
        == "error"
    )
    assert audit.rule_xrobots("a/x", {"x-robots-tag": "all"}) == []
    assert audit.rule_xrobots("a/x", {}) == []


API = "https://h.dev/api/v1/stats"


def test_robots_blocks_configured_api():
    f = audit.rule_robots("h.dev", API, "User-agent: *\nDisallow: /api/\n")
    assert sev(f) == [("error", f"robots.txt blocks the API the pages load: {API}")]
    assert "Soft 404" in f[0]["action"]
    assert (
        sev(audit.rule_robots("h.dev", API, "User-agent: Googlebot\nDisallow: /api/\n"))[
            0
        ][0]
        == "error"
    )  # one agent is enough
    assert audit.rule_robots("h.dev", API, fx("robots-open.txt")) == []
    assert audit.rule_robots("h.dev", API, "") == []


def test_robots_heuristic_without_api():
    f = audit.rule_robots(
        "h.dev", None, "User-agent: *\nDisallow: /api/v1/\nDisallow: /x\n"
    )
    assert sev(f) == [("warning", "robots.txt disallows /api/v1/")]
    assert "set api" in f[0]["action"]
    assert audit.rule_robots("h.dev", None, fx("robots-sitemaps.txt")) == []
    assert audit.rule_robots("h.dev", None, "User-agent: *\nDisallow: /apple\n") == []


def test_api_header():
    assert audit.rule_api_header(API, 200, {"x-robots-tag": "noindex"}) == []
    f = audit.rule_api_header(API, 200, {})
    assert sev(f) == [("warning", "API response has no X-Robots-Tag: noindex")]
    assert (
        sev(audit.rule_api_header(API, 200, {"x-robots-tag": "all"}))[0][0] == "warning"
    )
    assert sev(audit.rule_api_header(API, 503, {})) == [
        ("info", "API returned HTTP 503: header not checked")
    ]
    assert audit.rule_api_header(API, 0, {}) == []


def test_page_facts_collects_icon_links():
    p = audit.PageFacts("https://a.dev/x/y")
    p.feed(
        '<link rel="icon" href="/f.svg"><link rel="shortcut icon" href="f.ico"><link rel="apple-touch-icon" href="/t.png">'
        '<link rel="icon" href="/f.svg"><link rel="icon" href="data:image/png;base64,AAA">'
    )
    assert p.icons == ["https://a.dev/f.svg", "https://a.dev/x/f.ico"]
    h = audit.PageFacts("https://www.example.com/work")
    h.feed(fx("page.html"))
    assert h.icons == ["https://www.example.com/icon?abc123"]


def test_icons():
    ok, gone, shell = (
        (200, "image/x-icon"),
        (404, "text/html"),
        (200, "text/html; charset=utf-8"),
    )
    assert audit.rule_icons("h", {"https://h/a.png": ok}, None) == []
    assert (
        audit.rule_icons("h", {"https://h/a.png": ok}, gone) == []
    )  # a declared icon works: /favicon.ico is not looked at
    f = audit.rule_icons(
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
    assert sev(audit.rule_icons("h", {}, shell)) == [
        ("warning", "no icon: pages declare none and /favicon.ico is missing")
    ]
    assert audit.rule_icons("h", {}, ok) == []


def test_host_findings_fetches_each_declared_icon_once(cfg, monkeypatch):
    cfg("")
    seen = []

    def ff(url):
        seen.append(url)
        return (200, url, {"content-type": "image/png"}, "")

    monkeypatch.setattr(web, "fetch_full", ff)
    assert (
        audit.host_findings(
            "https://h.dev", ["https://h.dev/a.png", "https://h.dev/b.png"]
        )
        == []
    )
    assert [u for u in seen if "robots" not in u] == [
        "https://h.dev/a.png",
        "https://h.dev/b.png",
    ]
    seen.clear()
    audit.host_findings("https://h.dev", [])
    assert [u for u in seen if "robots" not in u] == ["https://h.dev/favicon.ico"]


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
    f = audit.audit_findings(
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


def test_audit_relative_canonical_first_title_no_body_none_robots(cfg, monkeypatch):
    cfg("")
    page = (
        "<html lang=en><head><title>First</title><meta name=robots content='none'><link rel=canonical href='/p'></head>"
        "<svg><title>icon</title></svg> one two three four five"
    )
    p = audit.PageFacts()
    p.feed(page)
    assert (
        p.title == "First" and p.noindex and p.words == 5
    )  # the svg title is not text of the page
    fake_net(
        monkeypatch, {"https://a.dev/p": (200, {"content-type": "text/html"}, page)}
    )
    f = audit.audit_findings(["https://a.dev/p"])
    got = [x["finding"] for x in f]
    assert "meta robots noindex" in got
    assert not any(
        "canonical points elsewhere" in x for x in got
    )  # /p resolves to the page itself
    assert "title is 5 characters" in got


def test_none_in_x_robots_header():
    assert sev(audit.rule_xrobots("w", {"x-robots-tag": "none"}))[0][0] == "error"
    assert audit.rule_xrobots("w", {"x-robots-tag": "nonexistent"}) == []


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
        for x in audit.audit_findings(["https://a.dev/p"])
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
    assert audit.noindex(content) is hit
    assert (sev(audit.rule_xrobots("w", {"x-robots-tag": content})) != []) is hit
    p = audit.PageFacts()
    p.feed(f'<meta name="robots" content="{content}">')
    assert p.noindex is hit
    assert (
        sev(audit.rule_api_header("https://a/api", 200, {"x-robots-tag": content})) == []
    ) is hit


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
    return audit.audit_findings([url])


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


# ---- 5. data: icons
def test_data_icon_counts_as_declared(cfg, monkeypatch):
    cfg("")
    page = '<html><head><link rel="icon" href="data:image/png;base64,AAA"></head><body>x</body></html>'
    p = audit.PageFacts("https://a.dev/p")
    p.feed(page)
    assert p.icons == [] and p.icon_inline
    seen = serve(
        monkeypatch,
        {"https://a.dev/p": (200, page.encode(), HTML), "https://a.dev/robots.txt": b""},
    )
    f = audit.audit_findings(["https://a.dev/p"])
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
    assert audit.count_words("hello world") == 2
    assert audit.count_words("\u3053\u3093\u306b\u3061\u306f") == 5
    assert audit.count_words("\u4f60\u597d\u4e16\u754c abc def") == 6
    assert audit.count_words("\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35") == 6
    p = audit.PageFacts()
    p.feed("<body><p>" + "\u4e2d" * 60 + "</p></body>")
    assert p.words == 60 and audit.rule_thin("w", p.words, 50) == []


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
    assert audit.audit_findings(["https://a.dev/p"]) == []
    assert output.FAILS and "fetch a.dev/p" in output.FAILS[0]


def test_icon_miss_is_only_4xx_or_html_200():
    for st in (0, 429, 500, 503):
        assert audit.rule_icons("h", {"https://h/a.png": (st, "")}, None) == []
        assert audit.rule_icons("h", {}, (st, "")) == []
    assert len(audit.rule_icons("h", {"https://h/a.png": (410, "")}, None)) == 1
    assert len(audit.rule_icons("h", {}, (200, "text/html"))) == 1


# ---- 13. small ones
def test_googlebot_meta_and_canonical_case():
    p = audit.PageFacts()
    p.feed('<meta name="googlebot" content="noindex"><link rel="Canonical" href="/x">')
    assert p.noindex and p.canonical == "/x"
    q = audit.PageFacts()
    q.feed('<meta name="googlebot" content="all"><link rel="CANONICAL" href="/y">')
    assert not q.noindex and q.canonical == "/y"
