"""Page fetching and the page audit: charset, control characters, noindex scope, redirects, canonicals, robots."""

import hashlib
import json

import pytest
from helpers import HTML, HTMLH, facts, fake_net, fx, page_table, run_cli, serve, sev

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


@pytest.mark.parametrize(
    "robots, path, is_blocked",
    [
        ("Disallow: /api\nAllow: /api/", "/api/stats", False),  # the longer Allow wins
        ("Disallow: /api\nAllow: /api/public", "/api/public/x", False),
        ("Disallow: /api\nAllow: /api/public", "/api/private", True),
        ("Disallow: /api\nAllow: /api", "/api/x", False),  # a tie goes to Allow
        ("Disallow: /*.json", "/api/x.json", True),
        ("Disallow: /*.json", "/api/x.jsonp", True),
        ("Disallow: /*/data", "/v1/data", True),
        ("Disallow: /*/data", "/v1/other", False),
        ("Disallow: /api$", "/api", True),
        ("Disallow: /api$", "/api/x", False),
        ("Disallow: /api/*/stats", "/api/v1/stats?x=1", True),
        ("Disallow:", "/api", False),  # an empty Disallow allows everything
    ],
)
def test_robots_blocks_api_as_google_reads_robots_txt(robots, path, is_blocked):
    found = audit.rule_robots(
        "h.dev", f"https://h.dev{path}", f"User-agent: *\n{robots}\n"
    )
    assert [x["code"] for x in found] == (["robots-blocks-api"] if is_blocked else [])


def test_robots_merges_the_groups_of_one_crawler():
    robots = (
        "User-agent: Googlebot\nAllow: /x\n\nUser-agent: Googlebot\nDisallow: /api\n"
    )
    found = audit.rule_robots("h.dev", "https://h.dev/api", robots)
    assert [x["code"] for x in found] == ["robots-blocks-api"]


def test_robots_groups_split_on_the_first_rule_after_user_agents():
    robots = (
        "# a comment\r\nUser-agent: A\r\nUSER-AGENT: b # both\r\nDisallow: /x\r\n"
        "Sitemap: https://h.dev/s.xml\r\nAllow: /x/y\r\n\r\n"
        "User-agent: c\r\nDisallow:\r\nDisallow: /z$\r\n"
    )
    assert audit.robots_groups("Disallow: /orphan\n" + robots) == {
        "a": [(False, "/x"), (True, "/x/y")],
        "b": [(False, "/x"), (True, "/x/y")],
        "c": [(False, "/z$")],
    }


def test_robots_allows_uses_the_crawlers_own_group_else_star():
    groups = audit.robots_groups(
        "User-agent: *\nDisallow: /\nUser-agent: Googlebot\nAllow: /\n"
    )
    assert audit.robots_allows(groups, "Googlebot", "/a")
    assert not audit.robots_allows(groups, "bingbot", "/a")
    assert not audit.robots_allows(groups, "*", "/a")
    assert audit.robots_allows({}, "Googlebot", "/a")  # no rules, no block


def finding_of(result, code):
    """[(severity, where, finding, action)] of the findings of an audit_page result with this code."""
    return [
        (x["severity"], x["where"], x["finding"], x["action"])
        for x in result[1]
        if x["code"] == code
    ]


def test_images_without_alt_are_counted_and_an_empty_alt_is_fine(monkeypatch):
    body = '<h1>Hi</h1><img src=a><img src=b alt=""><img src=c alt="C"><img src=d>'

    result = audit_html(monkeypatch, html(body=body))

    assert result[2].imgs_no_alt == 2
    assert finding_of(result, "img-alt-missing") == [
        (
            "warning",
            "example.com/a",
            "2 images without alt",
            'describe them or use alt=""',
        )
    ]

    ok = audit_html(monkeypatch, html(body='<h1>Hi</h1><img src=a alt="">'))
    assert finding_of(ok, "img-alt-missing") == []


def test_json_ld_blocks_are_captured_and_valid_ones_make_no_finding(monkeypatch):
    head = (
        '<script type="application/ld+json">{"@type": "Article"}</script>'
        '<script type="text/javascript">var x = {;</script>'
        '<script type="application/ld+json">[{"@type": "Person"}]</script>'
    )

    result = audit_html(monkeypatch, html(head))

    assert result[2].ld == ['{"@type": "Article"}', '[{"@type": "Person"}]']
    assert finding_of(result, "jsonld-invalid") == []


