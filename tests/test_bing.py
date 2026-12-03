"""Bing helpers and commands: feed reads, URL checks, never dates, malformed rows."""

import argparse
import datetime
import json
import time
import urllib.error
import urllib.request

import pytest
from helpers import (
    KEY,
    THROTTLE,
    FakeBing,
    failing_urlopen,
    http_error,
    run_cli,
    sub_args,
)

from indexwatch import (
    bing_api,
    config,
    engines,
    google_api,
    output,
    snapshots,
    submit,
    web,
)

pytestmark = pytest.mark.usefixtures("engines_connected")

NEVER_MS = "/Date(-62135596800000)/"
SEEN = "/Date(1600000000000)/"  # 2020-09-13
CRAWLED = "/Date(1700000000000)/"  # 2023-11-14
SITE = "https://a.dev/"


class Scripted(FakeBing):
    """FakeBing whose answers per method can be replaced: {method: (status, data)}."""

    def __init__(self, answers=None, **kw):
        super().__init__(**kw)
        self.answers = answers or {}

    def __call__(self, method, body=None, tries=4, base=2.0, **params):
        if method in self.answers:
            self.calls.append((method, body, tries))
            return self.answers[method]
        return super().__call__(method, body, tries, base, **params)


EMPTY = {
    "GetFeeds": (200, []),
    "GetCrawlStats": (200, []),
    "GetRankAndTrafficStats": (200, []),
}


def status_args(**kw):
    return argparse.Namespace(cmd="bing", sub="status", json=True, **kw)


def feed(url="https://a.dev/sitemap.xml", last=CRAWLED, status="Success", **kw):
    return {"Url": url, "Status": status, "UrlCount": 3, "LastCrawled": last, **kw}


def stats_row(date=CRAWLED, **kw):
    return {"Date": date, **dict.fromkeys(bing_api.CRAWL_FIELDS, 0), **kw}


def info(seen=SEEN, crawled=CRAWLED):
    return {"DiscoveryDate": seen, "LastCrawledDate": crawled}


@pytest.fixture
def one_site(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(config, "TODAY", datetime.date(2023, 11, 15))
    monkeypatch.setattr(bing_api, "bing_sites", lambda: [SITE])
    monkeypatch.setattr(web, "sitemaps_of", lambda site: [site + "sitemap.xml"])
    monkeypatch.setattr(google_api, "google_hosts", lambda: [])


def plan(monkeypatch, fb, **kw):
    monkeypatch.setattr(bing_api, "bing", fb)
    a = sub_args(**kw)
    return submit.plan_bing_submit(a, a.urls, a.reserve)


def test_a_failed_feed_read_skips_the_sitemaps_and_submits_nothing(
    one_site, monkeypatch
):
    fb = Scripted({"GetFeeds": (500, "boom")})
    d = plan(monkeypatch, fb, apply=True, urls=False, reserve=5)
    assert fb.submits() == []
    assert "sitemap submissions skipped" in d["sitemaps"][0]["reason"]
    assert d["sitemaps"][0]["result"] is None
    assert any("GetFeeds" in x for x in output.FAILS)


def test_urls_bing_cannot_check_are_reported_not_dropped(one_site, monkeypatch):
    monkeypatch.setattr(web, "sitemap_urls", lambda sm: [("https://a.dev/x", "")])
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (403, "no"))
    d = plan(monkeypatch, Scripted(), urls=True, reserve=5)
    assert d["urls"][0]["candidates"] == []
    assert any("GetUrlInfo" in x and "HTTP 403" in x for x in output.FAILS)


def test_a_null_url_answer_is_unchecked_not_a_crash(one_site, monkeypatch):
    monkeypatch.setattr(web, "sitemap_urls", lambda sm: [("https://a.dev/x", "")])
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (200, None))
    plan(monkeypatch, Scripted(), urls=True, reserve=5)
    assert any("unexpected answer" in x for x in output.FAILS)


def test_bing_status_lists_an_odd_url_answer_as_skipped(
    one_site, monkeypatch, capsys, tmp_path
):
    lst = tmp_path / "urls.txt"
    lst.write_text("https://a.dev/x\nhttps://a.dev/y\n")
    answers = {"https://a.dev/x": (200, None), "https://a.dev/y": (200, info())}
    monkeypatch.setattr(bing_api, "bing", Scripted(EMPTY))
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: answers[u])

    rc = engines.cmd_bing_status(status_args(urls=True, list=str(lst)))
    doc = json.loads(capsys.readouterr().out)

    assert rc == 3
    assert doc["urls"]["skipped"] == [
        {"url": "https://a.dev/x", "reason": "unexpected answer"}
    ]
    assert doc["urls"]["known"] == 1


