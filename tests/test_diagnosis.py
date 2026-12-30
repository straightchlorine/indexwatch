"""What Google's answers say about a URL: the state table, the evidence rules, the findings of a page, the rich
results and the URLs outside the sitemap. Built from real answers (tests/fixtures/gsc, hosts renamed to example.dev);
the page rows and sitemap facts around them are made here."""

import copy
import csv
import json
from pathlib import Path

import pytest
from helpers import BLOG, DATA, HOME, PORTAL, TOOLS, WIKI, gsc, known, page
from helpers import site_facts as facts

from indexwatch import diagnosis, output, urltools

RAW = gsc("inspections.json")
SITEMAPS = {
    m["path"]: {"downloaded": m["lastDownloaded"], "submitted": m["lastSubmitted"]}
    for m in gsc("sitemaps.json")
}
ACTION_HREFLANG = (
    'declare the pair in the page head (<link rel="alternate" hreflang>) or in the sitemap (<xhtml:link>), '
    "in both versions"
)
ACTION_LINKS = "Google lists only a sample of the pages that link here: if no page of the site links here, link to it from the home page or the navigation"
ACTION_RECRAWL = (
    "request indexing in Search Console, and link to it from a page Google has indexed"
)


@pytest.fixture(autouse=True)
def settings(cfg):
    cfg("")  # min_words 50


def answer(url, **changes):
    """The real answer for the URL, with keys of its indexStatusResult changed."""
    a = copy.deepcopy(RAW[url])
    a["indexStatusResult"].update(changes)
    return a


def hreflang(lang, *links, sitemap=()):
    """The stored hreflang of a page: its head links and, when it has any, the pairs of its sitemap <url>."""
    return json.dumps(
        {
            "lang": lang,
            "links": [[c, u] for c, u in links],
            **({"sitemap": [[c, u] for c, u in sitemap]} if sitemap else {}),
        }
    )


def finding(url, ans, row, site, code=None):
    """The one finding of a page (of the code, when it has several)."""
    found = [
        f
        for f in diagnosis.url_findings(url, ans, row, site)
        if code in (None, f["code"])
    ]
    assert len(found) == 1, found
    return found[0]


def blog_site():
    """The Polish pages at / and the English ones at /en/, as in the real site: the twins are indexed."""
    pages = [
        page(f"{BLOG}/02-eda/", g_indexed=1, hreflang=hreflang("pl")),
        page(f"{BLOG}/03-regression-laptime/", g_indexed=1, hreflang=hreflang("pl")),
        page(f"{BLOG}/04-classification-podium/", g_indexed=1, hreflang=hreflang("pl")),
        page(f"{BLOG}/en/02-eda/", hreflang=hreflang("en")),
        page(f"{BLOG}/en/03-regression-laptime/", hreflang=hreflang("en")),
        page(f"{BLOG}/en/04-classification-podium/", hreflang=hreflang("en")),
    ]
    return pages, facts(pages, gsc_maps=SITEMAPS)


# ---------------------------------------------------------------- the table of states
def test_every_state_label_and_alias_resolves_to_a_label_of_the_table():
    for label in diagnosis.GOOGLE_STATES:
        assert diagnosis.state_label(label) == label
        assert diagnosis.state_label(label.upper()) == label

    for alias, label in diagnosis.STATE_ALIASES.items():
        assert label in diagnosis.GOOGLE_STATES
        assert diagnosis.state_label(alias) == label

    assert len(diagnosis.GOOGLE_STATES) == 23 and diagnosis.INDEXED == tuple(
        list(diagnosis.GOOGLE_STATES)[:4]
    )
    assert diagnosis.GOOGLE_STATES["Submitted and indexed"][:2] == (None, None)


def test_state_label_reads_the_three_spellings_of_the_real_export():
    assert (
        diagnosis.state_label("Excluded by ‘noindex’ tag") == "Excluded by 'noindex' tag"
    )
    assert diagnosis.state_label("Discovered – currently not indexed") == DISCOVERED

    assert (
        diagnosis.state_label("Alternative page with proper canonical tag")
        == "Alternate page with proper canonical tag"
    )
    assert (
        diagnosis.state_label("Submitted URL marked 'noindex'")
        == "Excluded by 'noindex' tag"
    )

    assert diagnosis.state_label("URL is not on Google") == "URL is unknown to Google"
    assert (
        diagnosis.state_label("Indexed though blocked by robots.txt")
        == "Indexed, though blocked by robots.txt"
    )


def test_every_reason_of_the_real_export_is_a_state_of_the_table():
    path = Path(__file__).parent / "fixtures" / "gsc" / "export" / "Critical issues.csv"
    with open(path, encoding="utf-8", newline="") as f:
        reasons = [r["Reason"] for r in csv.DictReader(f)]

    assert len(reasons) == 9
    assert all(diagnosis.state_label(r) in diagnosis.GOOGLE_STATES for r in reasons), (
        reasons
    )


def test_an_unknown_state_text_comes_back_as_ascii_and_the_table_is_ascii():
    assert diagnosis.state_label("Something – new  ‘here’") == "Something - new 'here'"
    assert diagnosis.state_label("") == ""

    for label, row in diagnosis.GOOGLE_STATES.items():
        assert label.isascii() and all(x is None or x.isascii() for x in row), label
        assert row[0] in (None, "info", "warning", "error") and row[1] in (
            None,
            "info",
            "warning",
            "error",
        )
        assert (row[0] is None) == (label == "Submitted and indexed")
        assert row[2] or row[0] is None  # a state with a severity has a cause and fixes
        assert row[3] and row[4] or row[0] is None


DISCOVERED = "Discovered - currently not indexed"


# ---------------------------------------------------------------- the real cases, one finding each
def test_blog_english_page_with_an_indexed_polish_twin_and_no_hreflang():
    pages, site = blog_site()
    url = f"{BLOG}/en/02-eda/"

    f = finding(url, RAW[url], pages[3], site)
    assert (f["code"], f["severity"], f["source"], f["where"]) == (
        "google-not-indexed",
        "warning",
        "Google",
        "blog.example.dev/en/02-eda/",
    )

    assert f["finding"] == "Crawled - currently not indexed"
    assert f["detail"] == (
        "PL version /02-eda/ is indexed, no hreflang between them; "
        "Google names only the sitemap as linking here"
    )

    assert (
        f["action"] == f"{ACTION_HREFLANG}; {ACTION_LINKS}"
    )  # the pair of versions and the links the sentence names: both fixes, not the first of one topic
    assert f["link"] == RAW[url]["inspectionResultLink"]


def test_blog_pages_with_one_referrer_say_which_and_share_the_action():
    pages, site = blog_site()
    got = {}
    for i, n in (
        (3, "02-eda"),
        (4, "03-regression-laptime"),
        (5, "04-classification-podium"),
    ):
        url = f"{BLOG}/en/{n}/"
        got[n] = finding(url, RAW[url], pages[i], site)

    assert got["03-regression-laptime"]["detail"] == (
        "PL version /03-regression-laptime/ is indexed, no hreflang between them; "
        "Google names only /en/05-error-analysis/ as linking here"
    )
    assert got["04-classification-podium"]["detail"].endswith(
        "Google names only /en/05-error-analysis/ as linking here"
    )

    assert len({f["action"] for f in got.values()}) == 1  # one group
    assert got["03-regression-laptime"]["action"] == f"{ACTION_HREFLANG}; {ACTION_LINKS}"
    assert output.plain(got["02-eda"]["detail"]) == got["02-eda"]["detail"]


def test_tools_home_page_unknown_to_google_while_its_sitemap_was_read():
    url = f"{TOOLS}/"
    pages = [
        page(url, lastmod="2026-11-13", hreflang=hreflang("pl")),
        page(f"{TOOLS}/en/", g_indexed=1, hreflang=hreflang("en")),
    ]
    site = facts(pages, {url: f"{TOOLS}/sitemap.xml"}, SITEMAPS)

    f = finding(url, RAW[url], pages[0], site)
    assert f["finding"] == "URL is unknown to Google" and f["severity"] == "warning"
    assert f["detail"] == (
        "in /sitemap.xml, read 2026-11-26; page changed 2026-11-13; "
        "EN version /en/ is indexed, no hreflang between them"
    )
    assert f["action"] == f"{ACTION_RECRAWL}; {ACTION_HREFLANG}"