def test_each_json_ld_block_that_does_not_parse_is_a_finding(monkeypatch):
    head = (
        '<script type="application/ld+json">{"@type": "Article"}</script>'
        '<script type="application/ld+json">{"@type": </script>'
        '<script type="application/ld+json"></script>'
    )

    result = audit_html(monkeypatch, html(head))

    assert (
        finding_of(result, "jsonld-invalid")
        == [
            (
                "error",
                "example.com/a",
                "JSON-LD does not parse",
                "fix the structured data",
            )
        ]
        * 2
    )


def test_an_svg_title_after_the_page_title_does_not_replace_it(monkeypatch):
    body = "<h1>Hi</h1><svg><title>An icon</title></svg>"

    facts, _, _ = audit_html(monkeypatch, html("<title>Real</title>", body))

    assert facts["title"] == "Real"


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


def test_icon_links_follow_base_href_like_hreflang_links():
    p = audit.PageFacts("https://a.dev/blog/post")
    p.feed(
        '<base href="https://cdn.a.dev/assets/"><link rel="icon" href="fav.png">'
        '<link rel="alternate" hreflang="de" href="de/">'
    )
    assert p.icons == ["https://cdn.a.dev/assets/fav.png"]
    assert p.hreflang == [("de", "https://cdn.a.dev/assets/de/")]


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


def test_site_host_findings_passes_the_icons_and_inline_flag_of_that_host(
    monkeypatch,
):
    seen = []
    monkeypatch.setattr(audit, "host_findings", lambda *args: seen.append(args) or [])
    extras = audit.new_extras()
    extras["icons"]["h.dev"] = {"https://h.dev/a.png": None}
    extras["inline"].add("h.dev")

    audit.site_host_findings("https://h.dev", extras, False)
    audit.site_host_findings("https://o.dev", extras, True)

    assert seen == [
        ("https://h.dev", ["https://h.dev/a.png"], True, False),
        ("https://o.dev", [], False, True),
    ]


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
    ]  # watch API is fine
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


# ---- non-HTML pages, size, charset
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


# ---- data: icons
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


# ---- empty description
@pytest.mark.parametrize("desc", ["", "   "])
def test_blank_description_is_missing(cfg, monkeypatch, desc):
    f = audit_page(cfg, monkeypatch, desc)
    assert (
        sev(f) == [("error", "no meta description")]
        and f[0]["code"] == "description-missing"
    )


# ---- words without spaces
def test_cjk_and_thai_words():
    assert audit.count_words("hello world") == 2
    assert audit.count_words("\u3053\u3093\u306b\u3061\u306f") == 5
    assert audit.count_words("\u4f60\u597d\u4e16\u754c abc def") == 6
    assert audit.count_words("\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35") == 6

    p = audit.PageFacts()
    p.feed("<body><p>" + "\u4e2d" * 60 + "</p></body>")
    assert p.words == 60 and audit.rule_thin("w", p.words, 50) == []


# ---- 429 and 5xx pages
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


# ---- meta and canonical case
def test_googlebot_meta_and_canonical_case():
    p = audit.PageFacts()
    p.feed('<meta name="googlebot" content="noindex"><link rel="Canonical" href="/x">')
    assert p.noindex and p.canonical == "/x"

    q = audit.PageFacts()
    q.feed('<meta name="googlebot" content="all"><link rel="CANONICAL" href="/y">')
    assert not q.noindex and q.canonical == "/y"


# ---- hreflang, the hash of the HTML, and several pages that serve one shell
SHELL = fx(
    "gsc/wiki-shell.html"
)  # a single-page app shell that every /t/<title> route serves


def test_the_hreflang_links_of_a_page_are_absolute_and_listed_once():
    p = audit.PageFacts("https://blog.example.dev/en/02-eda/")
    p.feed(fx("gsc/blog-hreflang.html"))
    assert p.lang == "en"
    assert p.hreflang == [
        ("en", "https://blog.example.dev/en/02-eda/"),
        ("pl", "https://blog.example.dev/02-eda/"),
        ("x-default", "https://blog.example.dev/02-eda/"),
    ]  # no hreflang on the feed link, no mailto, no second copy of pl