def test_bing_status_shows_a_never_crawled_sitemap_as_never(
    one_site, monkeypatch, capsys
):
    monkeypatch.setattr(
        bing_api, "bing", Scripted({**EMPTY, "GetFeeds": (200, [feed(last=NEVER_MS)])})
    )

    engines.cmd_bing_status(status_args(urls=False))
    doc = json.loads(capsys.readouterr().out)
    assert doc["sitemaps"][0]["last_crawled_days"] is None
    engines.show_bing_status(doc)
    assert "never" in capsys.readouterr().out


def test_submit_says_a_never_crawled_sitemap_was_never_crawled(one_site, monkeypatch):
    fb = Scripted({"GetFeeds": (200, [feed(last=NEVER_MS)])})
    d = plan(monkeypatch, fb, urls=False, reserve=5)
    assert d["sitemaps"][0]["reason"] == "never crawled"


def test_a_sitemap_bing_never_read_is_an_info_finding(one_site, monkeypatch):
    monkeypatch.setattr(
        bing_api, "bing", Scripted({"GetFeeds": (200, [feed(last=NEVER_MS)])})
    )
    [x] = [x for x in engines.bing_findings() if x["code"] == "bing-sitemap-stale"]
    assert x["severity"] == "info" and x["finding"] == "sitemap not read by Bing yet"


def test_bing_numbers_keep_a_never_crawled_sitemap_as_none():
    d = {"stats": [], "feeds": [feed(url="https://a.dev/s.xml", last=NEVER_MS)]}
    assert bing_api.bing_numbers(SITE, d, None)["sitemaps"][0]["last_crawled"] is None


BAD_STATS = [
    {k: v for k, v in stats_row().items() if k != "Date"},
    stats_row(date=None),
    stats_row(date="2026-01-01"),
    stats_row(date="garbage"),
    stats_row(date="/Date(99999999999999999)/"),
    {k: v for k, v in stats_row().items() if k != "Code4xx"},
    stats_row(CrawlErrors="5"),
    "text",
    None,
]
BAD_FEEDS = [feed(last=None) | {"Status": 3}, {"Url": "https://a.dev/s.xml"}, "text"]


@pytest.mark.parametrize(
    "method,bad,good",
    [("GetCrawlStats", b, stats_row()) for b in BAD_STATS]
    + [("GetFeeds", b, feed()) for b in BAD_FEEDS],
)
def test_one_malformed_bing_row_is_skipped_and_noted(
    one_site, monkeypatch, method, bad, good
):
    monkeypatch.setattr(bing_api, "bing", Scripted({method: (200, [bad, good])}))
    data = {}
    engines.bing_findings(data=data)
    kept = data[SITE]["stats" if method == "GetCrawlStats" else "feeds"]
    assert kept == [good]
    assert f"Bing {method}: 1 unexpected rows skipped" in output.FAILS


def test_a_feed_without_a_crawl_date_is_read_as_never_crawled(one_site, monkeypatch):
    monkeypatch.setattr(
        bing_api, "bing", Scripted({"GetFeeds": (200, [feed(last=None)])})
    )
    assert bing_api.bing_rows("GetFeeds", siteUrl=SITE) == [feed(last=None)]


def test_two_crawl_issues_on_a_host_are_told_apart(one_site, monkeypatch):
    def where(issue):
        monkeypatch.setattr(
            bing_api, "bing", Scripted({"GetCrawlIssues": (200, [issue])})
        )
        [x] = [x for x in engines.bing_findings() if x["code"] == "bing-crawl-issue"]
        return x

    a, b = where({"Url": "https://a.dev/p1"}), where({"Url": "https://a.dev/p2"})
    assert a["where"] != b["where"] and a["where"].split("/")[0] == "a.dev"

    old, new = [a], [b]
    changes = snapshots.diff_findings(old, new)
    assert changes["findings_appeared"] and changes["findings_resolved"]
    assert where("é")["finding"] == 'crawl issue "é"'


