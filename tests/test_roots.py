"""The root-cause findings of a site: a sitemap Search Console does not have, URLs that differ only by a query
parameter, a Bing site a config host lacks, and one cause that explains many findings (`under`). The engine
functions are fed the real answers of tests/fixtures/gsc; the sync tests run the whole path on a fake World."""

import copy
import json

import pytest
from helpers import (
    D0,
    HTMLH,
    WIKI,
    World,
    conf,
    db,
    fx,
    gsc,
    indexed,
    known,
    page,
    run_cli,
    sync_json,
)
from helpers import site_facts as facts

from indexwatch import audit, diagnosis, output, store

pytestmark = pytest.mark.usefixtures("engines_connected")

RAW = gsc("inspections.json")


@pytest.fixture
def settings(cfg):
    cfg("")  # min_words 50, for the tests that call the rules without a sync


SHOP = "https://shop.example.dev"
NOT_IN_SEARCH_CONSOLE = {
    "https://other.example.dev/sitemap.xml": {"downloaded": None, "submitted": None}
}


def shop():
    """Its 14 pages, 7 in each of its two sitemaps, none of them in Search Console, as in the real export."""
    urls = [u for u in RAW if u.startswith(f"{SHOP}/")]
    listed = {
        u: f"{SHOP}/en/sitemap.xml" if "/en" in u else f"{SHOP}/sitemap.xml"
        for u in urls
    }
    pages = [page(u) for u in urls]
    return pages, listed, facts(pages, listed, NOT_IN_SEARCH_CONSOLE)


# ---------------------------------------------------------------- a sitemap that is not in Search Console
def test_two_unsubmitted_sitemaps_explain_the_fourteen_pages_of_shop(settings):
    pages, listed, site = shop()
    found = diagnosis.google_url_findings(pages, RAW, site)
    assert len(found) == 14
    assert {f["detail"].split(", which")[0] for f in found} == {
        "listed in shop.example.dev/sitemap.xml",
        "listed in shop.example.dev/en/sitemap.xml",
    }

    roots = diagnosis.sitemap_unsubmitted(listed, NOT_IN_SEARCH_CONSOLE, found)
    assert [(r["code"], r["severity"], r["where"]) for r in roots] == [
        ("google-sitemap-unsubmitted", "error", "shop.example.dev/sitemap.xml"),
        ("google-sitemap-unsubmitted", "error", "shop.example.dev/en/sitemap.xml"),
    ]
    assert roots[0]["finding"] == (
        "sitemap is not in Search Console; Google does not know 7 of its 7 pages"
    )
    assert roots[0]["action"] == "indexwatch submit --apply"
    assert all(len(r["members"]) == 7 for r in roots)

    everything = output.absorb(found + roots)
    assert [x.get("under") for x in everything if x["code"] == "google-not-indexed"] == [
        f"google-sitemap-unsubmitted shop.example.dev{'/en' if '/en' in x['where'] else ''}/sitemap.xml"
        for x in found
    ]
    assert all("members" not in x for x in everything)


def test_a_sitemap_search_console_has_is_no_root_and_one_whose_pages_are_all_known_is_none_either(
    settings,
):
    pages, listed, _ = shop()
    have = {sm: {"downloaded": None, "submitted": None} for sm in listed.values()}
    site = facts(pages, listed, have)
    found = diagnosis.google_url_findings(pages, RAW, site)
    assert diagnosis.sitemap_unsubmitted(listed, have, found) == []
    assert diagnosis.sitemap_unsubmitted(listed, {}, []) == []  # nothing to explain


# ---------------------------------------------------------------- URLs that differ only by a query parameter
def size_urls():
    return [u for u in RAW if u.startswith(f"{WIKI}/t/") and "?size=" in u]