def test_docs_portal_thin_pages_with_one_referrer():
    pages = {
        n: page(f"{PORTAL}/{n}/", words=w, lastmod="2026-10-20")
        for n, w in (("about", 109), ("architecture", 242))
    }

    site = facts(list(pages.values()))
    for n, w in (("about", 109), ("architecture", 242)):
        f = finding(f"{PORTAL}/{n}/", RAW[f"{PORTAL}/{n}/"], pages[n], site)
        assert f["finding"] == "Crawled - currently not indexed"
        assert (
            f["detail"]
            == f"{w} words of text; Google names only /getting-started/ as linking here"
        )
        assert f["action"] == f"add text that is not on other pages; {ACTION_LINKS}"


def test_a_page_crawled_before_its_last_change_with_only_the_sitemap_linking():
    url = f"{HOME}/blog/speech-interrupt-handling"
    row = page(url, lastmod="2026-10-12")

    f = finding(url, RAW[url], row, facts([row]))
    assert (
        f["detail"]
        == "crawled 2026-09-15, before the page changed 2026-10-12; Google names only the sitemap as linking here"
    )
    assert (
        f["action"]
        == f"request indexing in Search Console so Google reads the current version; {ACTION_LINKS}"
    )
    assert f["severity"] == "warning"


def test_a_page_discovered_and_never_crawled():
    url = f"{HOME}/work/watchdog"
    row = page(url, lastmod="2026-10-01")
    f = finding(url, RAW[url], row, facts([row], {url: f"{HOME}/sitemap.xml"}, SITEMAPS))
    assert f["finding"] == DISCOVERED
    assert (
        f["detail"] == "not crawled yet; Google names only the sitemap as linking here"
    )
    assert f["action"] == ACTION_LINKS


def test_a_new_page_whose_sitemap_was_read_before_it_changed():
    url = f"{DATA}/data-platform/kafka-streaming/"
    row = page(url, lastmod="2026-10-21")

    f = finding(url, RAW[url], row, facts([row], {url: f"{DATA}/sitemap.xml"}, SITEMAPS))
    assert f["detail"] == ("in /sitemap.xml, read 2026-11-21; page changed 2026-10-21")
    assert f["action"] == ACTION_RECRAWL


def test_a_page_in_a_sitemap_that_search_console_does_not_have():
    url = "https://shop.example.dev/"
    row = page(url)
    site = facts([row], {url: "https://shop.example.dev/sitemap.xml"}, SITEMAPS)

    f = finding(url, RAW[url], row, site)
    assert f["finding"] == "URL is unknown to Google"
    assert (
        f["detail"]
        == "listed in shop.example.dev/sitemap.xml, which is not in Search Console"
    )
    assert f["action"] == "submit the sitemap: indexwatch submit --apply"


def test_a_tracked_wiki_page_whose_canonical_only_javascript_sets():
    url = f"{WIKI}/t/Rojda_Sekers%C3%B6z"  # the sitemap URL; Google inspected it with ?size=8000
    real = RAW[f"{url}?size=8000"]
    row = page(url, canonical=None)

    f = finding(url, real, row, facts([row]))
    assert f["finding"] == "Crawled - currently not indexed"
    assert f["detail"] == (
        "your canonical wiki.example.dev/t/Rojda_Sekers%C3%B6z is set only by JavaScript; the server HTML has none; "
        "Google chose /t/Rojda_Sekers%C3%B6z?size=8000 over your canonical /t/Rojda_Sekers%C3%B6z; "
        "Google names only /t/Evil_(Swedish_TV_series)?size=8000 as linking here"
    )
    assert f["action"] == (
        "put the canonical link in the server HTML; "
        f"drop ?size= from your internal links: Google keeps the URL your links use; {ACTION_LINKS}"
    )


def test_an_indexed_wiki_page_whose_canonical_google_did_not_take():
    url = f"{WIKI}/t/%C3%81nimas_Trujano_(film)"
    real = RAW[f"{url}?size=32000"]
    row = page(url, g_indexed=1, canonical=None)

    found = diagnosis.url_findings(url, real, row, facts([row]))
    assert [x["code"] for x in found] == [
        "google-canonical-differs"
    ]  # the breadcrumbs of the page have no issue

    f = found[0]
    assert (
        f["finding"]
        == f"Google chose another canonical: wiki.example.dev{url[len(WIKI) :]}?size=32000"
    )
    assert f["detail"].startswith("your canonical wiki.example.dev/t/")
    assert "drop ?size= from your internal links" in f["action"]
    assert f["severity"] == "warning"


def test_the_real_indexed_pages_have_nothing_to_report():
    pages, site = blog_site()
    for url, row in (
        (f"{BLOG}/02-eda/", pages[0]),
        (f"{BLOG}/04-classification-podium/", pages[2]),
    ):
        assert diagnosis.url_findings(url, RAW[url], row, site) == []

    url = f"{WIKI}/t/13th_Youth_in_Film_Awards"
    row = page(url, g_indexed=1)
    assert (
        diagnosis.url_findings(url, RAW[url], row, facts([row])) == []
    )  # a Breadcrumbs item with no issue


# ---------------------------------------------------------------- the rules one by one
def idx_of(url, **changes):
    return answer(url, **changes)["indexStatusResult"]


def test_r1_a_page_that_is_fine_now_lowers_the_error_to_a_warning():
    url = f"{PORTAL}/about/"
    ans = answer(
        url,
        coverageState="Not found (404)",
        pageFetchState="NOT_FOUND",
        lastCrawlTime="2026-10-30T05:08:16Z",
        referringUrls=[],
    )

    row = page(url)
    f = finding(url, ans, row, facts([row]))
    assert f["severity"] == "warning" and f["finding"] == "Not found (404)"
    assert f["detail"] == "Google got 404 on 2026-10-30; the page answers 200 now"
    assert (
        f["action"]
        == "request indexing in Search Console, or Validate fix in the Page indexing report"
    )

    gone = page(url, status=404, words=None, canonical=None)
    f = finding(url, ans, gone, facts([gone]))
    assert (
        f["severity"] == "error"
        and f["action"] == diagnosis.GOOGLE_STATES["Not found (404)"][3]
    )
    assert f["detail"] == "the URL answers 404"  # no rule speaks: the cause of the state


def test_r1_noindex_that_the_page_no_longer_has():
    url = f"{PORTAL}/about/"
    ans = answer(
        url,
        coverageState="Excluded by ‘noindex’ tag",
        indexingState="BLOCKED_BY_META_TAG",
        lastCrawlTime="2026-10-30T05:08:16Z",
        referringUrls=[],
    )

    row = page(url)
    f = finding(url, ans, row, facts([row]))
    assert f["finding"] == "Excluded by 'noindex' tag" and f["severity"] == "warning"
    assert f["detail"] == "Google saw noindex on 2026-10-30; the page has none now"

    still = facts([row], codes={url: {"noindex-meta"}})  # this run's audit still sees it
    f = finding(url, ans, row, still)
    assert f["severity"] == "error" and "has none now" not in f["detail"]


SCRIPT_NOINDEX = "the server HTML has no noindex; if your JavaScript adds one, Google sees it when it renders the page"


def shell_pages():
    """Three pages of one host that serve the same HTML, the first the page of the answers."""
    return [page(f"{PORTAL}/{n}/", html_hash="abc") for n in ("about", "other", "third")]


def noindex_answer(url):
    return answer(
        url,
        coverageState="Excluded by \u2018noindex\u2019 tag",
        indexingState="BLOCKED_BY_META_TAG",
        lastCrawlTime="2026-10-30T05:08:16Z",
        referringUrls=[],
    )


def test_r1b_a_page_of_an_app_shell_does_not_claim_that_the_noindex_is_gone():
    shell = shell_pages()
    url = shell[0]["url"]
    f = finding(url, noindex_answer(url), shell[0], facts(shell))

    assert f["detail"] == SCRIPT_NOINDEX
    assert "has none now" not in f["detail"] and "request indexing" not in f["action"]
    assert f["action"] == diagnosis.GOOGLE_STATES["Excluded by 'noindex' tag"][3]
    assert f["severity"] == "error"  # nothing shows that the trouble is over


def test_r1b_two_pages_with_one_html_are_no_app_shell():
    two = shell_pages()[:2]
    url = two[0]["url"]
    f = finding(url, noindex_answer(url), two[0], facts(two))

    assert f["detail"] == "Google saw noindex on 2026-10-30; the page has none now"


def test_r1b_a_page_with_no_real_text_is_judged_the_same_way():
    row = page(f"{PORTAL}/about/", words=3)
    url = row["url"]
    f = finding(url, noindex_answer(url), row, facts([row]))

    assert f["detail"] == SCRIPT_NOINDEX
    assert f["action"] == diagnosis.GOOGLE_STATES["Excluded by 'noindex' tag"][3]