def test_hreflang_follows_base_href_and_a_page_without_any_has_none():
    p = audit.PageFacts("https://a.dev/en/x/")
    p.feed(
        '<base href="https://b.dev/docs/"><link rel="alternate" hreflang="de" href="de/x/">'
    )
    assert p.hreflang == [("de", "https://b.dev/docs/de/x/")]

    q = audit.PageFacts("https://a.dev/")
    q.feed(fx("gsc/wiki-shell.html"))
    assert q.hreflang == [] and q.lang == "en"


def test_audit_page_facts_hold_the_hash_of_the_html_and_the_hreflang_json(monkeypatch):
    text = fx("gsc/blog-hreflang.html")
    url = "https://blog.example.dev/en/02-eda/"
    got, _, _ = audit_html(monkeypatch, text, url)

    assert got["html_hash"] == hashlib.sha256(text.encode()).hexdigest()[:16]
    assert json.loads(got["hreflang"]) == {
        "lang": "en",
        "links": [
            ["en", url],
            ["pl", "https://blog.example.dev/02-eda/"],
            ["x-default", "https://blog.example.dev/02-eda/"],
        ],
    }

    other, _, _ = audit_html(monkeypatch, text + " ", url)
    assert other["html_hash"] != got["html_hash"] and len(got["html_hash"]) == 16

    nolang, _, _ = audit_html(monkeypatch, "<html><body><h1>x</h1></body></html>")
    assert json.loads(nolang["hreflang"]) == {"lang": None, "links": []}


def test_a_page_that_is_not_html_or_not_200_has_no_hash(monkeypatch):
    fake_net(
        monkeypatch,
        {
            PAGE: (404, HTML, "gone"),
            "https://example.com/p.pdf": (
                200,
                {"content-type": "application/pdf"},
                "%PDF",
            ),
        },
    )

    for url in (PAGE, "https://example.com/p.pdf"):
        facts_, _, _ = audit.audit_page(url)
        assert facts_["html_hash"] is None and facts_["hreflang"] is None


def shell_findings(cfg, monkeypatch, paths, page=None):
    """The findings of the audit of a host whose routes serve the page `page` (the wiki shell)."""
    cfg("")

    host = "wiki.example.dev"
    table = page_table(host, paths)
    for path in paths:
        table[f"https://{host}{path}"] = (200, (page or SHELL).encode(), HTMLH)

    serve(monkeypatch, table)
    return audit.audit_findings([f"https://{host}{p}" for p in paths], guess_api=False)


def test_three_routes_that_serve_the_same_shell_are_one_root_cause(cfg, monkeypatch):
    f = shell_findings(cfg, monkeypatch, ["/t/Rojda", "/t/Animas", "/t/Tahoe"])
    (root,) = [x for x in f if x["code"] == "app-shell"]

    place = "wiki.example.dev: Wiki: Article Explorer"
    assert (root["severity"], root["source"], root["where"]) == (
        "warning",
        "Page",
        place,
    )
    assert root["finding"].startswith(
        '3 pages serve the same HTML: title "Wiki: Article Explorer", '
    )

    assert (
        root["finding"].endswith(" words of text, no canonical")
        and "None" not in root["finding"]
    )
    assert (
        root["action"]
        == "render each route on the server or prerender it, with its own title, text and canonical"
    )
    assert "members" not in root  # absorb() took it

    under = {x["code"]: x.get("under") for x in f if x["code"] != "app-shell"}
    mine = f"app-shell {place}"
    assert under["title-duplicate"] == mine and under["description-duplicate"] == mine
    assert under["canonical-missing"] == mine and under["shell"] == mine
    assert (
        under["icon-broken"] is None and "under" not in root
    )  # not what a shell explains
    assert all(x.get("under") in (None, mine) for x in f)


def test_two_routes_with_the_same_html_are_not_a_shell(cfg, monkeypatch):
    f = shell_findings(cfg, monkeypatch, ["/t/Rojda", "/t/Animas"])
    assert "app-shell" not in {x["code"] for x in f}
    assert {x["code"] for x in f} >= {"title-duplicate"} and not any(
        "under" in x for x in f
    )


def test_routes_with_their_own_html_are_not_a_shell(cfg, monkeypatch):
    cfg("")
    host = "watch.example.dev"
    paths = ["/", "/a", "/b", "/c"]
    table = page_table(host, paths)  # every page has its own title and text
    serve(monkeypatch, table)

    f = audit.audit_findings([f"https://{host}{p}" for p in paths], guess_api=False)
    assert "app-shell" not in {x["code"] for x in f}


