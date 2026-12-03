"""URL helpers with no I/O: the URL patterns that group findings, and the query helpers."""

import pytest
from helpers import gsc

from indexwatch import urltools


def patterns(urls):
    return set(urltools.url_patterns(urls).values())


def test_host_is_the_netloc_in_lower_case():
    assert urltools.host("HTTPS://Wiki.Example.DEV/T/X") == "wiki.example.dev"
    assert urltools.host("http://a.dev:8080/x?y=1") == "a.dev:8080"
    assert urltools.host("not a url") == ""


def test_the_real_wiki_urls_make_two_patterns_by_query():
    urls = [
        r["keys"][0]
        for r in gsc("search_pages.json")
        if "://wiki.example.dev/t/" in r["keys"][0]
        and r["keys"][0] != "https://wiki.example.dev/t/"
    ]

    assert (
        len(urls) > 25
        and any("?size=" in u for u in urls)
        and any("?" not in u for u in urls)
    )
    assert patterns(urls) == {"/t/{slug}?size={n}", "/t/{slug}"}


def test_the_real_blog_and_portal_urls_make_one_slug_each():
    blog = [
        u
        for u in gsc("inspections.json")
        if u.startswith("https://blog.example.dev/en/0")
    ]
    assert len(blog) == 3 and patterns(blog) == {"/en/{slug}/"}

    portal = [u for u in gsc("inspections.json") if "docs.portal." in u]
    assert len(portal) == 3 and patterns(portal) == {
        "/",
        "/{slug}/",
    }  # the home page is its own pattern
    assert patterns([u for u in portal if not u.endswith(".dev/")]) == {"/{slug}/"}


def test_a_polish_twin_and_the_english_pages_are_different_patterns():
    got = urltools.url_patterns(
        [
            "https://blog.example.dev/en/02-eda/",
            "https://blog.example.dev/en/03-regression-laptime/",
            "https://blog.example.dev/02-eda/",
        ]
    )

    assert (
        got["https://blog.example.dev/02-eda/"] == "/02-eda/"
    )  # one of its kind: written as it is
    assert got["https://blog.example.dev/en/02-eda/"] == "/en/{slug}/"


def test_the_real_shop_pages_are_one_slug_per_depth():
    urls = [u for u in gsc("inspections.json") if "shop." in u]
    got = urltools.url_patterns(urls)

    assert len(urls) == 14
    assert got["https://shop.example.dev/"] == "/"
    assert {
        got[u] for u in urls if "/en/" in u and u != "https://shop.example.dev/en/"
    } == {"/en/{slug}/"}
    assert {got[u] for u in urls if "/en/" not in u and u.count("/") == 4} == {
        "/{slug}/"
    }


def test_a_blog_page_and_a_work_page_stay_literal():
    got = urltools.url_patterns(["https://a.dev/blog/x", "https://a.dev/work/y"])
    assert set(got.values()) == {"/blog/x", "/work/y"}

    got = urltools.url_patterns(
        ["https://a.dev/blog/x", "https://a.dev/blog/z", "https://a.dev/work/y"]
    )
    assert (
        got["https://a.dev/blog/z"] == "/blog/{slug}"
        and got["https://a.dev/work/y"] == "/work/y"
    )


def test_digits_and_query_values_are_written_as_n_and_v():
    got = urltools.url_patterns(
        [
            "https://a.dev/p/1",
            "https://a.dev/p/22?page=2&sort=new",
            "https://a.dev/p/3?sort=old&page=7",
        ]
    )

    assert got["https://a.dev/p/1"] == "/p/{n}"
    assert got["https://a.dev/p/22?page=2&sort=new"] == "/p/{n}?page={n}&sort={v}"
    assert (
        got["https://a.dev/p/3?sort=old&page=7"] == "/p/{n}?page={n}&sort={v}"
    )  # names sorted


def test_places_without_a_scheme_work_too_and_the_root_is_a_slash():
    got = urltools.url_patterns(["a.dev", "a.dev/", "a.dev/x/1/", "a.dev/x/2/"])
    assert (
        got["a.dev"] == "/" and got["a.dev/"] == "/" and got["a.dev/x/2/"] == "/x/{n}/"
    )
    assert urltools.url_patterns([]) == {}


def test_a_trailing_slash_is_part_of_the_shape():
    got = urltools.url_patterns(
        ["https://a.dev/a/x/", "https://a.dev/a/y", "https://a.dev/a/z"]
    )
    assert got["https://a.dev/a/x/"] == "/a/x/"
    assert got["https://a.dev/a/y"] == got["https://a.dev/a/z"] == "/a/{slug}"


@pytest.mark.parametrize(
    "url, names, want",
    [
        ("https://a.dev/t/X?size=8000", None, "https://a.dev/t/X"),
        (
            "https://a.dev/t/X?size=8000&sort=new",
            {"size"},
            "https://a.dev/t/X?sort=new",
        ),
        ("https://a.dev/t/X?size=8000", {"sort"}, "https://a.dev/t/X?size=8000"),
        ("https://a.dev/t/X?a=1&a=2&b", {"a"}, "https://a.dev/t/X?b"),
        ("https://a.dev/t/X", {"size"}, "https://a.dev/t/X"),
        ("https://a.dev/t/X?size=1#top", None, "https://a.dev/t/X#top"),
    ],
)
def test_without_query_drops_the_parameters_named_or_all(url, names, want):
    assert urltools.without_query(url, names) == want


def test_query_names_are_sorted_and_unique():
    assert urltools.query_names("https://a.dev/x?b=1&a=2&b=3&c") == ["a", "b", "c"]
    assert urltools.query_names("https://a.dev/x") == []