def test_r1b_is_silent_when_the_page_still_shows_noindex_or_is_not_a_200():
    shell = shell_pages()
    url = shell[0]["url"]
    ans = noindex_answer(url)["indexStatusResult"]

    still = facts(shell, codes={url: {"noindex-meta"}})
    assert diagnosis.rule_noindex_by_script(url, ans, shell[0], still) is None
    assert diagnosis.rule_noindex_by_script(url, ans, None, facts(shell)) is None

    gone = {**shell[0], "status": 404}
    assert diagnosis.rule_noindex_by_script(url, ans, gone, facts(shell)) is None


def test_r1_still_speaks_for_a_fetch_problem_of_an_app_shell_page():
    shell = shell_pages()
    url = shell[0]["url"]
    ans = answer(
        url,
        coverageState="Not found (404)",
        pageFetchState="NOT_FOUND",
        lastCrawlTime="2026-10-30T05:08:16Z",
        referringUrls=[],
    )

    f = finding(url, ans, shell[0], facts(shell))
    assert f["detail"] == "Google got 404 on 2026-10-30; the page answers 200 now"


def test_r1_does_not_apply_to_a_soft_404_or_a_robots_block_or_a_page_that_is_not_200():
    url = f"{PORTAL}/about/"
    row = page(url)
    for fetch in ("SOFT_404", "BLOCKED_ROBOTS_TXT"):
        ans = answer(
            url,
            coverageState="Soft 404",
            pageFetchState=fetch,
            lastCrawlTime="2026-10-30T05:08:16Z",
        )
        assert finding(url, ans, row, facts([row]))["severity"] == "error"

    ans = answer(
        url,
        coverageState="Not found (404)",
        pageFetchState="NOT_FOUND",
        lastCrawlTime="2026-10-30T05:08:16Z",
    )

    assert (
        diagnosis.rule_fixed_since_crawl(
            url, ans["indexStatusResult"], page(url, status=301), facts([row])
        )
        is None
    )

    assert (
        diagnosis.rule_fixed_since_crawl(
            url, ans["indexStatusResult"], None, facts([row])
        )
        is None
    )

    no_crawl = answer(
        url,
        coverageState="Not found (404)",
        pageFetchState="NOT_FOUND",
        lastCrawlTime="",
    )

    assert (
        diagnosis.rule_fixed_since_crawl(
            url, no_crawl["indexStatusResult"], row, facts([row])
        )
        is None
    )


def test_r2_and_r3_only_for_unknown_or_discovered_pages_in_a_listed_sitemap():
    url = f"{DATA}/data-platform/kafka-streaming/"
    row, sm = page(url, lastmod="2026-10-21"), f"{DATA}/sitemap.xml"
    idx = idx_of(url)
    site = facts([row], {url: sm}, SITEMAPS)

    assert (
        diagnosis.rule_unsubmitted_sitemap(url, idx, row, site) is None
    )  # the sitemap is in Search Console
    assert diagnosis.rule_sitemap_read(url, idx, row, site)[1:] == (
        "recrawl",
        ACTION_RECRAWL,
    )

    not_there = facts([row], {url: sm}, {})
    assert diagnosis.rule_unsubmitted_sitemap(url, idx, row, not_there)[1] == "sitemap"
    assert diagnosis.rule_sitemap_read(url, idx, row, not_there) is None

    discovered = {**idx, "coverageState": DISCOVERED}
    assert (
        diagnosis.rule_unsubmitted_sitemap(url, discovered, row, not_there) is not None
    )
    assert (
        diagnosis.rule_sitemap_read(url, discovered, row, site) is None
    )  # R3 is for unknown pages only

    crawled = {**idx, "coverageState": "Crawled - currently not indexed"}
    assert diagnosis.rule_unsubmitted_sitemap(url, crawled, row, not_there) is None
    assert (
        diagnosis.rule_unsubmitted_sitemap(url, idx, None, not_there) is None
    )  # a URL outside the sitemaps
    assert (
        diagnosis.rule_unsubmitted_sitemap(url, idx, row, facts([row])) is None
    )  # listed nowhere known


def test_r3_the_sitemap_was_read_before_the_page_changed_or_not_at_all():
    url = f"{DATA}/data-platform/kafka-streaming/"
    sm, idx = f"{DATA}/sitemap.xml", idx_of(url)
    late = page(url, lastmod="2026-11-22")  # read on 2026-11-21

    got = diagnosis.rule_sitemap_read(url, idx, late, facts([late], {url: sm}, SITEMAPS))
    assert got[0] == (
        "in /sitemap.xml, read 2026-11-21, before the page changed 2026-11-22"
    )
    assert (
        got[2]
        == "resubmit the sitemap (indexwatch submit --apply --force), then request indexing in Search Console"
    )

    unread = {sm: {"downloaded": None, "submitted": "2026-11-01T00:00:00Z"}}
    got = diagnosis.rule_sitemap_read(url, idx, late, facts([late], {url: sm}, unread))
    assert got[0] == "in /sitemap.xml, which Google has not read yet"

    nolm = page(url)  # no lastmod: nothing to compare
    got = diagnosis.rule_sitemap_read(url, idx, nolm, facts([nolm], {url: sm}, SITEMAPS))
    assert got[0] == "in /sitemap.xml, read 2026-11-21"


def test_r3_a_sitemap_read_on_the_day_of_the_change_is_not_read_before_it():
    url = f"{DATA}/data-platform/kafka-streaming/"
    sm = f"{DATA}/sitemap.xml"  # read on 2026-11-21
    same_day = page(url, lastmod="2026-11-21")

    got = diagnosis.rule_sitemap_read(
        url, idx_of(url), same_day, facts([same_day], {url: sm}, SITEMAPS)
    )
    assert got[0] == ("in /sitemap.xml, read 2026-11-21; page changed 2026-11-21")
    assert got[2] == ACTION_RECRAWL  # no resubmit: the sitemap was read after the change


# ---------------------------------------------------------------- a state with no choice keeps its own fix
SPEECH = f"{HOME}/blog/speech-interrupt-handling"
SITEMAP = f"{HOME}/sitemap.xml"
FIXED_FAMILIES = {  # one state of each family: the facts the rules would answer to
    "Excluded by 'noindex' tag": {"indexingState": "BLOCKED_BY_META_TAG"},
    "Not found (404)": {"pageFetchState": "NOT_FOUND"},
    "Blocked due to unauthorized request (401)": {"pageFetchState": "ACCESS_DENIED"},
    "Blocked due to access forbidden (403)": {"pageFetchState": "ACCESS_FORBIDDEN"},
    "Blocked due to other 4xx issue": {"pageFetchState": "BLOCKED_4XX"},
    "Blocked by robots.txt": {"robotsTxtState": "DISALLOWED"},
    "Indexed, though blocked by robots.txt": {"robotsTxtState": "DISALLOWED"},
    "Page with redirect": {"googleCanonical": f"{HOME}/blog/new"},
    "Server error (5xx)": {"pageFetchState": "SERVER_ERROR"},
    "Redirect error": {"pageFetchState": "REDIRECT_ERROR"},
    "Blocked by page removal tool": {},
    "Page removed because of legal complaint": {},
    "Crawl anomaly": {"pageFetchState": "INTERNAL_CRAWL_ERROR"},
}


def thin_changed_page_in_state(state, **more):
    """The real voice page in `state`: crawled before its last change, with 5 words, only the sitemap links to it,
    and the page itself answers 404 now (so that R1 does not say the trouble is over)."""
    ans = answer(
        SPEECH, coverageState=state, verdict="NEUTRAL", referringUrls=[SITEMAP], **more
    )
    row = page(SPEECH, lastmod="2026-10-12", words=5, status=404)
    site = facts([row], {SPEECH: SITEMAP}, SITEMAPS)
    return ans, row, site


@pytest.mark.parametrize(
    "state, more", list(FIXED_FAMILIES.items()), ids=list(FIXED_FAMILIES)
)
def test_the_fix_of_a_state_with_no_choice_survives_the_rules(state, more):
    assert state in diagnosis.FIXED_STATES
    ans, row, site = thin_changed_page_in_state(state, **more)

    (f,) = [
        x
        for x in diagnosis.url_findings(SPEECH, ans, row, site)
        if x["finding"] == state
    ]
    assert f["action"] == diagnosis.GOOGLE_STATES[state][3]

    for said in ("before the page changed", "words of text", "Google names only"):
        assert said not in f.get("detail", ""), (
            said
        )  # no rule of the other states speaks