def test_a_shared_canonical_is_part_of_the_shell(cfg, monkeypatch):
    page = SHELL.replace(
        "<title>", '<link rel="canonical" href="https://wiki.example.dev/"><title>'
    )
    f = shell_findings(cfg, monkeypatch, ["/t/A", "/t/B", "/t/C"], page)

    (root,) = [x for x in f if x["code"] == "app-shell"]
    assert not root["finding"].endswith("no canonical")
    shared = [x for x in f if x["code"] == "canonical-shared"]
    assert len(shared) == 1 and shared[0]["under"] == f"app-shell {root['where']}"


def test_rule_app_shell_reads_the_stored_rows_and_skips_rows_with_no_hash():
    def row(title, h, **kw):
        return {
            "title": title,
            "description": "d",
            "canonical": None,
            "words": 40,
            "html_hash": h,
            **kw,
        }

    pages = {
        "https://a.dev/1": row("T", "h1"),
        "https://a.dev/2": row("T", "h1"),
        "https://a.dev/3": row("T", "h1"),
        "https://a.dev/4": row("T", None),  # a row stored without an HTML hash
        "https://b.dev/1": row(
            "T", "h1"
        ),  # the same HTML on another host is another count
    }

    (root,) = audit.rule_app_shell(pages)
    assert root["where"] == "a.dev: T" and root["finding"].startswith(
        "3 pages serve the same HTML"
    )
    assert root["members"] == ["a.dev/1", "a.dev/2", "a.dev/3", "a.dev: T", "a.dev: d"]

    untitled = {f"https://a.dev/{n}": row(None, "x", description=None) for n in range(3)}
    (root,) = audit.rule_app_shell(untitled)
    assert root["where"] == "a.dev: (no title)" and root["members"] == [
        "a.dev/0",
        "a.dev/1",
        "a.dev/2",
    ]


def test_check_reports_a_shell_with_its_members_marked(bare_env, monkeypatch, capsys):
    host = "wiki.example.dev"
    paths = ["/t/A", "/t/B", "/t/C"]
    table = page_table(host, paths)
    for path in paths:
        table[f"https://{host}{path}"] = (200, SHELL.encode(), HTMLH)

    serve(monkeypatch, table)
    code, out, _ = run_cli(monkeypatch, capsys, "check", host, "--json")
    (site,) = json.loads(out)["sites"]

    roots = [x for x in site["findings"] if x["code"] == "app-shell"]
    assert len(roots) == 1 and "members" not in roots[0]
    assert any(
        x.get("under", "").startswith("app-shell wiki.example.dev")
        for x in site["findings"]
    )


# ---- hreflang in the Link header and in the sitemap
def test_header_alternates_reads_rel_alternate_links_with_an_hreflang():
    url = "https://blog.example.dev/en/02-eda/"
    value = (
        '<https://blog.example.dev/02-eda/>; rel="alternate"; hreflang="pl", '
        "</en/02-eda/>; rel=alternate; hreflang=en, "
        '<https://blog.example.dev/style.css>; rel="stylesheet", '
        '<https://blog.example.dev/nolang/>; rel="alternate", '
        '<https://blog.example.dev/02-eda/>; rel="alternate"; hreflang="pl", '
        '<mailto:x@example.dev>; rel="alternate"; hreflang="de", '
        '<https://blog.example.dev/x/>; rel="nofollow alternate"; hreflang="x-default"'
    )

    assert audit.header_alternates(url, value) == [
        ("pl", "https://blog.example.dev/02-eda/"),
        ("en", "https://blog.example.dev/en/02-eda/"),
        ("x-default", "https://blog.example.dev/x/"),
    ]
    assert audit.header_alternates(url, None) == []
    assert audit.header_alternates(url, "garbage") == []


def test_a_blank_hreflang_is_no_alternate_in_the_html_or_the_link_header():
    p = audit.PageFacts("https://a.dev/en/x/")
    p.feed(
        '<link rel="alternate" hreflang=" " href="/de/x/">'
        '<link rel="alternate" hreflang="\t" href="/fr/x/">'
        '<link rel="alternate" hreflang=" de " href="/de/x/">'
    )
    assert p.hreflang == [("de", "https://a.dev/de/x/")]

    value = (
        '</de/x/>; rel="alternate"; hreflang=" ", </fr/x/>; rel="alternate"; hreflang=""'
    )
    assert audit.header_alternates("https://a.dev/en/x/", value) == []


