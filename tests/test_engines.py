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