def test_the_rules_add_to_the_fix_of_a_state_with_no_choice_and_do_not_replace_it():
    other = f"{HOME}/blog/other"
    ans, row, site = thin_changed_page_in_state(
        "Excluded by 'noindex' tag", googleCanonical=other, userCanonical=SPEECH
    )

    (f,) = [
        x
        for x in diagnosis.url_findings(SPEECH, ans, row, site)
        if x["code"] == "google-not-indexed"
    ]
    assert f["detail"] == "Google indexes example.dev/blog/other instead"
    own = diagnosis.GOOGLE_STATES["Excluded by 'noindex' tag"][3]
    assert f["action"] == f"{own}; {diagnosis.ONE_URL_FIX}"


def test_r1_replaces_the_fix_of_a_404_that_the_page_has_got_over():
    ans, row, site = thin_changed_page_in_state(
        "Not found (404)",
        pageFetchState="NOT_FOUND",
        lastCrawlTime="2026-11-10T07:00:00Z",
    )
    row["status"] = 200

    (f,) = [
        x
        for x in diagnosis.url_findings(SPEECH, ans, row, site)
        if x["code"] == "google-not-indexed"
    ]
    assert f["detail"].startswith(
        "Google got 404 on 2026-11-10; the page answers 200 now"
    )
    assert f["action"].startswith("request indexing in Search Console, or Validate fix")
    assert "restore the page" not in f["action"]


def test_an_indexing_state_of_robots_txt_is_not_called_noindex():
    ans = answer(
        SPEECH,
        verdict="PASS",
        coverageState="Submitted and indexed",
        indexingState="BLOCKED_BY_ROBOTS_TXT",
    )

    row = page(SPEECH, g_indexed=1)
    (f,) = [
        x
        for x in diagnosis.url_findings(SPEECH, ans, row, facts([row]))
        if x["code"] == "google-indexing-forbidden"
    ]
    assert f["finding"] == "robots.txt does not let Google index it; Google will drop it"
    assert "noindex" not in f["finding"] + f["action"]
    assert f["action"] == "remove the Disallow rule that matches it"


def test_a_known_url_in_a_state_with_no_choice_keeps_its_fix_too():
    url = f"{HOME}/old"
    ans = answer(
        SPEECH,
        coverageState="Not found (404)",
        googleCanonical=f"{HOME}/blog/other",
        userCanonical=None,
    )

    (f,) = diagnosis.known_url_findings(
        "example.dev", [{"url": url, "impressions": 1}], {url: ans}, facts([])
    )
    assert f["action"].startswith("redirect it if other sites link to it")
    assert diagnosis.ONE_URL_FIX in f["action"]


@pytest.mark.parametrize(
    "state, text, crawl, links",
    [
        (UNKNOWN := "URL is unknown to Google", False, False, True),
        (DISCOVERED, False, False, True),
        ("Crawled - currently not indexed", True, True, True),
        ("Duplicate without user-selected canonical", True, True, False),
        ("Duplicate, Google chose different canonical than user", True, True, False),
        ("Soft 404", True, True, False),
        ("Alternate page with proper canonical tag", False, False, False),
        ("Not found (404)", False, False, False),
        ("Excluded by 'noindex' tag", False, False, False),
        ("Page with redirect", False, False, False),
        ("Blocked by robots.txt", False, False, False),
    ],
)
def test_each_rule_speaks_only_in_the_states_where_it_can_be_the_reason(
    state, text, crawl, links
):
    """R7 and R8 (text) and R4 (a crawl older than the page) for the states Google read the page in; R12 and R13
    (the links) for the states Google has not read it or read it and passed."""
    row = page(SPEECH, lastmod="2026-10-12", words=5)
    thin = page(SPEECH, words=100)
    idx = idx_of(SPEECH, coverageState=state, referringUrls=[SITEMAP])
    site = facts([row], {SPEECH: SITEMAP}, SITEMAPS)

    assert bool(diagnosis.rule_shell(SPEECH, idx, row, site)) is text
    assert bool(diagnosis.rule_thin(SPEECH, idx, thin, site)) is text
    assert bool(diagnosis.rule_crawled_before_change(SPEECH, idx, row, site)) is crawl
    assert bool(diagnosis.rule_only_sitemap_links(SPEECH, idx, row, site)) is links

    one = {**idx, "referringUrls": [f"{HOME}/blog/"]}
    assert bool(diagnosis.rule_one_referrer(SPEECH, one, row, site)) is links


def test_r4_the_page_changed_after_the_crawl_and_not_when_it_is_the_same_day():
    url = f"{HOME}/blog/speech-interrupt-handling"
    idx = idx_of(url)
    site = facts([page(url)])

    assert (
        diagnosis.rule_crawled_before_change(
            url, idx, page(url, lastmod="2026-10-12"), site
        )[1]
        == "recrawl"
    )

    assert (
        diagnosis.rule_crawled_before_change(
            url, idx, page(url, lastmod="2026-09-15"), site
        )
        is None
    )
    assert (
        diagnosis.rule_crawled_before_change(
            url, idx, page(url, lastmod="2026-09-01"), site
        )
        is None
    )

    assert (
        diagnosis.rule_crawled_before_change(
            url, idx, page(url, lastmod="2026-10-12T08:00:00Z"), site
        )
        is not None
    )

    assert diagnosis.rule_crawled_before_change(url, idx, page(url), site) is None
    assert (
        diagnosis.rule_crawled_before_change(
            url, idx, page(url, lastmod="2026-02-30"), site
        )
        is None
    )  # not a date

    never = idx_of(f"{HOME}/work/watchdog")
    assert (
        diagnosis.rule_crawled_before_change(
            url, never, page(url, lastmod="2026-10-12"), site
        )
        is None
    )


def test_r5_only_for_a_discovered_url_with_no_crawl():
    url = f"{HOME}/work/watchdog"
    idx, row = idx_of(url), page(url)

    assert diagnosis.rule_never_crawled(url, idx, row, facts([row])) == (
        "not crawled yet",
        None,
        None,
    )

    assert (
        diagnosis.rule_never_crawled(
            url, {**idx, "lastCrawlTime": "2026-10-01T00:00:00Z"}, row, facts([row])
        )
        is None
    )

    assert (
        diagnosis.rule_never_crawled(
            url, {**idx, "coverageState": "URL is unknown to Google"}, row, facts([row])
        )
        is None
    )


def test_r6_the_hreflang_links_between_two_versions():
    url, twin = f"{BLOG}/en/02-eda/", f"{BLOG}/02-eda/"
    idx = idx_of(url)

    def said(mine, theirs, twin_indexed=1):
        pages = [
            page(url, hreflang=mine),
            page(twin, g_indexed=twin_indexed, hreflang=theirs),
        ]
        return diagnosis.rule_twin_no_hreflang(url, idx, pages[0], facts(pages))

    both = said(hreflang("en", ("pl", twin)), hreflang("pl", ("en", url)))
    assert both == (
        "PL version /02-eda/ is indexed; hreflang in place",
        None,
        None,
    )

    one = said(hreflang("en", ("pl", twin)), hreflang("pl"))
    assert (
        one[0] == "PL version /02-eda/ is indexed, hreflang only one way"
        and one[1] == "hreflang"
    )

    other_way = said(hreflang("en"), hreflang("pl", ("en", url)))
    assert "only one way" in other_way[0]

    none = said(hreflang("en"), hreflang("pl"))
    assert none[0].endswith("no hreflang between them") and none[2] == ACTION_HREFLANG

    unaudited = said(None, hreflang("pl"))  # no stored links: no claim about them
    assert unaudited == ("PL version /02-eda/ is indexed", None, None)

    nolang = said(hreflang("en"), hreflang(""))
    assert nolang[0].startswith("other version /02-eda/ is indexed")
    assert (
        said(hreflang("en"), hreflang("pl"), twin_indexed=0) is None
    )  # the twin is not indexed