def test_a_link_with_an_hreflang_that_is_not_rel_alternate_is_no_alternate():
    p = audit.PageFacts("https://a.dev/en/x/")
    p.feed(
        '<link rel="stylesheet" hreflang="fr" href="/fr.css">'
        '<link rel="canonical" hreflang="de" href="/de/x/">'
        '<link hreflang="it" href="/it/x/">'
    )
    assert p.hreflang == []

    value = '</fr.css>; rel="preload"; hreflang="fr", </de/>; hreflang="de"'
    assert audit.header_alternates("https://a.dev/en/x/", value) == []


def test_the_link_header_adds_to_the_head_links_in_the_hreflang_json(monkeypatch):
    url = "https://blog.example.dev/en/02-eda/"
    text = fx("gsc/blog-hreflang.html")
    head, _, _ = audit_html(monkeypatch, text, url)

    both, _, _ = audit_html(
        monkeypatch,
        text,
        url,
        {
            "link": '<https://blog.example.dev/02-eda/>; rel="alternate"; hreflang="pl", '
            '<https://blog.example.dev/de/02-eda/>; rel="alternate"; hreflang="de"'
        },
    )

    assert json.loads(both["hreflang"])["links"] == [
        *json.loads(head["hreflang"])["links"],
        [
            "de",
            "https://blog.example.dev/de/02-eda/",
        ],  # the pl pair is in the head already
    ]


def test_the_sitemap_pairs_of_a_page_are_kept_in_its_hreflang_json_when_it_has_any(
    monkeypatch,
):
    url = "https://blog.example.dev/en/02-eda/"
    html = "<html lang=en><head><title>t</title></head><body><h1>h</h1></body></html>"
    fake_net(monkeypatch, {url: (200, {"content-type": "text/html"}, html)})

    config.CFG.setdefault("min_words", 0)
    pairs = [("pl", "https://blog.example.dev/02-eda/"), ("en", url)]
    with_pairs, _, _ = audit.audit_page(url, pairs)
    assert json.loads(with_pairs["hreflang"]) == {
        "lang": "en",
        "links": [],
        "sitemap": [list(x) for x in pairs],
    }

    plain, _, _ = audit.audit_page(url)
    assert json.loads(plain["hreflang"]) == {
        "lang": "en",
        "links": [],
    }  # no key without pairs


def test_one_url_sitemap_says_1_url_not_1_urls():
    f = audit.sitemap_findings("a.dev/s.xml", [("https://a.dev/", "")])

    assert f[0]["finding"] == "1 of 1 URL has no lastmod"


SOCIAL = (
    '<meta property="og:title" content="Shared title">'
    '<meta property="og:description" content="Shared description">'
    '<meta property="og:url" content="https://example.com/a">'
    '<meta property="og:site_name" content="Example">'
    '<meta property="og:image" content="https://example.com/og.png">'
    '<meta property="og:locale" content="en_US">'
    '<meta name="twitter:card" content="summary_large_image">'
)

PAGE_META = (
    "<title>Shared title</title>"
    '<meta name="description" content="Shared description">'
    f'<link rel="canonical" href="{PAGE}">'
)

PNG = {"https://example.com/og.png": (200, {"content-type": "image/png"}, b"png")}


def social(monkeypatch, head, images=None, url=PAGE):
    table = {url: (200, {"content-type": "text/html"}, html(head))}
    table.update(images or {})
    fake_net(monkeypatch, table)
    config.CFG.setdefault("min_words", 0)
    return audit.social_findings({url: audit.audit_page(url)[2]})


def test_complete_open_graph_and_twitter_tags_pass(monkeypatch):
    assert social(monkeypatch, PAGE_META + SOCIAL, PNG) == []


def test_missing_open_graph_tags_are_listed(monkeypatch):
    (x,) = [
        x for x in social(monkeypatch, "<title>x</title>") if x["code"] == "og-missing"
    ]
    assert x["finding"] == (
        "missing og:title, og:description, og:url, og:site_name, og:locale"
    )
    assert x["severity"] == "warning"