def test_a_crawl_issue_on_a_url_is_placed_at_that_url_once(one_site, monkeypatch):
    monkeypatch.setattr(
        bing_api,
        "bing",
        Scripted({"GetCrawlIssues": (200, [{"Url": "https://a.dev/p1"}])}),
    )
    [x] = [x for x in engines.bing_findings() if x["code"] == "bing-crawl-issue"]
    assert x["where"] == "a.dev/p1" and x["finding"] == "crawl issue a.dev/p1"

    monkeypatch.setattr(
        bing_api, "bing", Scripted({"GetCrawlIssues": (200, [{"Issue": "Blocked"}])})
    )
    [x] = [x for x in engines.bing_findings() if x["code"] == "bing-crawl-issue"]
    assert x["where"] == "a.dev/Blocked"


@pytest.mark.parametrize(
    "lastmod,seen,crawled,reason",
    [
        ("", NEVER_MS, NEVER_MS, "unknown to Bing"),
        ("2024-01-01", SEEN, CRAWLED, "changed 2024-01-01, crawled 2023-11-14"),
        ("", SEEN, "/Date(1690000000000)/", "last crawled 2023-07-22"),
        ("", SEEN, CRAWLED, None),  # crawled yesterday-ish, fresh
        ("", SEEN, NEVER_MS, "never crawled"),
        ("2024-01-01", SEEN, NEVER_MS, "never crawled"),
    ],
)
def test_url_candidates(one_site, monkeypatch, lastmod, seen, crawled, reason):
    monkeypatch.setattr(web, "sitemap_urls", lambda sm: [("https://a.dev/x", lastmod)])
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (200, info(seen, crawled)))
    d = plan(monkeypatch, Scripted(), urls=True, reserve=5)
    got = [c["reason"] for c in d["urls"][0]["candidates"]]
    assert got == ([reason] if reason else [])


def test_url_batch_is_cut_to_quota_minus_reserve(one_site, monkeypatch):
    locs = [(f"https://a.dev/{n}", "") for n in range(8)]
    monkeypatch.setattr(web, "sitemap_urls", lambda sm: locs)
    monkeypatch.setattr(
        bing_api, "url_info", lambda site, u: (200, info(NEVER_MS, NEVER_MS))
    )

    fb = Scripted({"GetFeeds": (200, [feed()])})
    d = plan(monkeypatch, fb, apply=True, urls=True, reserve=5)
    [batch] = [c for c in fb.submits() if c[0] == "SubmitUrlBatch"]

    assert batch[1]["urlList"] == [u for u, _ in locs[:5]]
    assert len(d["urls"][0]["candidates"]) == 8 and d["urls"][0]["room"] == 5


@pytest.mark.parametrize(
    "body,yes",
    [
        (THROTTLE, True),
        ('{"ErrorCode":4}', True),
        ('{"ErrorCode": 4, "Message": "x"}', True),
        ('{"Message":"ERROR!!! ThrottleUser"}', True),
        ('{"ErrorCode":40,"Message":"other"}', False),
        ('{"ErrorCode":2,"Message":"InvalidApiKey"}', False),
        ("nope", False),
        (None, False),
    ],
)
def test_bings_throttle_answer_is_recognised(body, yes):
    assert bing_api.throttled(body) is yes
    assert bing_api.skip_reason(400, body) == ("throttled" if yes else "HTTP 400")


def test_a_throttled_call_is_recorded_as_throttled_not_as_http_400(cfg, monkeypatch):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def refuse(req, timeout=None):
        raise http_error(req.full_url, 400, "Bad Request", THROTTLE.encode())

    monkeypatch.setattr(urllib.request, "urlopen", refuse)

    st, body = bing_api.bing("GetUrlInfo", siteUrl=SITE, url=SITE + "x")
    assert st == 400 and bing_api.throttled(body)
    assert output.FAILS == ["Bing GetUrlInfo: throttled"]


def two_sites(monkeypatch, per_site=4):
    """Two Bing sites with `per_site` sitemap URLs each."""
    monkeypatch.setattr(
        bing_api, "bing_sites", lambda: ["https://a.dev/", "https://b.dev/"]
    )
    monkeypatch.setattr(
        web,
        "sitemap_urls",
        lambda sm: [(f"{sm[:-11]}p{n}", "") for n in range(per_site)],
    )


