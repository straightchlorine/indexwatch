"""submit, bing submit and the lines they write: dry runs, --apply, failures, the engines that are not connected."""

import datetime
import io
import json

import pytest
from helpers import FakeBing, sub_args, submit_setup
from rich.console import Console

from indexwatch import bing_api, config, google_api, output, submit, web

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_bing_submit_dry_run_makes_no_submit_call(cfg, monkeypatch, capsys):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)

    assert submit.cmd_submit(sub_args()) == 0
    assert fb.submits() == []
    doc = json.loads(capsys.readouterr().out)
    assert [x["sitemap"] for x in doc["bing"]["sitemaps"]] == [
        "https://a.dev/sitemap.xml",
        "https://b.dev/old.xml",
        "https://b.dev/new.xml",
    ]  # old.xml is stale (2023)


def test_bing_submit_apply_submits_only_planned_once_and_logs(cfg, monkeypatch, capsys):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(config, "TODAY", datetime.date(2026, 11, 13))
    monkeypatch.setattr(
        bing_api, "day", lambda s: datetime.date(2026, 11, 10)
    )  # old.xml was crawled 3 days ago: not planned

    assert submit.cmd_submit(sub_args(apply=True)) == 0
    assert [(c[1]["siteUrl"], c[1]["feedUrl"]) for c in fb.submits()] == [
        ("https://a.dev/", "https://a.dev/sitemap.xml"),
        ("https://b.dev/", "https://b.dev/new.xml"),
    ]
    assert all(c[2] == 1 for c in fb.submits())  # a POST is tried once

    cap = capsys.readouterr()
    assert "SubmitFeed https://a.dev/ https://a.dev/sitemap.xml: submitted" in cap.err
    assert "SubmitFeed https://b.dev/ https://b.dev/new.xml: submitted" in cap.err


def test_bing_submit_failed_quota_does_not_crash(cfg, monkeypatch):
    cfg("")
    fb = FakeBing(quota=(400, "nope"))
    submit_setup(monkeypatch, fb)
    a = sub_args(apply=True, urls=True, reserve=5)
    d = submit.plan_bing_submit(a, a.urls, a.reserve)

    assert [u["skipped"] for u in d["urls"]] == [
        "quota unavailable: URL submissions skipped"
    ] * 2
    assert not [c for c in fb.submits() if c[0] == "SubmitUrlBatch"]
    assert any(x.startswith("Bing GetUrlSubmissionQuota") for x in output.FAILS)
    submit.show_bing_submit(d)


def test_submit_google_config_problem_fails_before_any_bing_write(cfg, monkeypatch):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(
        google_api, "gsc", lambda write=False: output.die("Google credentials not found")
    )

    a = sub_args(apply=True)
    a.bing_only = False
    with pytest.raises(SystemExit) as e:
        submit.cmd_submit(a)
    assert e.value.code == 2 and fb.calls == []


def test_bing_submit_urls_ignores_impossible_lastmod(cfg, monkeypatch):
    cfg("")
    fb = FakeBing()
    submit_setup(monkeypatch, fb)
    monkeypatch.setattr(
        web, "sitemap_urls", lambda sm: [("https://a.dev/x", "2024-02-30")]
    )

    monkeypatch.setattr(
        bing_api,
        "url_info",
        lambda site, u: (
            200,
            {
                "LastCrawledDate": "/Date(1700000000000)/",
                "DiscoveryDate": "/Date(1600000000000)/",
            },
        ),
    )
    monkeypatch.setattr(config, "TODAY", datetime.date(2023, 11, 15))

    d = submit.plan_bing_submit(sub_args(), True, 5)
    assert d["urls"][0]["candidates"] == []


def test_submit_does_the_connected_half_and_says_so(cfg, monkeypatch, capsys):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(config, "google_connected", lambda: False)
    monkeypatch.setattr(google_api, "gsc", lambda write=False: pytest.fail("no Google"))

    a = sub_args(bing_only=False)
    assert submit.cmd_submit(a) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["bing"]["sitemaps"] and doc["google"] is None
    assert doc["not_connected"] == ["Google"]

    a = sub_args(bing_only=False, json=False)
    assert submit.cmd_submit(a) == 0
    assert "Google is not connected" in capsys.readouterr().out