def test_the_size_parameter_of_wiki_is_one_root_cause(settings):
    urls = size_urls()
    assert len(urls) == 14

    rows = [known(u) for u in urls]
    shell = [  # two pages of the sitemap that only the links of the site give the parameter
        page(f"{WIKI}/t/Balcony_on_the_Moon"),
        page(f"{WIKI}/t/Brian_Greenspan"),
    ]
    in_sitemap = {p["url"]: RAW[p["url"]] for p in shell}

    f = diagnosis.known_url_findings("wiki.example.dev", rows, RAW, facts([]))
    f += diagnosis.google_url_findings(shell, in_sitemap, facts(shell))
    (root,) = diagnosis.query_duplicates(
        "wiki.example.dev", shell, in_sitemap, rows, RAW, f
    )

    assert (root["code"], root["severity"], root["where"]) == (
        "google-query-duplicates",
        "warning",
        "wiki.example.dev: ?size=",
    )
    assert root["finding"] == (
        "16 URLs Google knows carry ?size= (2000, 8000, 32000); "
        "for 14 of 14 inspected, your canonical drops ?size= and Google keeps it anyway"
    )
    assert root["action"] == (
        "remove ?size= from your internal links (or make it a fragment): "
        "Google keeps the URL your links use, and a canonical tag alone does not change that"
    )
    assert sorted(root["members"]) == [
        "wiki.example.dev/t/Balcony_on_the_Moon",
        "wiki.example.dev/t/Brian_Greenspan",
        "wiki.example.dev/t/{slug}?size={n}",
    ]

    absorbed = output.absorb([*f, root])
    under = {x["where"]: x.get("under") for x in absorbed if x["code"] != root["code"]}
    assert set(under.values()) == {"google-query-duplicates wiki.example.dev: ?size="}


def test_the_pages_whose_canonical_google_replaced_by_the_parameter_are_members(
    settings,
):
    url = f"{WIKI}/t/Rojda_Sekers%C3%B6z"
    row, ans = page(url), {url: RAW[f"{url}?size=8000"]}
    others = [known(u) for u in size_urls() if u != f"{url}?size=8000"]

    f = diagnosis.google_url_findings([row], ans, facts([row]))
    (root,) = diagnosis.query_duplicates("wiki.example.dev", [row], ans, others, RAW, f)

    assert "wiki.example.dev/t/Rojda_Sekers%C3%B6z" in root["members"]
    assert root["finding"].startswith(
        "15 URLs Google knows carry ?size="
    )  # 13 known, its canonical, a referrer


def test_a_parameter_is_no_root_cause_below_five_urls_or_without_a_version_that_drops_it():
    four = [known(f"{WIKI}/list?page={n}") for n in range(4)]
    assert diagnosis.query_duplicates("w", [], {}, four, {}, []) == []

    five = [known(f"{WIKI}/list?page={n}") for n in range(5)]
    assert (
        diagnosis.query_duplicates("w", [], {}, five, {}, []) == []
    )  # real pages of a list

    with_base = [*five, known(f"{WIKI}/list")]
    (root,) = diagnosis.query_duplicates("w", [], {}, with_base, {}, [])
    assert root["finding"] == "5 URLs Google knows carry ?page= (0, 1, 2, 3, 4)"

    many = [known(f"{WIKI}/list?page={n}") for n in range(8)] + [known(f"{WIKI}/list")]
    assert diagnosis.query_duplicates("w", [], {}, many, {}, [])[0]["finding"].endswith(
        "(0, 1, 2, 3, 4, ...)"
    )


def test_the_canonical_claim_counts_only_answers_that_name_a_canonical_and_where_google_kept_the_parameter():
    base = f"{WIKI}/t/x"
    urls = [f"{base}?size={n}" for n in range(6)]

    answers = {}
    for i, u in enumerate(urls):
        answers[u] = answered(u, "Crawled - currently not indexed")
        idx = answers[u]["indexStatusResult"]
        if i < 3:  # your canonical drops the parameter and Google keeps the URL with it
            idx.update(userCanonical=base, googleCanonical=u)
        elif i == 3:  # your canonical drops it and Google followed it
            idx.update(userCanonical=base, googleCanonical=base)
        else:  # a 404: no canonical at all
            idx.update(coverageState="Not found (404)", googleCanonical=None)
            idx.pop("userCanonical", None)

    rows = [known(u) for u in [*urls, base]]
    (root,) = diagnosis.query_duplicates("w", [], {}, rows, answers, [])
    assert root["finding"].endswith(
        "for 3 of 4 inspected, your canonical drops ?size= and Google keeps it anyway"
    )

    for u in urls[
        :3
    ]:  # Google followed every canonical: nothing was kept, so the claim is not made
        answers[u]["indexStatusResult"]["googleCanonical"] = base

    (root,) = diagnosis.query_duplicates("w", [], {}, rows, answers, [])
    assert root["finding"] == "6 URLs Google knows carry ?size= (0, 1, 2, 3, 4, ...)"


# ---------------------------------------------------------------- a root explains only what it can explain
def answered(url, state, **kw):
    """The real answer of a wiki page, in another state."""
    a = copy.deepcopy(RAW[f"{WIKI}/t/Bankhead_Tunnel"])
    a["indexStatusResult"].update(coverageState=state, verdict="NEUTRAL", **kw)
    return a