def test_a_throttle_answer_ends_the_lookups_for_the_rest_of_the_run(
    one_site, monkeypatch, capsys
):
    two_sites(monkeypatch)
    asked = []

    def url_info(site, u):
        asked.append(u)
        if len(asked) == 3:
            return 400, THROTTLE
        return 200, info(NEVER_MS, NEVER_MS)

    monkeypatch.setattr(bing_api, "url_info", url_info)
    fb = Scripted()
    monkeypatch.setattr(bing_api, "bing", fb)
    a = sub_args(urls=True, reserve=5, apply=True, json=False)

    assert submit.cmd_bing_submit(a) == 3  # a failure stays a failure
    assert asked == ["https://a.dev/p0", "https://a.dev/p1", "https://a.dev/p2"]

    out = capsys.readouterr().out
    assert "a.dev: 2 URL candidates" in out
    assert "2 more URLs not checked: Bing throttled the lookups" in out
    assert "b.dev: not checked: Bing throttled the lookups (4 URLs left)" in out
    assert "0 URL candidates" not in out
    assert "Run the command again later" in out

    [batch] = [c for c in fb.submits() if c[0] == "SubmitUrlBatch"]
    assert batch[1]["urlList"] == [
        "https://a.dev/p0",
        "https://a.dev/p1",
    ]  # what was checked is submitted
    assert any("not checked (throttled)" in x for x in output.FAILS)


def test_the_throttled_sites_are_in_the_json_document(one_site, monkeypatch):
    two_sites(monkeypatch, 2)
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (400, THROTTLE))
    monkeypatch.setattr(bing_api, "bing", Scripted())

    d = submit.plan_bing_submit(sub_args(), True, 5)

    assert d["throttled"] is True
    assert [(u["looked_up"], u["unchecked"], u["throttled"]) for u in d["urls"]] == [
        (0, 2, True),
        (0, 2, True),
    ]


def test_without_a_throttle_nothing_is_marked_unchecked(one_site, monkeypatch, capsys):
    two_sites(monkeypatch, 2)
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (200, info()))
    monkeypatch.setattr(bing_api, "bing", Scripted())

    d = submit.plan_bing_submit(sub_args(), True, 5)
    submit.show_bing_submit(d)

    assert d["throttled"] is False
    assert [(u["looked_up"], u["unchecked"]) for u in d["urls"]] == [(2, 0), (2, 0)]
    out = capsys.readouterr().out
    assert "not checked" not in out and "again later" not in out


def test_other_failed_lookups_are_said_too_without_stopping(
    one_site, monkeypatch, capsys
):
    monkeypatch.setattr(
        web,
        "sitemap_urls",
        lambda sm: [("https://a.dev/x", ""), ("https://a.dev/y", "")],
    )
    answers = {"https://a.dev/x": (403, "no"), "https://a.dev/y": (200, info())}
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: answers[u])
    monkeypatch.setattr(bing_api, "bing", Scripted())

    d = submit.plan_bing_submit(sub_args(), True, 5)
    submit.show_bing_submit(d)

    assert (d["urls"][0]["looked_up"], d["urls"][0]["throttled"]) == (1, False)
    assert (
        "1 more URLs not checked: the lookups failed (HTTP 403)"
        in capsys.readouterr().out
    )


def test_five_failed_lookups_in_a_row_end_the_lookups_for_the_rest_of_the_run(
    one_site, monkeypatch, capsys
):
    two_sites(monkeypatch)
    asked = []

    def url_info(site, u):
        asked.append(u)
        return 403, "no"

    monkeypatch.setattr(bing_api, "url_info", url_info)
    monkeypatch.setattr(bing_api, "bing", Scripted())

    d = submit.plan_bing_submit(sub_args(), True, 5)
    submit.show_bing_submit(d)

    assert len(asked) == 5 and asked[-1] == "https://b.dev/p0"
    assert [(u["looked_up"], u["unchecked"], u["throttled"]) for u in d["urls"]] == [
        (0, 4, False),
        (0, 4, False),
    ]
    assert d["throttled"] is False
    out = capsys.readouterr().out
    assert "a.dev: not checked: the lookups failed (HTTP 403) (4 URLs left)" in out
    assert "b.dev: not checked: the lookups failed (HTTP 403) (4 URLs left)" in out
    assert any("not checked (HTTP 403)" in x for x in output.FAILS)