def test_submit_exit_2_when_the_asked_for_or_every_engine_is_missing(
    cfg, monkeypatch, capsys
):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(config, "google_connected", lambda: False)

    a = sub_args(bing_only=False, google_only=True)
    with pytest.raises(SystemExit) as e:
        submit.cmd_submit(a)
    assert e.value.code == 2 and "Google is not connected" in capsys.readouterr().err

    monkeypatch.setattr(config, "bing_connected", lambda: False)
    with pytest.raises(SystemExit) as e:
        submit.cmd_submit(sub_args(bing_only=False))
    assert e.value.code == 2 and "neither engine" in capsys.readouterr().err

    monkeypatch.setattr(config, "google_connected", lambda: True)
    monkeypatch.setattr(config, "bing_key", lambda: output.die("Bing is not connected"))
    with pytest.raises(SystemExit) as e:
        submit.cmd_submit(sub_args())  # Bing only, and Bing is not connected
    assert e.value.code == 2


def test_submit_text_has_one_banner_and_no_result_in_a_dry_run(cfg, monkeypatch, capsys):
    cfg("")
    submit_setup(monkeypatch, FakeBing())

    assert submit.cmd_submit(sub_args(json=False)) == 0
    out = capsys.readouterr().out
    assert out.count("DRY RUN") == 1 and "add --apply to submit" in out
    assert out.startswith(
        "DRY RUN: nothing is submitted; add --apply to submit. Sitemaps count as stale after 30 days.\n\nBING\n"
    )
    assert "Next:" not in out
    assert "(writing needs Full permission" not in out


def test_bing_submit_text_with_nothing_stale_prints_one_fresh_line_and_no_next(
    cfg, monkeypatch, capsys
):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(submit, "sitemap_reason", lambda a, feed: None)

    assert submit.cmd_bing_submit(sub_args(json=False, urls=False, reserve=5)) == 0
    out = capsys.readouterr().out
    assert "Every sitemap is fresh. Nothing to submit." in out and "Next:" not in out


def test_bing_submit_dry_run_banner_says_to_add_apply(cfg, monkeypatch, capsys):
    cfg("")
    submit_setup(monkeypatch, FakeBing())

    assert submit.cmd_bing_submit(sub_args(json=False, urls=False, reserve=5)) == 0
    out = capsys.readouterr().out
    assert out.startswith("DRY RUN: nothing is submitted; add --apply to submit.")
    assert "Next:" not in out


def test_a_failed_log_write_is_a_failure_and_is_noted(
    cfg, monkeypatch, capsys, tmp_path
):
    cfg("")
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the data directory should be")
    monkeypatch.setitem(config.CFG, "data_dir", str(blocked))
    monkeypatch.setattr(output, "FAILS", [])

    submit.log_write("submit", "bing a.dev", "submitted")

    assert any(x.startswith("could not write writes.log") for x in output.FAILS)
    assert "could not write writes.log" in capsys.readouterr().err


def test_a_long_bing_error_body_is_cut_in_the_result(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(bing_api, "bing", lambda *a, **k: (500, "x" * 500))
    monkeypatch.setattr(submit, "log_write", lambda *a: None)

    res = submit.send(
        "submit", "SubmitFeed", {"siteUrl": "https://a.dev/", "feedUrl": "f"}
    )

    assert res == "HTTP 500 " + "x" * 80


def test_a_place_in_the_plan_is_decoded_once_and_stays_text():
    """A literal %5B in a URL ("%255B" encoded) shows as %5B, never as a live "[" in the markup."""
    place = submit.site_place("https://a.dev/%255B%252F%255D/s.xml", "https://a.dev/")
    assert place == "/%5B%2F%5D/s.xml"
    assert (
        submit.site_place("https://b.dev/t/1984%E2%80%9385", "https://a.dev/")
        == "b.dev/t/1984–85"
    )

    Console(file=io.StringIO()).print(
        submit.site_place("https://a.dev/[/]x", "https://a.dev/")
    )  # no MarkupError