def test_open_graph_that_disagrees_with_the_page_is_noted(monkeypatch):
    head = (
        "<title>Page title</title>"
        '<meta name="description" content="Page description">'
        f'<link rel="canonical" href="{PAGE}">' + SOCIAL
    )
    (x,) = [x for x in social(monkeypatch, head, PNG) if x["code"] == "og-mismatch"]
    assert "og:title differs from the title" in x["finding"]
    assert "og:description differs from the description" in x["finding"]
    assert x["severity"] == "info"


def test_og_url_must_match_the_canonical(monkeypatch):
    head = PAGE_META + SOCIAL.replace(
        'content="https://example.com/a"', 'content="https://example.com/b"'
    )
    (x,) = [x for x in social(monkeypatch, head, PNG) if x["code"] == "og-mismatch"]
    assert "og:url differs from the canonical" in x["finding"]


def test_relative_og_url_is_resolved_against_the_page(monkeypatch):
    head = PAGE_META + SOCIAL.replace('content="https://example.com/a"', 'content="/a"')
    assert not [x for x in social(monkeypatch, head, PNG) if x["code"] == "og-mismatch"]


def test_og_url_equal_to_a_canonical_on_another_page_is_no_mismatch(monkeypatch):
    head = (PAGE_META + SOCIAL).replace(PAGE, "https://example.com/main")
    assert not [x for x in social(monkeypatch, head, PNG) if x["code"] == "og-mismatch"]


def test_malformed_og_addresses_do_not_end_the_run(cfg, monkeypatch):
    cfg("")
    head = PAGE_META + SOCIAL.replace("https://example.com/", "http://[")
    serve(monkeypatch, {PAGE: (200, html(head).encode(), HTMLH)})

    found = audit.social_findings({PAGE: audit.audit_page(PAGE)[2]})

    assert [x["finding"] for x in found] == [
        "og:url differs from the canonical",
        "og:image is not an http(s) URL: http://[og.png",
    ]


def test_one_meta_tag_can_be_the_description_and_og_description(monkeypatch):
    head = PAGE_META.replace(
        'name="description"', 'name="description" property="og:description"'
    ) + SOCIAL.replace(
        '<meta property="og:description" content="Shared description">', ""
    )
    assert social(monkeypatch, head, PNG) == []


@pytest.mark.parametrize("status", [0, 429, 500])
def test_an_og_image_that_gave_no_answer_is_not_called_broken(monkeypatch, status):
    images = {"https://example.com/og.png": (status, {}, "")}
    assert social(monkeypatch, PAGE_META + SOCIAL, images) == []


def test_broken_og_image_is_reported(monkeypatch):
    (x,) = [
        x
        for x in social(monkeypatch, PAGE_META + SOCIAL)
        if x["code"] == "og-image-broken"
    ]
    assert "answers HTTP 404" in x["finding"]
    assert x["severity"] == "warning"


def test_a_broken_image_is_fetched_once_and_reported_for_each_page(cfg, monkeypatch):
    cfg("")
    other = "https://example.com/b"
    pages = {u: (200, html(PAGE_META + SOCIAL).encode(), HTMLH) for u in (PAGE, other)}
    seen = serve(monkeypatch, pages)

    found = audit.social_findings({u: audit.audit_page(u)[2] for u in pages})

    broken = [x["where"] for x in found if x["code"] == "og-image-broken"]
    assert broken == ["example.com/a", "example.com/b"]
    assert seen.count("https://example.com/og.png") == 1


def test_og_image_that_is_not_an_image_is_reported(monkeypatch):
    (x,) = [
        x
        for x in social(
            monkeypatch,
            PAGE_META + SOCIAL,
            {"https://example.com/og.png": (200, {"content-type": "text/html"}, b"x")},
        )
        if x["code"] == "og-image-broken"
    ]
    assert "not an image" in x["finding"]


@pytest.mark.parametrize("image", ["data:image/png;base64,AA", ""])
def test_og_image_that_is_not_an_http_url_is_reported(monkeypatch, image):
    head = PAGE_META + SOCIAL.replace(
        'content="https://example.com/og.png"', f'content="{image}"'
    )
    (x,) = [x for x in social(monkeypatch, head) if x["code"] == "og-image-broken"]
    assert "not an http(s) URL" in x["finding"]


def test_missing_twitter_card_is_noted(monkeypatch):
    head = PAGE_META + SOCIAL.replace(
        '<meta name="twitter:card" content="summary_large_image">', ""
    )
    (x,) = [x for x in social(monkeypatch, head, PNG) if x["code"] == "twitter-missing"]
    assert x["severity"] == "info"