def test_an_answer_between_failed_lookups_starts_the_count_again(one_site, monkeypatch):
    monkeypatch.setattr(
        web, "sitemap_urls", lambda sm: [(f"https://a.dev/p{n}", "") for n in range(12)]
    )
    answers = iter(
        [(403, "no")] * 4 + [(200, info())] + [(403, "no")] * 4 + [(200, info())] * 3
    )
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: next(answers))
    monkeypatch.setattr(bing_api, "bing", Scripted())

    d = submit.plan_bing_submit(sub_args(), True, 5)

    assert (d["urls"][0]["looked_up"], d["urls"][0]["unchecked"]) == (4, 8)


def test_the_lookup_stop_rule():
    stop = bing_api.LookupStop()
    for why in ["network error"] * 4 + [None] + ["HTTP 500"] * 4:
        stop.record(why)
        assert stop.why is None

    stop.record("HTTP 502")
    assert stop.why == "HTTP 502"

    throttle = bing_api.LookupStop()
    throttle.record("HTTP 500")
    throttle.record("throttled")
    assert throttle.why == "throttled"

    assert bing_api.stop_note("throttled") == "Bing throttled the lookups"
    assert bing_api.stop_note("HTTP 502") == "the lookups failed (HTTP 502)"


def test_progress_goes_to_stderr_every_ten_urls(one_site, monkeypatch, capsys):
    monkeypatch.setattr(
        web, "sitemap_urls", lambda sm: [(f"https://a.dev/p{n}", "") for n in range(25)]
    )
    monkeypatch.setattr(bing_api, "url_info", lambda site, u: (200, info()))
    monkeypatch.setattr(bing_api, "bing", Scripted())

    submit.plan_bing_submit(sub_args(), True, 5)

    err = capsys.readouterr().err
    assert "Bing: looking up URLs of a.dev/ 1/25\n" in err  # nothing measured yet
    assert "Bing: looking up URLs of a.dev/ 11/25 (less than a minute left)" in err
    assert "Bing: looking up URLs of a.dev/ 21/25" in err
    assert "22/25" not in err


def test_an_apply_that_submits_fewer_than_it_found_says_why(
    one_site, monkeypatch, capsys
):
    locs = [(f"https://a.dev/{n}", "") for n in range(8)]
    monkeypatch.setattr(web, "sitemap_urls", lambda sm: locs)
    monkeypatch.setattr(
        bing_api, "url_info", lambda site, u: (200, info(NEVER_MS, NEVER_MS))
    )
    monkeypatch.setattr(bing_api, "bing", Scripted({"GetFeeds": (200, [feed()])}))

    d = submit.plan_bing_submit(sub_args(apply=True), True, 5)
    submit.show_bing_submit(d)

    out = capsys.readouterr().out
    assert "8 URL candidates" in out and "submitting 5" in out
    assert "only 5 can be submitted: the daily quota 10 minus the reserve 5" in out


@pytest.mark.parametrize(
    "argv",
    [
        ("bing", "submit", "--reserve", "-1"),
        ("bing", "submit", "--stale-days", "-1"),
        ("submit", "--stale-days", "-1"),
        ("check", "a.dev", "--limit", "-1"),
    ],
)
def test_a_negative_count_is_a_usage_error(cfg, monkeypatch, capsys, argv):
    cfg("")
    monkeypatch.setattr(bing_api, "bing", lambda *a, **k: pytest.fail("no Bing call"))
    code, out, err = run_cli(monkeypatch, capsys, *argv, "--json")
    assert code == 2 and json.loads(out)["exit"] == 2
    assert "whole number of 0 or more" in err


def test_bing_network_error_returns_failure_tuple(cfg, monkeypatch):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)

    def boom(req, timeout=None):
        assert timeout == 30
        raise urllib.error.URLError(f"cannot reach {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", boom)

    st, body = bing_api.bing("GetUserSites")
    assert st == 0
    assert KEY not in body and "apikey=***" in body
    assert output.FAILS and KEY not in output.FAILS[0]