def test_a_shell_root_does_not_hide_a_noindex_404_or_redirect_of_a_page_it_serves(
    settings,
):
    states = {
        "Excluded by 'noindex' tag": False,
        "Not found (404)": False,
        "Page with redirect": False,
        "Blocked by robots.txt": False,
        "Server error (5xx)": False,
        "Crawled - currently not indexed": True,  # what the shell can explain
        "URL is unknown to Google": False,  # Google has not read it, so its HTML is not why
        "Soft 404": True,
    }

    urls = [f"{WIKI}/t/P{i}" for i in range(len(states))]
    shells = {
        u: {
            "html_hash": "abc",
            "title": "Wiki",
            "description": "d",
            "canonical": None,
            "words": 20,
        }
        for u in urls
    }

    roots = audit.rule_app_shell(shells)
    rows = [page(u, words=20, canonical=None) for u in urls]
    answers = {u: answered(u, state) for u, state in zip(urls, states, strict=True)}
    found = diagnosis.google_url_findings(rows, answers, facts(rows))

    everything = output.absorb(found + roots)
    (root,) = roots

    under = {
        x["finding"]: x.get("under")
        for x in everything
        if x["code"] == "google-not-indexed"
    }
    assert under == {
        state: f"app-shell {root['where']}" if explained else None
        for state, explained in states.items()
    }


def test_the_query_root_does_not_hide_a_group_of_404s_that_carry_the_parameter(
    settings,
):
    urls = size_urls()
    rows = [known(u) for u in urls]

    answers = dict(RAW)
    for i in range(3):
        gone = f"{WIKI}/t/Gone{i}?size=2000"
        answers[gone] = answered(gone, "Not found (404)", googleCanonical=None)
        rows.append(known(gone))

    f = diagnosis.known_url_findings("wiki.example.dev", rows, answers, facts([]))
    roots = diagnosis.query_duplicates("wiki.example.dev", [], {}, rows, answers, f)
    assert len(roots) == 1

    everything = output.absorb(f + roots)
    under = {
        x["finding"]: x.get("under")
        for x in everything
        if x["code"] == "google-urls-not-indexed"
    }
    assert under["Not found (404)"] is None
    assert under["Crawled - currently not indexed"] == (
        "google-query-duplicates wiki.example.dev: ?size="
    )


# ---------------------------------------------------------------- through sync
def stored(tmp_path, snap=1):
    return {
        (r["code"], r["place"]): {**json.loads(r["data"]), "finding": r["finding"]}
        for r in db(
            tmp_path,
            "SELECT code, place, finding, data FROM finding WHERE snapshot_id=?",
            snap,
        )
    }


def unknown(u):
    return indexed(u, "URL is unknown to Google", "NEUTRAL")


