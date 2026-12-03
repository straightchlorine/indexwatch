"""Reading a site's sitemaps: which locs are fetched and which are left out."""

import urllib.request

import pytest
from helpers import World, conf, sync_json

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_sitemap_locs_off_the_site_are_not_fetched_and_are_reported(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.table["https://a.dev/s.xml"] = (
        b"<urlset><url><loc>https://a.dev/</loc></url>"
        b"<url><loc>http://127.0.0.1/x</loc></url>"
        b"<url><loc>https://other.example.dev/y</loc></url>"
        b"<url><loc>https://b.dev/x</loc></url></urlset>"
    )
    seen = []
    uo = urllib.request.urlopen

    def spy(req, timeout=None):
        seen.append(req.full_url)
        return uo(req, timeout=timeout)

    monkeypatch.setattr(urllib.request, "urlopen", spy)

    code, doc, err = sync_json(monkeypatch, capsys)

    assert code == 0 and doc["errors"] == []
    assert doc["sites"][0]["pages"] == 2
    assert not [u for u in seen if "127.0.0.1" in u or "other.example.dev" in u]
    assert "2 sitemap URLs left out" in err