def test_bing_status_urls_host_not_in_bing_is_not_exit_3(monkeypatch, tmp_path):
    f = tmp_path / "l.txt"
    f.write_text("https://other.dev/x <- note\n")

    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(
        bing_api,
        "bing",
        lambda m, *a, **k: (
            200,
            {"DailyQuota": 1, "MonthlyQuota": 2} if m == "GetUrlSubmissionQuota" else [],
        ),
    )
    monkeypatch.setattr(bing_api, "bing_site_of", lambda u, sites: None)

    a = argparse.Namespace(list=str(f), urls=True, json=True, cmd="bing", sub="status")
    assert engines.cmd_bing_status(a) == 0


def test_bing_status_urls_says_when_bing_has_the_host_under_the_other_scheme(
    monkeypatch, tmp_path, capsys
):
    f = tmp_path / "l.txt"
    f.write_text("https://a.dev/x\nhttps://other.dev/y\n")
    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["http://a.dev/"])
    asked = []

    def bing(method, *a, **k):
        asked.append(method)
        return 200, {"DailyQuota": 1, "MonthlyQuota": 2} if "Quota" in method else []

    monkeypatch.setattr(bing_api, "bing", bing)

    a = argparse.Namespace(list=str(f), urls=True, json=True, cmd="bing", sub="status")
    assert engines.cmd_bing_status(a) == 0

    doc = json.loads(capsys.readouterr().out)
    assert doc["urls"]["skipped"] == [
        {
            "url": "https://a.dev/x",
            "reason": "Bing has only http://a.dev/, not the scheme of the page",
        },
        {"url": "https://other.dev/y", "reason": "host not in Bing Webmaster"},
    ]
    assert "GetUrlInfo" not in asked


def status_urls(monkeypatch, tmp_path, urls, answer, json=True):
    """Run `bing status --urls` over `urls` of one Bing site; `answer(url)` is the (status, body) of GetUrlInfo.
    Returns (exit code, the URLs Bing was asked about)."""
    f = tmp_path / "l.txt"
    f.write_text("".join(f"{u}\n" for u in urls))
    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(
        bing_api,
        "bing",
        lambda m, *a, **k: (
            200,
            {"DailyQuota": 1, "MonthlyQuota": 2} if "Quota" in m else [],
        ),
    )
    asked = []

    def url_info(site, u):
        asked.append(u)
        return answer(u)

    monkeypatch.setattr(bing_api, "url_info", url_info)

    a = argparse.Namespace(list=str(f), urls=True, json=json, cmd="bing", sub="status")
    return engines.cmd_bing_status(a), asked


def test_bing_status_urls_text_gives_every_skipped_url_its_own_reason(
    monkeypatch, tmp_path, capsys
):
    answers = {
        "https://a.dev/known": (200, info()),
        "https://a.dev/new": (200, info(NEVER_MS, NEVER_MS)),
        "https://a.dev/broken": (500, "boom"),
    }
    urls = [*answers, "https://other.dev/y"]

    code, _ = status_urls(monkeypatch, tmp_path, urls, answers.get, json=False)

    out = capsys.readouterr().out
    assert code == 3
    assert out[out.index("URL check") :] == (
        "URL check: known to Bing 1, unknown 1, not checked 2\n"
        "  unknown     a.dev/new\n"
        "  not checked a.dev/broken  (HTTP 500)\n"
        "  not checked other.dev/y  (host not in Bing Webmaster)\n"
    )
    assert "THROTTLED" not in out


def test_bing_status_urls_stops_at_the_first_throttle_answer(
    monkeypatch, tmp_path, capsys
):
    urls = [
        "https://a.dev/1",
        "https://a.dev/2",
        "https://other.dev/3",
        "https://a.dev/4",
    ]
    answers = {"https://a.dev/1": (200, info()), "https://a.dev/2": (400, THROTTLE)}

    code, asked = status_urls(monkeypatch, tmp_path, urls, answers.get)

    assert code == 3 and asked == ["https://a.dev/1", "https://a.dev/2"]
    assert json.loads(capsys.readouterr().out)["urls"] == {
        "known": 1,
        "unknown": [],
        "skipped": [
            {"url": "https://a.dev/2", "reason": "throttled"},
            {"url": "https://other.dev/3", "reason": "host not in Bing Webmaster"},
            {"url": "https://a.dev/4", "reason": "Bing throttled the lookups"},
        ],
    }