def test_r6_counts_a_pair_declared_in_the_sitemap_like_one_in_the_head():
    url, twin = f"{BLOG}/en/02-eda/", f"{BLOG}/02-eda/"
    idx = idx_of(url)

    def said(mine, theirs):
        pages = [page(url, hreflang=mine), page(twin, g_indexed=1, hreflang=theirs)]
        return diagnosis.rule_twin_no_hreflang(url, idx, pages[0], facts(pages))

    en = hreflang("en", sitemap=[("en", url), ("pl", twin), ("x-default", twin)])
    pl = hreflang("pl", sitemap=[("pl", twin), ("en", url), ("x-default", twin)])

    assert said(en, pl) == (
        "PL version /02-eda/ is indexed; pair declared in the sitemap",
        None,
        None,
    )  # no finding to act on

    mixed = said(
        hreflang("en", ("pl", twin)), pl
    )  # one way in the head, the other in the sitemap
    assert mixed == (
        "PL version /02-eda/ is indexed; pair declared in the sitemap",
        None,
        None,
    )

    only_sitemap_one_way = said(en, hreflang("pl", sitemap=[("pl", twin)]))
    assert only_sitemap_one_way[0].endswith("hreflang only one way")
    other_way = said(hreflang("en", sitemap=[("en", url)]), pl)
    assert "only one way" in other_way[0]

    head_one_way_sitemap_the_same_way = said(
        hreflang("en", ("pl", twin), sitemap=[("pl", twin)]), hreflang("pl")
    )
    assert "only one way" in head_one_way_sitemap_the_same_way[0]

    nothing = said(
        hreflang("en", sitemap=[("en", url)]), hreflang("pl", sitemap=[("pl", twin)])
    )
    assert nothing[0].endswith("no hreflang between them")
    assert (
        "page head" in nothing[2] and "sitemap" in nothing[2]
    )  # not only "add <link> tags"
    assert nothing[2] == ACTION_HREFLANG


def test_blog_pair_declared_in_the_sitemap_gives_no_hreflang_finding_or_advice():
    pages, _ = blog_site()
    en, pl = f"{BLOG}/en/02-eda/", f"{BLOG}/02-eda/"
    pairs = [("pl", pl), ("en", en), ("x-default", pl)]
    pages = [
        {**p, "hreflang": hreflang("pl" if p["url"] == pl else "en", sitemap=pairs)}
        if p["url"] in (en, pl)
        else p
        for p in pages
    ]

    f = finding(
        en,
        RAW[en],
        next(p for p in pages if p["url"] == en),
        facts(pages, gsc_maps=SITEMAPS),
    )
    assert "no hreflang between" not in f["detail"] and "only one way" not in f["detail"]
    assert f["detail"].startswith(
        "PL version /02-eda/ is indexed; pair declared in the sitemap"
    )
    assert f["action"] != ACTION_HREFLANG and "hreflang" not in f["action"]


def test_r6_finds_the_twin_by_adding_a_language_folder_too():
    url = f"{BLOG}/02-eda/"  # a Polish page that Google does not index, its English twin is
    pages = [
        page(url, hreflang=hreflang("pl")),
        page(f"{BLOG}/en/02-eda/", g_indexed=1, hreflang=hreflang("en")),
    ]
    site = facts(pages)
    assert site["languages"] == ["en"]

    got = diagnosis.rule_twin_no_hreflang(
        url, idx_of(f"{BLOG}/en/02-eda/"), pages[0], site
    )
    assert got[0].startswith("EN version /en/02-eda/ is indexed")

    other_state = {**idx_of(f"{BLOG}/en/02-eda/"), "coverageState": "Not found (404)"}
    assert (
        diagnosis.rule_twin_no_hreflang(url, other_state, pages[0], site) is None
    )  # not a state it explains
    assert diagnosis.rule_twin_no_hreflang(url, idx_of(url), None, site) is None


def test_r6_finds_the_twin_on_a_site_where_every_language_has_a_folder():
    en, pl = "https://x.dev/en/a/", "https://x.dev/pl/a/"
    pages = [
        page(en, hreflang=hreflang("en")),
        page(pl, g_indexed=1, hreflang=hreflang("pl")),
    ]
    site = facts(pages)

    assert site["languages"] == ["en", "pl"]
    assert diagnosis.twin_of(en, pages[0], site) == ("/pl/a/", pages[1])
    assert (
        diagnosis.twin_of(pl, pages[1], site) is None
    )  # the English page is not indexed

    root = [
        page("https://x.dev/en/", hreflang=hreflang("en")),
        page("https://x.dev/pl/", g_indexed=1),
    ]
    assert diagnosis.twin_of("https://x.dev/en/", root[0], facts(root))[0] == "/pl/"
    assert (
        diagnosis.twin_of("https://x.dev/en/a/b/", pages[0], site) is None
    )  # no such twin


def test_r7_and_r8_little_text_only_where_text_can_be_the_reason():
    url = f"{PORTAL}/about/"
    idx, site = idx_of(url), facts([])

    got = diagnosis.rule_shell(url, idx, page(url, words=12), site)
    assert got == (
        "only 12 words of text before JavaScript runs",
        "content",
        "prerender the text of this route so Google does not have to run JavaScript",
    )

    assert diagnosis.rule_thin(url, idx, page(url, words=12), site) is None
    assert (
        diagnosis.rule_thin(url, idx, page(url, words=49 + 1), site)[0]
        == "50 words of text"
    )
    assert (
        diagnosis.rule_thin(url, idx, page(url, words=299), site)[0]
        == "299 words of text"
    )
    assert diagnosis.rule_thin(url, idx, page(url, words=300), site) is None

    assert diagnosis.rule_shell(url, idx, page(url, words=50), site) is None
    assert diagnosis.rule_shell(url, idx, page(url, words=None), site) is None
    assert diagnosis.rule_shell(url, idx, page(url, words=5, status=404), site) is None
    assert diagnosis.rule_shell(url, idx, None, site) is None

    noindex = {**idx, "coverageState": "Excluded by 'noindex' tag"}
    assert (
        diagnosis.rule_thin(url, noindex, page(url, words=100), site) is None
    )  # not a reason for noindex


def test_r9_only_when_the_server_html_has_no_canonical_and_the_page_was_audited():
    url = f"{WIKI}/t/Rojda_Sekers%C3%B6z"
    idx = idx_of(f"{url}?size=8000")
    site = facts([])

    got = diagnosis.rule_canonical_js_only(url, idx, page(url, canonical=None), site)
    assert got[1:] == ("canonical-html", "put the canonical link in the server HTML")
    assert diagnosis.rule_canonical_js_only(url, idx, page(url), site) is None

    assert (
        diagnosis.rule_canonical_js_only(
            url, idx, page(url, canonical=None, a_checked=None), site
        )
        is None
    )

    assert (
        diagnosis.rule_canonical_js_only(
            url, idx, page(url, canonical=None, status=404), site
        )
        is None
    )

    assert (
        diagnosis.rule_canonical_js_only(
            url, {**idx, "userCanonical": ""}, page(url, canonical=None), site
        )
        is None
    )
    assert diagnosis.rule_canonical_js_only(url, idx, None, site) is None


def test_r10_and_r11_google_chose_a_url_with_another_query_or_another_url():
    url = f"{WIKI}/t/Rojda_Sekers%C3%B6z"
    site = facts([])
    query = idx_of(f"{url}?size=8000")

    got = diagnosis.rule_canonical_query_only(
        url, query, None, site
    )  # also a URL outside the sitemaps
    assert got == (
        "Google chose /t/Rojda_Sekers%C3%B6z?size=8000 over your canonical /t/Rojda_Sekers%C3%B6z",
        "canonical",
        "drop ?size= from your internal links: Google keeps the URL your links use",
    )
    assert (
        diagnosis.rule_canonical_elsewhere(url, query, None, site) is None
    )  # R10 has it

    more = {
        **query,
        "googleCanonical": f"{url}?size=8000&sort=new",
        "userCanonical": f"{url}?sort=new",
    }
    assert (
        "drop ?size= from"
        in diagnosis.rule_canonical_query_only(url, more, None, site)[2]
    )

    two = {**query, "googleCanonical": f"{url}?a=1&b=2", "userCanonical": url}
    assert (
        "drop ?a= and ?b= from"
        in diagnosis.rule_canonical_query_only(url, two, None, site)[2]
    )

    value = {
        **query,
        "googleCanonical": f"{url}?size=2000",
        "userCanonical": f"{url}?size=8000",
    }
    assert (
        diagnosis.rule_canonical_query_only(url, value, None, site)[2]
        == diagnosis.ONE_URL_FIX
    )  # no new parameter

    elsewhere = {**query, "googleCanonical": f"{WIKI}/t/Other", "userCanonical": url}
    assert diagnosis.rule_canonical_query_only(url, elsewhere, None, site) is None

    got = diagnosis.rule_canonical_elsewhere(url, elsewhere, None, site)
    assert got == (
        "Google indexes wiki.example.dev/t/Other instead",
        "canonical",
        diagnosis.ONE_URL_FIX,
    )

    same = {**query, "googleCanonical": url, "userCanonical": url}
    assert diagnosis.rule_canonical_query_only(url, same, None, site) is None
    assert diagnosis.rule_canonical_elsewhere(url, same, None, site) is None

    slash = {**query, "googleCanonical": f"{url}/", "userCanonical": url}
    assert (
        diagnosis.rule_canonical_elsewhere(url, slash, None, site) is None
    )  # a trailing slash is the same page