def test_sync_makes_the_unsubmitted_sitemap_the_cause_of_its_pages(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_sitemaps = []  # Search Console has no sitemap of the site
    w.answers = {
        f"https://a.dev{p}": unknown(f"https://a.dev{p}") for p in ("/", "/a", "/b")
    }

    sync_json(monkeypatch, capsys)
    got = stored(tmp_path)
    assert got[("google-sitemap-unsubmitted", "a.dev/s.xml")]["finding"] == (
        "sitemap is not in Search Console; Google does not know 3 of its 3 pages"
    )

    for place in ("a.dev/", "a.dev/a", "a.dev/b"):
        f = got[("google-not-indexed", place)]
        assert f["under"] == "google-sitemap-unsubmitted a.dev/s.xml"
        assert f["detail"].startswith(
            "listed in a.dev/s.xml, which is not in Search Console"
        )

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    doc = json.loads(out)
    assert (
        sum("under" in x for x in doc["findings"]) == 3 and doc["counts"]["error"] == 1
    )

    today(1)
    w.g_sitemaps = [
        {"path": "https://a.dev/s.xml", "lastDownloaded": "2026-11-17T10:00:00Z"}
    ]

    sync_json(monkeypatch, capsys)
    got = stored(tmp_path, 2)
    assert ("google-sitemap-unsubmitted", "a.dev/s.xml") not in got
    assert got[("google-not-indexed", "a.dev/a")]["detail"].startswith(
        "listed in a.dev/s.xml, which Google read on 2026-11-17"
    )
    assert "under" not in got[("google-not-indexed", "a.dev/a")]


def test_sitemaps_that_could_not_be_listed_leave_the_sitemap_findings_as_they_were(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_sitemaps = []
    w.answers = {
        f"https://a.dev{p}": unknown(f"https://a.dev{p}") for p in ("/", "/a", "/b")
    }

    sync_json(monkeypatch, capsys)
    today(1)
    service = w.service

    def failing():
        svc = service()
        svc.sitemaps = lambda: type(
            "S",
            (),
            {
                "list": staticmethod(
                    lambda siteUrl: type(
                        "R", (), {"execute": staticmethod(lambda: 1 / 0)}
                    )
                )
            },
        )
        return svc

    monkeypatch.setattr("indexwatch.google_api.gsc", lambda write=False: failing())
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and any("sitemaps.list" in e for e in doc["errors"])

    got = stored(tmp_path, 2)
    root = got[
        ("google-sitemap-unsubmitted", "a.dev/s.xml")
    ]  # from the earlier sitemap list, not carried
    assert root["finding"].endswith("3 of its 3 pages")
    assert got[("google-not-indexed", "a.dev/")]["under"].startswith(
        "google-sitemap-unsubmitted"
    )


def failing_sitemap_list(monkeypatch, w):
    """From now on `sitemaps.list` fails for every call."""
    service = w.service

    def failing():
        svc = service()
        svc.sitemaps = lambda: type(
            "S",
            (),
            {
                "list": staticmethod(
                    lambda siteUrl: type(
                        "R", (), {"execute": staticmethod(lambda: 1 / 0)}
                    )
                )
            },
        )
        return svc

    monkeypatch.setattr("indexwatch.google_api.gsc", lambda write=False: failing())


def test_two_failed_sitemap_lists_in_a_row_do_not_make_a_sitemap_unsubmitted(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_sitemaps = [
        {"path": "https://a.dev/s.xml", "lastDownloaded": "2026-11-10T10:00:00Z"}
    ]
    w.answers = {
        f"https://a.dev{p}": unknown(f"https://a.dev{p}") for p in ("/", "/a", "/b")
    }

    sync_json(monkeypatch, capsys)
    assert ("google-sitemap-unsubmitted", "a.dev/s.xml") not in stored(tmp_path, 1)

    failing_sitemap_list(monkeypatch, w)
    for day, snap in ((1, 2), (2, 3)):  # the list failed twice in a row
        today(day)
        code, doc, _ = sync_json(monkeypatch, capsys)
        assert code == 3 and any("sitemaps.list" in e for e in doc["errors"])

        got = stored(tmp_path, snap)
        assert ("google-sitemap-unsubmitted", "a.dev/s.xml") not in got
        assert got[("google-not-indexed", "a.dev/a")]["detail"].startswith(
            "listed in a.dev/s.xml, which Google read on 2026-11-10"
        )
        assert "under" not in got[("google-not-indexed", "a.dev/a")]

    conn = store.open_ro(tmp_path / "data")
    google = store.get_site(conn, 3, "a.dev")["google"]
    conn.close()
    assert [m["path"] for m in google["sitemaps"]] == ["https://a.dev/s.xml"]
    assert google["sitemaps_read"] == str(D0)  # the day the list was last read


def test_a_failed_list_after_an_empty_one_keeps_what_the_empty_one_said(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_sitemaps = []  # read, and Search Console has no sitemap
    w.answers = {f"https://a.dev{p}": unknown(f"https://a.dev{p}") for p in ("/", "/a")}

    sync_json(monkeypatch, capsys)
    first = stored(tmp_path, 1)
    assert ("google-sitemap-unsubmitted", "a.dev/s.xml") in first

    failing_sitemap_list(monkeypatch, w)
    for day, snap in ((1, 2), (2, 3)):
        today(day)
        sync_json(monkeypatch, capsys)
        assert ("google-sitemap-unsubmitted", "a.dev/s.xml") in stored(tmp_path, snap)


def test_sync_stores_the_pages_of_an_app_shell_under_the_root(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    for p in ("/", "/a", "/b"):
        w.table[f"https://a.dev{p}"] = (200, fx("gsc/wiki-shell.html").encode(), HTMLH)

    w.answers = {
        f"https://a.dev{p}": indexed(
            f"https://a.dev{p}", "Crawled - currently not indexed", "NEUTRAL"
        )
        for p in ("/", "/a", "/b")
    }

    sync_json(monkeypatch, capsys)
    got = stored(tmp_path)

    (root,) = [k for k in got if k[0] == "app-shell"]
    mine = f"app-shell {root[1]}"
    assert got[root].get("under") is None
    assert {k[0] for k, v in got.items() if v.get("under") == mine} >= {
        "shell",
        "title-duplicate",
        "google-not-indexed",
    }


def test_sync_reads_known_urls_for_the_query_root_and_their_group(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    conn = store.open_db(tmp_path / "data")
    urls = [f"https://a.dev/t/x?size={n}" for n in (2000, 8000, 32000, 1, 2)]
    store.note_urls(
        conn, "sc-domain:a.dev", [(u, "a.dev", "search", 5) for u in urls], str(D0)
    )

    for u in urls:
        ans = {
            "indexStatusResult": {
                "verdict": "NEUTRAL",
                "coverageState": "Crawled - currently not indexed",
                "googleCanonical": u,
                "userCanonical": "https://a.dev/t/x",
            }
        }

        store.save_answer(conn, u, str(D0), "sc-domain:a.dev", ans)
        store.url_checked(conn, "sc-domain:a.dev", u, str(D0))

    conn.commit()
    conn.close()

    World(monkeypatch)
    sync_json(monkeypatch, capsys)

    got = stored(tmp_path)
    root = got[("google-query-duplicates", "a.dev: ?size=")]
    assert root["finding"] == (
        "5 URLs Google knows carry ?size= (1, 2, 2000, 8000, 32000); "
        "for 5 of 5 inspected, your canonical drops ?size= and Google keeps it anyway"
    )

    group = got[("google-urls-not-indexed", "a.dev/t/x?size={n}")]
    assert (
        group["count"] == 5 and group["under"] == "google-query-duplicates a.dev: ?size="
    )


# ---------------------------------------------------------------- a host only the config names
def test_a_config_host_with_a_property_and_no_bing_site_gets_bing_host_missing(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, '[sites."a.dev"]\n')
    w = World(monkeypatch)
    w.g_sitemaps = []  # Search Console lists no sitemap, so only the config names the host
    w.bing_sites = []

    code, doc, _ = sync_json(monkeypatch, capsys)
    got = stored(tmp_path)
    f = got[("bing-host-missing", "a.dev/")]
    assert f["finding"] == "host is in Search Console but not in Bing Webmaster"
    assert len([k for k in got if k[0] == "bing-host-missing"]) == 1
    assert doc["sites"][0]["google"]["property"] == "sc-domain:a.dev"


# ---------------------------------------------------------------- hreflang pairs read from the sitemap
def twin_world(monkeypatch, pairs):
    """a.dev with a Polish page /p, indexed, and its English twin /en/p, which Google crawled and did not index;
    its sitemap declares the pair with <xhtml:link> when `pairs` is true."""
    w = World(monkeypatch, paths=("/p", "/en/p"))
    links = "".join(
        f'<xhtml:link rel="alternate" hreflang="{lang}" href="https://a.dev{path}"/>'
        for lang, path in (("pl", "/p"), ("en", "/en/p"), ("x-default", "/p"))
    )

    w.table["https://a.dev/s.xml"] = (
        200,
        (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">'
            + "".join(
                f"<url><loc>https://a.dev{p}</loc>{links if pairs else ''}</url>"
                for p in ("/p", "/en/p")
            )
            + "</urlset>"
        ).encode(),
        {"Content-Type": "application/xml"},
    )

    en = "https://a.dev/en/p"
    w.answers = {en: indexed(en, "Crawled - currently not indexed", "NEUTRAL")}
    return w


def test_a_pair_the_sitemap_declares_is_a_link_between_the_versions(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    twin_world(monkeypatch, pairs=True)
    sync_json(monkeypatch, capsys)

    got = stored(tmp_path)
    assert got[("google-not-indexed", "a.dev/en/p")]["detail"].startswith(
        "the EN version /p is indexed; the pair is declared in the sitemap"
    )
    assert "no hreflang link" not in json.dumps(list(got.values()))

    en = db(tmp_path, "SELECT hreflang FROM page WHERE url='https://a.dev/en/p'")[0]
    assert json.loads(en["hreflang"])["sitemap"] == [
        ["pl", "https://a.dev/p"],
        ["en", "https://a.dev/en/p"],
        ["x-default", "https://a.dev/p"],
    ]


def test_a_sitemap_without_pairs_still_gets_the_hreflang_finding_with_both_ways_to_fix_it(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    twin_world(monkeypatch, pairs=False)
    sync_json(monkeypatch, capsys)

    f = stored(tmp_path)[("google-not-indexed", "a.dev/en/p")]
    assert "no hreflang link between the two" in f["detail"]
    assert (
        "page head"
        in db(tmp_path, "SELECT action FROM finding WHERE place='a.dev/en/p'")[0][
            "action"
        ]
    )
    assert (
        "sitemap"
        in db(tmp_path, "SELECT action FROM finding WHERE place='a.dev/en/p'")[0][
            "action"
        ]
    )

    en = db(tmp_path, "SELECT hreflang FROM page WHERE url='https://a.dev/en/p'")[0]
    assert "sitemap" not in json.loads(en["hreflang"])
