"""The sites the engines know: the union of Bing, Google and the config."""

import pytest

from indexwatch import bing_api, config, engines, google_api

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_all_sites_is_the_union_of_what_is_connected(cfg, monkeypatch):
    cfg('[sites."conf.dev"]\nnotes = "x"\n')
    monkeypatch.setattr(
        bing_api, "bing_sites", lambda: ["https://b.dev/", "https://conf.dev/"]
    )
    monkeypatch.setattr(
        google_api, "google_hosts", lambda: ["https://g.dev/", "https://b.dev/"]
    )

    assert engines.all_sites() == [
        "https://b.dev/",
        "https://conf.dev/",
        "https://g.dev/",
    ]

    monkeypatch.setattr(config, "bing_connected", lambda: False)
    monkeypatch.setattr(
        bing_api, "bing_sites", lambda: pytest.fail("Bing is not connected")
    )
    assert engines.all_sites() == [
        "https://g.dev/",
        "https://b.dev/",
        "https://conf.dev/",
    ]

    monkeypatch.setattr(config, "google_connected", lambda: False)
    monkeypatch.setattr(
        google_api, "google_hosts", lambda: pytest.fail("Google is not connected")
    )
    assert engines.all_sites() == ["https://conf.dev/"]


def test_all_sites_with_nothing_says_what_to_do(bare_env, capsys):
    config.load_config()
    with pytest.raises(SystemExit) as e:
        engines.all_sites()

    err = capsys.readouterr().err
    assert e.value.code == 2
    assert "indexwatch check SITE" in err
    assert "indexwatch connect bing" in err and "indexwatch connect google" in err


def test_one_or_more_reads_singular_for_one_and_plural_otherwise():
    assert engines.one_or_more(1, "URLs return 4xx") == "URL returns 4xx"
    assert engines.one_or_more(1, "URLs blocked by robots.txt") == (
        "URL blocked by robots.txt"
    )
    assert engines.one_or_more(1, "connection timeouts") == "connection timeout"
    assert engines.one_or_more(2, "URLs return 4xx") == "URLs return 4xx"


def test_perf_page_with_square_brackets_in_its_path_renders(capsys):
    row = {
        "page": "https://a.dev/[/]x[slug]",
        "clicks": 1,
        "impressions": 2,
        "position": 3.0,
    }
    d = {
        "sitemaps": [],
        "windows": [],
        "months": [],
        "top_pages": [row],
        "top_queries": [],
        "days": 28,
        "history_since": "2026-08-01",
        "through": "2026-11-01",
    }

    engines.show_google_perf(d)

    assert "/[/]x[slug]" in capsys.readouterr().out