def test_r12_r13_and_r14_the_links_that_google_knows():
    url = f"{PORTAL}/about/"
    row, site = page(url), facts([page(url)], gsc_maps=SITEMAPS)
    sitemap = {**idx_of(url), "referringUrls": [f"{PORTAL}/sitemap.xml"]}

    assert diagnosis.rule_only_sitemap_links(url, sitemap, row, site) == (
        "Google names only the sitemap as linking here",
        "links",
        ACTION_LINKS,
    )

    gz = {
        **sitemap,
        "referringUrls": [f"{PORTAL}/sitemap.xml.gz", "https://x.dev/pages/MAP.XML"],
    }
    assert diagnosis.rule_only_sitemap_links(url, gz, row, site) is not None

    named = {
        **sitemap,
        "referringUrls": [f"{PORTAL}/feed", f"{PORTAL}/other"],
        "sitemap": [f"{PORTAL}/feed"],
    }
    assert (
        diagnosis.rule_only_sitemap_links(url, named, row, site) is None
    )  # one is a page

    both = {
        **sitemap,
        "referringUrls": [f"{PORTAL}/sitemap.xml", f"{PORTAL}/getting-started/"],
    }
    assert diagnosis.rule_only_sitemap_links(url, both, row, site) is None
    assert diagnosis.rule_one_referrer(url, both, row, site) is None
    assert (
        diagnosis.rule_only_sitemap_links(url, sitemap, None, site) is None
    )  # not for a URL outside the sitemaps

    one = idx_of(url)
    assert (
        diagnosis.rule_one_referrer(url, one, row, site)[0]
        == "Google names only /getting-started/ as linking here"
    )

    elsewhere = {**one, "referringUrls": ["https://github.com/acme/wiki/pull/37"]}
    assert diagnosis.rule_one_referrer(url, elsewhere, row, site)[0] == (
        "Google names only github.com/acme/wiki/pull/37 as linking here"
    )
    assert diagnosis.rule_one_referrer(url, one, None, site) is None

    home = f"{PORTAL}/"
    assert diagnosis.rule_one_referrer(home, one, row, site) is None
    assert diagnosis.rule_only_sitemap_links(home, sitemap, row, site) is None
    assert diagnosis.rule_one_referrer(f"{home}?p=12", one, row, site) is not None

    none = {**one, "referringUrls": []}
    assert (
        diagnosis.rule_no_referrers(url, none, row, site)[0]
        == "Google names no page or sitemap that links here"
    )

    assert (
        diagnosis.rule_no_referrers(
            url, {**none, "sitemap": [f"{PORTAL}/sitemap.xml"]}, row, site
        )
        is None
    )

    assert (
        diagnosis.rule_no_referrers(
            url, {**none, "coverageState": "URL is unknown to Google"}, row, site
        )
        is None
    )
    assert diagnosis.rule_no_referrers(url, none, None, site) is None

    unknown = {**none, "referringUrls": None}  # a stored answer: not known, not none
    assert diagnosis.rule_no_referrers(url, unknown, row, site) is None
    unlisted = {
        k: v for k, v in none.items() if k != "referringUrls"
    }  # Google leaves the key out when it has none
    assert diagnosis.rule_no_referrers(url, unlisted, row, site) is not None


def test_r15_where_a_redirect_goes_also_for_a_url_outside_the_sitemaps():
    url = f"{WIKI}/old"
    idx = idx_of("http://wiki.example.dev/", googleCanonical=f"{WIKI}/new")

    assert diagnosis.rule_redirect_target(url, idx, None, facts([])) == (
        "redirects to wiki.example.dev/new",
        None,
        None,
    )
    assert (
        diagnosis.rule_redirect_target(
            url, {**idx, "coverageState": DISCOVERED}, None, facts([])
        )
        is None
    )


@pytest.mark.parametrize(
    ("url", "target", "expected"),
    [
        ("http://a.example.dev/x", "https://a.example.dev/x", True),
        ("https://a.example.dev", "https://a.example.dev/", True),
        ("http://a.example.dev", "https://a.example.dev/", True),
        ("http://A.example.dev/", "https://a.example.dev/", True),
        ("https://a.example.dev/old", "https://a.example.dev/new", False),
        ("http://a.example.dev/", "https://b.example.dev/", False),
        ("https://a.example.dev/x", "http://a.example.dev/x", False),
        ("https://a.example.dev/x", "https://a.example.dev/x/", False),
        ("http://a.example.dev/x?a=1", "https://a.example.dev/x", False),
    ],
)
def test_r15_an_http_to_https_or_bare_host_slash_redirect_is_expected(
    url, target, expected
):
    assert diagnosis.is_expected_redirect(url, target) is expected

    idx = idx_of("http://wiki.example.dev/", googleCanonical=target)
    got = diagnosis.rule_redirect_target(url, idx, None, facts([]))
    assert (got is None) is expected


def test_r15_says_nothing_of_a_redirect_whose_target_google_does_not_name():
    url = f"{WIKI}/old"
    idx = {"coverageState": "Page with redirect"}

    assert diagnosis.rule_redirect_target(url, idx, None, facts([])) is None
    assert (
        diagnosis.rule_redirect_target(
            url, {**idx, "googleCanonical": None}, None, facts([])
        )
        is None
    )


def test_the_rules_that_are_for_pages_say_nothing_of_a_url_outside_the_sitemaps():
    site = facts([], gsc_maps=SITEMAPS)
    for url, ans in RAW.items():
        idx = ans["indexStatusResult"]
        for rule in diagnosis.RULES:
            got = rule(url, idx, None, site)
            if got:
                assert rule in (
                    diagnosis.rule_canonical_query_only,
                    diagnosis.rule_canonical_elsewhere,
                    diagnosis.rule_redirect_target,
                ), (url, rule.__name__)

    assert len(diagnosis.RULES) == 16  # R1 to R15 and R1b


# ---------------------------------------------------------------- putting the findings together
def test_no_rule_speaks_so_the_state_gives_its_cause_and_fix():
    url = f"{PORTAL}/about/"
    ans = answer(
        url, referringUrls=[f"{PORTAL}/a/", f"{PORTAL}/b/"], coverageState="Soft 404"
    )
    row = page(url, words=900)

    f = finding(url, ans, row, facts([row]))
    soft = diagnosis.GOOGLE_STATES["Soft 404"]
    assert (f["detail"], f["action"], f["severity"]) == (soft[2], soft[3], "error")


def test_an_unknown_state_text_is_a_warning_with_the_generic_advice():
    url = f"{PORTAL}/about/"
    ans = answer(
        url,
        coverageState="Something – new",
        referringUrls=[f"{PORTAL}/a/", f"{PORTAL}/b/"],
    )

    row = page(url)
    f = finding(url, ans, row, facts([row]))
    assert (f["finding"], f["severity"], f["detail"], f["action"]) == (
        "Something - new",
        "warning",
        "Google gives this reason",
        "see the URL in Search Console",
    )

    pass_ = answer(url, coverageState="Something indexed", verdict="PASS")
    assert (
        diagnosis.url_findings(url, pass_, row, facts([row])) == []
    )  # indexed, and nothing to say

    no_text = answer(url, coverageState="")
    assert finding(url, no_text, row, facts([row]))["finding"] == "not indexed"


@pytest.mark.parametrize(
    "state, severity, code",
    [
        ("Indexed, not submitted in sitemap", "info", "google-indexed-problem"),
        ("Indexed, though blocked by robots.txt", "warning", "google-indexed-problem"),
        ("Page indexed without content", "warning", "google-indexed-problem"),
        ("Server error (5xx)", "error", "google-not-indexed"),
        ("Page with redirect", "warning", "google-not-indexed"),
    ],
)
def test_the_severity_and_the_code_come_from_the_state(state, severity, code):
    url = f"{PORTAL}/about/"
    verdict = "PASS" if code == "google-indexed-problem" else "NEUTRAL"
    ans = answer(url, coverageState=state, verdict=verdict, pageFetchState="SUCCESSFUL")
    row = page(url)
    f = finding(url, ans, row, facts([row]), code)
    assert f["severity"] == severity


