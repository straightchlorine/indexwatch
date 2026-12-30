"""The check command: a site's pages and sitemap with no account and no config."""

import json
import re
import sys
import urllib.error
import urllib.request

import pytest
from helpers import HTMLH, run_cli, serve, world

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_check_with_no_config_no_keys_no_google_libs(bare_env, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "googleapiclient", None)
    monkeypatch.setitem(sys.modules, "google.oauth2", None)
    seen = serve(monkeypatch, world(["/", "/a"]))
    code, out, err = run_cli(monkeypatch, capsys, "check", "a.dev")
    assert code == 0 and "Traceback" not in err

    text = " ".join(out.split())
    assert "a.dev: 2 pages checked, 0 errors" in text
    assert "Next:" not in text and "indexwatch connect" not in text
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
    assert by["lastmod-missing"]["finding"] == "1 of 4 URLs has no lastmod"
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
    "argv",
    [["ftp://a.dev"], ["http://"], ["a.dev:99999999"], ["a.dev", "--limit", "-1"]],
)
def test_check_bad_arguments_exit_2_before_any_fetch(
    bare_env, monkeypatch, capsys, argv
):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network")
    )
    code, _, err = run_cli(monkeypatch, capsys, "check", *argv)
    assert code == 2 and err.strip()


def test_check_without_arguments_is_a_usage_error(bare_env, monkeypatch, capsys):
    assert run_cli(monkeypatch, capsys, "check")[0] == 2


def test_an_unreachable_site_says_to_check_the_address_and_nothing_else(
    cfg, monkeypatch, capsys
):
    serve(
        monkeypatch,
        {"https://down.example.dev/robots.txt": urllib.error.URLError("refused")},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "check", "down.example.dev")

    text = " ".join(out.split())
    assert "Check the address and that the site is up, then run check again." in text
    assert "Next:" not in text and "Fix the errors" not in text


def test_check_social_flag_is_opt_in(bare_env, monkeypatch, capsys):
    serve(monkeypatch, world(["/"]))

    _, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json")
    plain = {x["code"] for x in json.loads(out)["sites"][0]["findings"]}
    assert not plain & {"og-missing", "og-image-broken", "twitter-missing"}

    _, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--social", "--json")
    social = {x["code"] for x in json.loads(out)["sites"][0]["findings"]}
    assert {"og-missing", "og-image-broken", "twitter-missing"} <= social


PAGE_LOST = {"https://a.dev/a": (503, b"busy")}
ROBOTS_LOST = {"https://a.dev/robots.txt": (503, b"busy")}
SITEMAP_GONE = {
    "https://a.dev/robots.txt": b"User-agent: *",
    "https://a.dev/s.xml": (404, b""),
}


@pytest.mark.parametrize(
    "broken, argv, complete",
    [
        ({}, [], True),
        ({}, ["--limit", "1"], False),
        (PAGE_LOST, [], False),
        (ROBOTS_LOST, [], False),
        (SITEMAP_GONE, [], False),
        ({"https://a.dev/s.xml": (500, b"")}, [], False),
        ({"https://a.dev/i.png": (503, b"")}, [], False),
    ],
)
def test_check_is_complete_only_when_every_page_was_read_and_nothing_failed(
    cfg, monkeypatch, capsys, broken, argv, complete
):
    cfg("")
    serve(monkeypatch, {**world(["/", "/a"]), **broken})

    _, out, _ = run_cli(monkeypatch, capsys, "check", "a.dev", "--json", *argv)

    assert json.loads(out)["sites"][0]["complete"] is complete