def test_bing_status_urls_text_says_why_the_lookups_stopped(
    monkeypatch, tmp_path, capsys
):
    urls = ["https://a.dev/1", "https://a.dev/2"]
    status_urls(monkeypatch, tmp_path, urls, lambda u: (400, THROTTLE), json=False)

    out = capsys.readouterr().out
    assert out[out.index("URL check") :] == (
        "URL check: known to Bing 0, unknown 0, not checked 2\n"
        "  not checked a.dev/1  (throttled)\n"
        "  not checked a.dev/2  (Bing throttled the lookups)\n"
    )


@pytest.mark.parametrize(
    "ok_at, asked_n",
    [
        ((), 5),  # five failures in a row end the lookups
        ({4}, 10),  # an answer in between starts the count again
    ],
)
def test_bing_status_urls_stops_after_five_failures_in_a_row(
    monkeypatch, tmp_path, capsys, ok_at, asked_n
):
    urls = [f"https://a.dev/{n}" for n in range(12)]

    def answer(u):
        return (200, info()) if int(u.rsplit("/", 1)[1]) in ok_at else (500, "boom")

    code, asked = status_urls(monkeypatch, tmp_path, urls, answer)

    assert code == 3 and asked == urls[:asked_n]
    skipped = json.loads(capsys.readouterr().out)["urls"]["skipped"]
    assert [x["reason"] for x in skipped[-1:]] == ["the lookups failed (HTTP 500)"]
    assert len(skipped) == len(urls) - len(ok_at)


@pytest.mark.parametrize("kind", ["url", "http400"])
def test_bing_rows_failure_is_empty_and_recorded(cfg, monkeypatch, kind):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)
    failing_urlopen(monkeypatch, kind)

    assert bing_api.bing_rows("GetCrawlStats", siteUrl="https://a/") == []
    assert len([x for x in output.FAILS if x.startswith("Bing GetCrawlStats")]) == 1

    bing_api.bing_rows("GetCrawlStats", siteUrl="https://a/")
    assert (
        len(set(output.FAILS)) == 1
    )  # one message, whatever bing() and bing_rows record