def test_an_indexed_state_with_a_verdict_that_is_not_pass_still_counts_as_indexed():
    url = f"{PORTAL}/about/"
    ans = answer(
        url, coverageState="Indexed, though blocked by robots.txt", verdict="NEUTRAL"
    )
    row = page(url)
    assert finding(url, ans, row, facts([row]))["code"] == "google-indexed-problem"


def test_an_indexed_page_that_google_could_not_fetch_or_that_is_blocked():
    url = f"{BLOG}/02-eda/"
    row = page(url, g_indexed=1)
    site = facts([row])
    ans = answer(
        url,
        pageFetchState="SERVER_ERROR",
        robotsTxtState="DISALLOWED",
        indexingState="BLOCKED_BY_HTTP_HEADER",
    )

    row500 = page(url, g_indexed=1, status=500, words=None)
    got = {
        f["code"]: f for f in diagnosis.url_findings(url, ans, row500, facts([row500]))
    }
    assert set(got) == {
        "google-fetch-failed",
        "google-robots-blocked",
        "google-indexing-forbidden",
    }

    assert got["google-fetch-failed"]["finding"] == (
        "Google got a server error (5xx) on its last crawl (2026-10-01) and keeps the page for now"
    )
    assert got["google-fetch-failed"]["action"] == "fix it before Google drops the page"

    assert got["google-robots-blocked"]["finding"] == "robots.txt now blocks Google"
    assert (
        got["google-robots-blocked"]["action"]
        == "remove the Disallow rule that matches it"
    )
    assert (
        got["google-indexing-forbidden"]["finding"]
        == "the page says noindex (an X-Robots-Tag noindex header); Google will drop it"
    )
    assert {f["severity"] for f in got.values()} == {"error"}

    # the page answers 200 now: the trouble with the fetch and with noindex is over, robots.txt is not
    fixed = {f["code"]: f for f in diagnosis.url_findings(url, ans, row, site)}
    assert fixed["google-fetch-failed"]["severity"] == "warning"
    assert (
        fixed["google-fetch-failed"]["detail"]
        == "Google got a server error (5xx) on 2026-10-01; the page answers 200 now"
    )

    assert fixed["google-indexing-forbidden"]["severity"] == "warning"
    assert (
        fixed["google-robots-blocked"]["severity"] == "error"
        and "detail" not in fixed["google-robots-blocked"]
    )

    unspecified = answer(
        url,
        pageFetchState="PAGE_FETCH_STATE_UNSPECIFIED",
        robotsTxtState="ROBOTS_TXT_STATE_UNSPECIFIED",
    )
    assert diagnosis.url_findings(url, unspecified, row, site) == []


def test_a_fetch_value_the_table_does_not_know_still_makes_a_finding():
    url = f"{BLOG}/02-eda/"
    row = page(url, g_indexed=1, status=500)
    ans = answer(url, pageFetchState="SOMETHING_NEW")

    (f,) = diagnosis.url_findings(url, ans, row, facts([row]))
    assert (
        f["finding"]
        == "Google had a problem fetching it on its last crawl (2026-10-01) and keeps the page for now"
    )


def test_a_page_that_is_not_indexed_gets_no_extra_fetch_finding():
    url = f"{PORTAL}/about/"
    ans = answer(url, coverageState="Not found (404)", pageFetchState="NOT_FOUND")
    row = page(url, status=404, words=None)
    assert [f["code"] for f in diagnosis.url_findings(url, ans, row, facts([row]))] == [
        "google-not-indexed"
    ]


def test_every_finding_carries_the_search_console_link_and_the_six_keys_first():
    pages, site = blog_site()
    url = f"{BLOG}/en/02-eda/"

    f = finding(url, RAW[url], pages[3], site)
    assert list(f)[:6] == ["code", "severity", "source", "where", "finding", "action"]
    assert f["link"].startswith(
        "https://search.google.com/search-console/inspect?resource_id=sc-domain:example.dev"
    )
    assert f["link"] == RAW[url]["inspectionResultLink"]


# ---------------------------------------------------------------- stored answers and the site's facts
def test_stored_answer_is_made_from_the_columns_of_a_page_row():
    row = {
        "g_checked": "2026-11-20",
        "g_indexed": 0,
        "g_state": "Crawled - currently not indexed",
        "g_crawled": "2026-09-15",
        "g_canonical": "https://a.dev/x",
        "g_link": "https://search.google.com/search-console/inspect?id=1",
    }

    got = diagnosis.stored_answer(row)
    assert got == {
        "indexStatusResult": {
            "verdict": "NEUTRAL",
            "coverageState": "Crawled - currently not indexed",
            "referringUrls": None,
            "lastCrawlTime": "2026-09-15",
            "googleCanonical": "https://a.dev/x",
        },
        "inspectionResultLink": "https://search.google.com/search-console/inspect?id=1",
    }

    assert (
        diagnosis.stored_answer({**row, "g_indexed": 1})["indexStatusResult"]["verdict"]
        == "PASS"
    )
    assert diagnosis.stored_answer({**row, "g_checked": None}) is None
    assert diagnosis.stored_answer({**row, "g_indexed": None}) is None

    bare = diagnosis.stored_answer({"g_checked": "d", "g_indexed": 1})
    assert bare["indexStatusResult"] == {
        "verdict": "PASS",
        "coverageState": "",
        "referringUrls": None,
    }


def test_google_url_findings_uses_the_answer_or_what_the_row_keeps():
    url, other, never = f"{PORTAL}/about/", f"{PORTAL}/architecture/", f"{PORTAL}/new/"
    rows = [
        page(url, words=900),
        page(
            other,
            words=900,
            g_state="Crawled - currently not indexed",
            g_crawled="2026-11-03",
        ),
        page(never, g_checked=None, g_indexed=None),
    ]

    site = facts(rows)
    got = diagnosis.google_url_findings(rows, {url: RAW[url]}, site)
    assert [(f["where"], f["finding"]) for f in got] == [
        ("docs.portal.example.dev/about/", "Crawled - currently not indexed"),
        ("docs.portal.example.dev/architecture/", "Crawled - currently not indexed"),
    ]

    assert (
        got[0]["link"] and got[1]["link"] is None
    )  # a stored answer has the link of its row only
    assert (
        "Google names only /getting-started/ as linking here" in got[0]["detail"]
        and got[1]["detail"]
        == (diagnosis.GOOGLE_STATES["Crawled - currently not indexed"][2])
    )


def test_site_facts_holds_what_the_rules_read():
    pages, _ = blog_site()
    listed = {pages[3]["url"]: f"{BLOG}/en/sitemap.xml"}
    answers = {
        pages[3]["url"]: answer(f"{HOME}/work/watchdog")
    }  # names the sitemap in its `sitemap` field

    site = diagnosis.site_facts(
        "blog.example.dev", pages, answers, listed, SITEMAPS, {"u": {"noindex-meta"}}
    )
    assert site["host"] == "blog.example.dev" and site["languages"] == ["en"]
    assert (
        site["pages_by_path"]["/en/02-eda/"] is pages[3]
        and len(site["pages_by_path"]) == 6
    )

    assert (
        site["listed"] is listed
        and site["gsc"] is SITEMAPS
        and site["audit_codes"] == {"u": {"noindex-meta"}}
    )
    assert (
        f"{HOME}/sitemap.xml" in site["sitemaps"]
        and f"{BLOG}/en/sitemap.xml" in site["sitemaps"]
    )
    assert site["sitemaps"] == sorted(site["sitemaps"])


def test_languages_are_the_folders_that_look_like_a_language_and_have_something_below():
    pages = [
        page(f"https://a.dev{p}")
        for p in ("/", "/en/", "/en/a/", "/de-at/b", "/about/", "/en", "/x/y", "/fr")
    ]

    assert facts(pages)["languages"] == [
        "de-at",
        "en",
    ]  # /fr alone may be a page, /x is one letter


# ---------------------------------------------------------------- rich results
def breadcrumbs():
    return RAW["https://example.dev/blog/bad-breadcrumbs"]


def test_the_real_breadcrumbs_with_no_issue_give_nothing():
    real = RAW[f"{WIKI}/t/13th_Youth_in_Film_Awards"]
    assert (
        real["richResultsResult"]["detectedItems"][0]["richResultType"] == "Breadcrumbs"
    )

    assert diagnosis.rich_findings("w", real, "link") == []
    assert diagnosis.rich_findings("w", {}, None) == []
    assert (
        diagnosis.rich_findings(
            "w", {"richResultsResult": {"verdict": "VERDICT_UNSPECIFIED"}}, None
        )
        == []
    )


def test_synthetic_breadcrumbs_issues_are_one_finding_for_each_type_and_message():
    assert breadcrumbs()["_note"] == "synthetic"
    got = diagnosis.rich_findings("example.dev/blog/bad-breadcrumbs", breadcrumbs(), "L")
    assert [(f["severity"], f["finding"], f.get("detail")) for f in got] == [
        ("error", 'Breadcrumbs: Missing field "item"', "2 items"),
        ("warning", 'Breadcrumbs: Missing field "name"', None),
    ]
    assert {f["code"] for f in got} == {"google-rich-results"} and {
        f["link"] for f in got
    } == {"L"}

    assert {f["action"] for f in got} == {
        "fix this structured data, then test it with the Rich Results Test"
    }
    assert all(
        f["source"] == "Google" and f["where"] == "example.dev/blog/bad-breadcrumbs"
        for f in got
    )


def test_a_failed_rich_result_with_no_issue_listed_says_the_verdict():
    got = diagnosis.rich_findings(
        "w", {"richResultsResult": {"verdict": "PARTIAL", "detectedItems": []}}, None
    )
    assert [(f["severity"], f["finding"]) for f in got] == [
        ("warning", "rich results PARTIAL")
    ]

    fail = {
        "richResultsResult": {
            "verdict": "FAIL",
            "detectedItems": [{"richResultType": "FAQ", "items": [{"name": "x"}]}],
        }
    }
    assert diagnosis.rich_findings("w", fail, None)[0]["finding"] == "rich results FAIL"


def test_a_rich_result_message_is_plain_ascii_text():
    ans = {
        "richResultsResult": {
            "detectedItems": [
                {
                    "richResultType": "Product",
                    "items": [
                        {
                            "issues": [
                                {
                                    "issueMessage": "Missing “aggregateRating” – optional",
                                    "severity": "WARNING",
                                }
                            ]
                        }
                    ],
                }
            ]
        }
    }

    (f,) = diagnosis.rich_findings("w", ans, None)
    assert (
        f["finding"] == 'Product: Missing "aggregateRating" - optional'
        and f["severity"] == "warning"
    )


def test_a_page_with_rich_results_issues_gets_them_next_to_its_state_finding():
    url = "https://example.dev/blog/bad-breadcrumbs"
    row = page(url, g_indexed=1)
    got = diagnosis.url_findings(url, breadcrumbs(), row, facts([row]))
    assert [f["code"] for f in got] == ["google-rich-results"] * 2


# ---------------------------------------------------------------- URLs outside the sitemaps


def test_known_urls_become_one_finding_per_state_and_pattern():
    urls = [
        u
        for u in RAW
        if u.startswith(f"{WIKI}/t/Bankhead") or u.startswith(f"{WIKI}/t/Emily")
    ]
    urls += [
        f"{WIKI}/t/Balcony_on_the_Moon",
        f"{WIKI}/t/Brian_Greenspan",
        f"{WIKI}/old",
    ]

    rows = [known(u, i) for i, u in enumerate(urls)]
    moved = {
        **RAW,
        f"{WIKI}/old": answer("http://wiki.example.dev/", googleCanonical=f"{WIKI}/new"),
    }
    found = diagnosis.known_url_findings("wiki.example.dev", rows, moved, facts([]))
    by = {(f["finding"], f["where"]): f for f in found}
    unknown = by[("URL is unknown to Google", "wiki.example.dev/t/{slug}")]
    assert unknown["code"] == "google-urls-not-indexed" and unknown["severity"] == "info"
    assert (
        unknown["count"] == 2
        and unknown["detail"] == "2 URLs Google knows outside the sitemap"
    )
    assert unknown["action"] == diagnosis.GOOGLE_STATES["URL is unknown to Google"][4]

    assert [e["where"] for e in unknown["examples"]] == [
        "wiki.example.dev/t/Emily_Gravett",
        "wiki.example.dev/t/Bankhead_Tunnel",
    ]
    assert (
        unknown["examples"][0]["link"]
        == RAW[f"{WIKI}/t/Emily_Gravett"]["inspectionResultLink"]
    )

    crawled = by[("Crawled - currently not indexed", "wiki.example.dev/t/{slug}")]
    assert crawled["count"] == 2 and crawled["severity"] == "info"

    redirect = by[("Page with redirect", "wiki.example.dev/old")]
    assert (
        redirect["count"] == 1
        and redirect["detail"] == "1 URL Google knows outside the sitemap"
    )
    assert redirect["action"] == "nothing to do if the redirect is intended"

    assert redirect["examples"] == [
        {
            "where": "wiki.example.dev/old",
            "detail": "redirects to wiki.example.dev/new",
            "link": RAW["http://wiki.example.dev/"]["inspectionResultLink"],
        }
    ]

    assert len(found) == 3 and all(
        list(f)[:6] == ["code", "severity", "source", "where", "finding", "action"]
        for f in found
    )


def test_known_urls_with_different_evidence_are_different_findings_and_examples_stop_at_three():
    urls = [
        u
        for u in RAW
        if u.startswith(f"{WIKI}/t/")
        and "?size=" in u
        and RAW[u]["indexStatusResult"]["coverageState"]
        == "Crawled - currently not indexed"
    ]
    assert len(urls) > 6

    found = diagnosis.known_url_findings(
        "wiki.example.dev",
        [known(u, 100 - i) for i, u in enumerate(urls)],
        RAW,
        facts([]),
    )
    assert len(found) == 1

    f = found[0]
    assert f["where"] == "wiki.example.dev/t/{slug}?size={n}" and f["count"] == len(urls)
    assert len(f["examples"]) == 3 and f["examples"][0]["where"] == urltools.bare(
        urls[0]
    )  # most impressions first

    assert all(
        "Google chose" in e["detail"] and "over your canonical" in e["detail"]
        for e in f["examples"]
    )
    assert (
        f["action"]
        == "drop ?size= from your internal links: Google keeps the URL your links use"
    )  # R10 changed it

    # one URL with another canonical makes another finding: the action is different
    odd = f"{WIKI}/t/Odd"
    RAW_ODD = {
        **RAW,
        odd: answer(urls[0], googleCanonical=f"{WIKI}/t/Elsewhere", userCanonical=odd),
    }
    found = diagnosis.known_url_findings(
        "wiki.example.dev", [known(odd), *[known(u) for u in urls]], RAW_ODD, facts([])
    )
    assert sorted(f["count"] for f in found) == [1, len(urls)]
    assert any(f["action"] == diagnosis.ONE_URL_FIX for f in found)


def test_known_urls_skip_the_indexed_ones_without_a_problem_and_the_ones_with_no_answer():
    indexed = f"{WIKI}/t/13th_Youth_in_Film_Awards"
    unanswered = f"{WIKI}/t/Unanswered"

    assert (
        diagnosis.known_url_findings(
            "h", [known(indexed), known(unanswered)], RAW, facts([])
        )
        == []
    )
    assert diagnosis.known_url_findings("h", [], {}, facts([])) == []

    submitted_not = answer(
        indexed, coverageState="Indexed, not submitted in sitemap"
    )  # fine for a URL outside
    assert (
        diagnosis.known_url_findings(
            "h", [known(indexed)], {indexed: submitted_not}, facts([])
        )
        == []
    )


def test_known_urls_take_the_other_severity_and_an_indexed_problem_is_its_own_code():
    url = f"{WIKI}/t/Blocked"
    for state, verdict, sev, code in (
        ("Server error (5xx)", "NEUTRAL", "warning", "google-urls-not-indexed"),
        (
            "Page removed because of legal complaint",
            "NEUTRAL",
            "error",
            "google-urls-not-indexed",
        ),
        (
            "Indexed, though blocked by robots.txt",
            "PASS",
            "warning",
            "google-indexed-problem",
        ),
    ):
        ans = answer(
            f"{WIKI}/t/Balcony_on_the_Moon", coverageState=state, verdict=verdict
        )
        (f,) = diagnosis.known_url_findings("w", [known(url)], {url: ans}, facts([]))
        assert (f["code"], f["severity"], f["finding"]) == (code, sev, state)


def test_an_alternate_page_with_a_proper_canonical_is_a_note():
    assert diagnosis.GOOGLE_STATES["Alternate page with proper canonical tag"][:2] == (
        "info",
        "info",
    )