def test_bing_rows_only_a_list_is_success(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(bing_api, "bing", lambda m, **k: (200, [1]))
    assert bing_api.bing_rows("X") == [1] and not output.FAILS

    monkeypatch.setattr(bing_api, "bing", lambda m, **k: (200, []))
    assert (
        bing_api.bing_ok("X") == ([], True) and not output.FAILS
    )  # no rows is an answer

    for odd in (None, {}, {"a": 1}, "x"):  # an empty body, null, an object: failures
        output.FAILS.clear()
        monkeypatch.setattr(bing_api, "bing", lambda m, odd=odd, **k: (200, odd))
        assert bing_api.bing_ok("X") == ([], False) and output.FAILS == [
            "Bing X: unexpected answer"
        ]


def test_bing_findings_survives_failing_bing(cfg, monkeypatch):
    cfg("")
    monkeypatch.setenv("BING_API_KEY", KEY)
    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(google_api, "google_hosts", lambda: [])
    failing_urlopen(monkeypatch, "http400")

    assert engines.bing_findings() == []
    assert output.finish(argparse.Namespace(json=True, cmd="issues"), {}, None) == 3


def test_bing_status_failed_quota_does_not_crash(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(bing_api, "bing", lambda m, body=None, **k: (400, "nope"))
    a = argparse.Namespace(json=True, cmd="bing", sub="status", urls=False, list=None)
    assert engines.cmd_bing_status(a) == 3
    assert json.loads(capsys.readouterr().out)["quota"] is None


def crow(ms, **kw):
    return {"Date": f"/Date({ms})/", **dict.fromkeys(bing_api.CRAWL_FIELDS, 0), **kw}


DAY = 86400000
T0 = 1_763_000_000_000


def test_subtract_children():
    parent = [crow(T0, Code4xx=5, CrawlErrors=3), crow(T0 + DAY, Code4xx=1)]
    kids = [
        crow(T0, Code4xx=2, CrawlErrors=1),
        crow(T0, Code4xx=1),
        crow(T0 + DAY, Code4xx=4),
    ]

    got = engines.subtract_children(parent, kids)
    assert [(r["Code4xx"], r["CrawlErrors"]) for r in got] == [
        (2, 2),
        (0, 0),
    ]  # floored at 0

    assert parent[0]["Code4xx"] == 5  # input untouched
    assert engines.subtract_children(parent, []) == parent


def bing_setup(monkeypatch, stats):
    monkeypatch.setattr(bing_api, "bing_sites", lambda: list(stats))
    monkeypatch.setattr(google_api, "google_hosts", lambda: [])
    monkeypatch.setattr(
        bing_api,
        "bing_ok",
        lambda m, **k: (stats[k["siteUrl"]] if m == "GetCrawlStats" else [], True),
    )


def test_bing_findings_parent_is_own_and_wording(cfg, monkeypatch):
    cfg("")
    hub, kid = "https://a.dev/", "https://docs.a.dev/"
    bing_setup(
        monkeypatch,
        {
            hub: [crow(T0, Code4xx=3, CrawlErrors=3), crow(T0 + DAY, Code4xx=3)],
            kid: [
                crow(T0, Code4xx=3, CrawlErrors=2),
                crow(T0 + DAY, Code4xx=1, CrawlErrors=5),
            ],
        },
    )

    got = {(x["where"], x["finding"]): x["severity"] for x in engines.bing_findings()}
    own = " (subdomains excluded)"
    assert (
        "a.dev/",
        "1 crawl errors in the last 14 days of data, latest 2025-11-13 (data runs to 2025-11-14)"
        + own,
    ) in got
    assert got[("a.dev/", "2 URLs return 4xx" + own)] == "error"

    assert (
        "docs.a.dev/",
        "7 crawl errors in the last 14 days of data, latest 2025-11-14 (data runs to 2025-11-14)",
    ) in got
    assert got[("docs.a.dev/", "1 URL returns 4xx")] == "error"


def test_bing_findings_error_severity_by_age(cfg, monkeypatch):
    cfg("")
    s = "https://a.dev/"
    bing_setup(
        monkeypatch,
        {s: [crow(T0, CrawlErrors=1), crow(T0 + 2 * DAY), crow(T0 + 3 * DAY)]},
    )  # latest error 3 days before the newest row
    assert [
        x["severity"] for x in engines.bing_findings() if "crawl errors" in x["finding"]
    ] == ["info"]

    bing_setup(
        monkeypatch, {s: [crow(T0, CrawlErrors=1), crow(T0 + DAY), crow(T0 + 2 * DAY)]}
    )
    assert [
        x["severity"] for x in engines.bing_findings() if "crawl errors" in x["finding"]
    ] == ["warning"]


def test_bing_status_prints_parent_note(cfg, monkeypatch, capsys):
    cfg("")
    monkeypatch.setattr(
        bing_api, "bing_sites", lambda: ["https://a.dev/", "https://docs.a.dev/"]
    )
    monkeypatch.setattr(bing_api, "bing", lambda m, body=None, **k: (200, []))
    a = argparse.Namespace(json=False, cmd="bing", sub="status", urls=False, list=None)
    engines.cmd_bing_status(a)
    assert "a parent site's row includes its subdomains" in capsys.readouterr().out


def test_bing_status_leaves_out_the_parent_note_without_subdomains(
    cfg, monkeypatch, capsys
):
    cfg("")
    monkeypatch.setattr(bing_api, "bing_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(bing_api, "bing", lambda m, body=None, **k: (200, []))
    a = argparse.Namespace(json=False, cmd="bing", sub="status", urls=False, list=None)
    engines.cmd_bing_status(a)
    out = capsys.readouterr().out
    assert "a.dev" in out and "subdomains" not in out and "quota" not in out


def test_direct_children():
    sites = [
        "https://a.dev/",
        "https://docs.a.dev/",
        "https://app.a.dev/",
        "https://docs.app.a.dev/",
        "https://b.dev/",
    ]

    assert engines.direct_children("https://a.dev/", sites) == [
        "https://docs.a.dev/",
        "https://app.a.dev/",
    ]  # not docs.app: app's row has it
    assert engines.direct_children("https://app.a.dev/", sites) == [
        "https://docs.app.a.dev/"
    ]
    assert engines.direct_children("https://b.dev/", sites) == []


# ---- unverified Bing sites
def test_bing_sites_leaves_out_unverified(cfg, monkeypatch):
    cfg("")
    monkeypatch.setattr(
        bing_api,
        "bing",
        lambda m, **k: (
            200,
            [
                {"Url": "https://a.dev/", "IsVerified": True},
                {"Url": "https://b.dev/", "IsVerified": False},
            ],
        ),
    )
    assert bing_api.bing_sites() == ["https://a.dev/"]
