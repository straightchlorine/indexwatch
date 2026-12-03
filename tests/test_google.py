"""Tests for the Google side: Search Console requests, traffic, google perf, the property of a site, the
inspection order and the Google lines of sync and submit. No network."""

import datetime
import json
import pathlib
import time
import types

import pytest
from helpers import (
    D0,
    KEY,
    FakeBing,
    FakeResp,
    GErr,
    World,
    conf,
    db,
    fake_gsc,
    gsc,
    pages_of,
    run_cli,
    sub_args,
    submit_setup,
    sync_json,
)

from indexwatch import (
    bing_api,
    config,
    engines,
    gather,
    google_api,
    output,
    store,
    submit,
    urltools,
    web,
)

pytestmark = pytest.mark.usefixtures("engines_connected")

RATE_LIMIT = b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'
END = D0 - datetime.timedelta(days=2)  # the last day with final data


def request(*results):
    """A Search Console request: each execute() gives the next result, an exception is raised."""
    left = list(results)
    calls = []

    def execute():
        calls.append(1)
        r = left.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    return types.SimpleNamespace(execute=execute, calls=calls)


def analytics(monkeypatch, answer):
    """A fake Search Console service whose searchanalytics().query(siteUrl, body) is answer(body) (rows);
    returns the bodies it was asked."""
    bodies = []

    def query(siteUrl, body):
        bodies.append(body)
        return types.SimpleNamespace(execute=lambda: {"rows": answer(body)})

    svc = types.SimpleNamespace(
        searchanalytics=lambda: types.SimpleNamespace(query=query)
    )
    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    return bodies


def row(key, clicks=1, impressions=10, position=3):
    return {
        "keys": [key],
        "clicks": clicks,
        "impressions": impressions,
        "position": position,
    }


# ---------------------------------------------------------------- ex
def test_ex_retries_a_rate_limit_answer_but_not_a_missing_permission(cfg, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    limited = GErr(403, RATE_LIMIT)
    r = request(limited, limited, {"ok": 1})
    assert google_api.ex(r) == {"ok": 1} and len(r.calls) == 3 and sleeps == [2.0, 4.0]

    denied = GErr(403, b'{"error":{"errors":[{"reason":"forbidden"}]}}')
    r = request(denied, {"ok": 1})
    with pytest.raises(GErr):
        google_api.ex(r)
    assert len(r.calls) == 1


# ---------------------------------------------------------------- traffic
def test_traffic_window_holds_exactly_the_days_asked_for(today, monkeypatch):
    bodies = analytics(monkeypatch, lambda body: [])
    google_api.google_page_traffic(gather.TRAFFIC_DAYS, "sc-domain:a.dev")
    first, last = (
        datetime.date.fromisoformat(bodies[0][k]) for k in ("startDate", "endDate")
    )
    assert last == END and (last - first).days + 1 == gather.TRAFFIC_DAYS == 28


def test_traffic_reads_page_after_page_until_a_short_one(today, monkeypatch):
    monkeypatch.setattr(google_api, "SEARCH_ROWS", 2)
    pages = [row(f"https://a.dev/p{n}") for n in range(5)]
    bodies = analytics(
        monkeypatch,
        lambda body: (
            pages[body.get("startRow", 0) : body.get("startRow", 0) + 2]
            if body["dimensions"] == ["page"]
            else []
        ),
    )

    traffic = google_api.google_page_traffic(gather.TRAFFIC_DAYS, "sc-domain:a.dev")
    assert sorted(traffic) == [f"https://a.dev/p{n}" for n in range(5)]
    assert [b["startRow"] for b in bodies] == [0, 2, 4]


def test_traffic_adds_up_urls_that_are_one_page_after_norm(today, monkeypatch):
    analytics(
        monkeypatch,
        lambda body: [
            row("https://a.dev/a/", 5, 50, 3),
            row("https://a.dev/a", 1, 10, 8),
            row("https://a.dev/b", 2, 20, 4),
        ],
    )

    traffic = google_api.google_page_traffic(gather.TRAFFIC_DAYS, "sc-domain:a.dev")
    assert traffic == {
        "https://a.dev/a": [6, 60, pytest.approx((3 * 50 + 8 * 10) / 60)],
        "https://a.dev/b": [2, 20, 4],
    }


# ---------------------------------------------------------------- google perf
def perf_service(monkeypatch, pages=(), queries=()):
    """A service for google perf: one clicks-per-day row per day of the last 100 days, and the given top lists."""
    bodies = []

    def query(siteUrl, body):
        bodies.append(body)
        dim = body["dimensions"][0]
        if dim == "date":
            rows = [row(str(END - datetime.timedelta(days=n))) for n in range(100)]
        else:
            rows = list(pages if dim == "page" else queries)[: body["rowLimit"]]
        return types.SimpleNamespace(execute=lambda: {"rows": rows})

    svc = types.SimpleNamespace(
        sites=lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(
                execute=lambda: {
                    "siteEntry": [
                        {"siteUrl": "sc-domain:a.dev", "permissionLevel": "siteOwner"}
                    ]
                }
            )
        ),
        sitemaps=lambda: types.SimpleNamespace(
            list=lambda siteUrl: types.SimpleNamespace(
                execute=lambda: {
                    "sitemap": [
                        {
                            "path": "https://a.dev/s.xml",
                            "errors": "2",
                            "lastDownloaded": "2026-11-10T08:00:00Z",
                        }
                    ]
                }
            )
        ),
        searchanalytics=lambda: types.SimpleNamespace(query=query),
    )

    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    return bodies


def test_perf_windows_months_and_top_lists(cfg, today, monkeypatch, capsys):
    cfg("")
    pages = [row("https://a.dev/x", 9, 90), row("https://a.dev/y", 3, 30)]
    queries = [row("site:a.dev", 50, 500), row("fix it", 4, 40), row("more", 2, 20)]
    bodies = perf_service(monkeypatch, pages, queries)

    code, out, _ = run_cli(monkeypatch, capsys, "google", "perf", "--top", "2", "--json")
    d = json.loads(out)

    assert code == 0 and d["command"] == "google perf" and d["exit"] == 0
    assert [(w["window"], w["clicks"], w["impressions"]) for w in d["windows"]] == [
        ("last 30 days", 30, 300),
        ("previous 30", 30, 300),
        ("days 60-90", 30, 300),
    ]
    assert d["through"] == str(END) and d["history_since"] == str(
        END - datetime.timedelta(days=99)
    )

    assert sum(m["clicks"] for m in d["months"]) == 100
    assert d["sitemaps"] == [
        {
            "sitemap": "https://a.dev/s.xml",
            "errors": 2,
            "warnings": 0,
            "downloaded": "2026-11-10",
            "pending": False,
        }
    ]

    assert [r["page"] for r in d["top_pages"]] == ["https://a.dev/x", "https://a.dev/y"]
    assert [r["query"] for r in d["top_queries"]] == [
        "fix it",
        "more",
    ]  # site: is hidden

    top = [b for b in bodies if b["dimensions"] != ["date"]]
    assert {b["rowLimit"] for b in top} == {22}
    start, end = (
        datetime.date.fromisoformat(top[0][k]) for k in ("startDate", "endDate")
    )
    assert end == END and (end - start).days + 1 == 28


def test_perf_prints_queries_without_control_characters(cfg, today, monkeypatch, capsys):
    cfg("")
    perf_service(monkeypatch, [], [row("pay\x1b[2Jnow\x07", 4, 40)])
    code, out, _ = run_cli(monkeypatch, capsys, "google", "perf")
    assert code == 0 and "pay[2Jnow" in out and "\x1b" not in out and "\x07" not in out
    assert f"data to {END}" in out


def test_perf_headings_columns_and_page_paths(cfg, today, monkeypatch, capsys):
    cfg("")
    perf_service(monkeypatch, [row("https://a.dev/p", 4, 40)], [row("q", 1, 10)])
    code, out, _ = run_cli(monkeypatch, capsys, "google", "perf")
    assert code == 0
    for heading in (
        "Sitemaps",
        "Clicks and impressions",
        "By month",
        "Top pages on a.dev, last 28 days",
        "Top queries, last 28 days",
    ):
        assert heading in out

    assert "30 to 60 days ago" in out and "60 to 90 days ago" in out
    assert " /p " in out and "https://a.dev/p" not in out
    assert "state" not in out  # every sitemap is fine


@pytest.mark.parametrize(
    "flag, value", [("--top", "-1"), ("--top", "0"), ("--days", "-5"), ("--days", "x")]
)
def test_perf_refuses_a_count_below_one_before_any_call(
    cfg, monkeypatch, capsys, flag, value
):
    cfg("")
    monkeypatch.setattr(
        google_api, "gsc", lambda write=False: pytest.fail("no Google call")
    )

    code, out, err = run_cli(
        monkeypatch, capsys, "google", "perf", flag, value, "--json"
    )
    assert (
        code == 2 and json.loads(out)["exit"] == 2 and "whole number of 1 or more" in err
    )


# ---------------------------------------------------------------- the property of a site
def http_bing_world(cfg, monkeypatch, tmp_path):
    """A Bing site registered as http://, the sitemap and the pages on https://, a URL-prefix property."""
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    w = World(monkeypatch)
    w.table["http://a.dev/robots.txt"] = b"Sitemap: https://a.dev/s.xml\n"
    bing_answer = w.bing_answer

    def answer(url):
        if "GetUserSites" in url:
            sites = [{"Url": "http://a.dev/", "IsVerified": True}]
            return FakeResp(url, [], json.dumps({"d": sites}).encode())
        return bing_answer(url)

    w.bing_answer = answer
    service = w.service

    def with_sites():
        svc = service()
        svc.sites = lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(
                execute=lambda: {
                    "siteEntry": [
                        {"siteUrl": "https://a.dev/", "permissionLevel": "siteOwner"}
                    ]
                }
            )
        )
        return svc

    monkeypatch.setattr(google_api, "gsc", lambda write=False: with_sites())
    return w


def test_property_is_chosen_from_the_pages_not_from_an_http_bing_site(
    cfg, monkeypatch, capsys, tmp_path, today
):
    w = http_bing_world(cfg, monkeypatch, tmp_path)
    code, doc, _ = sync_json(monkeypatch, capsys)
    g = doc["sites"][0]["google"]
    assert g["known"] is True and g["property"] == "https://a.dev/"

    assert sorted(w.inspected) == [
        "https://a.dev/",
        "https://a.dev/a",
        "https://a.dev/b",
    ]


def test_page_base_takes_the_scheme_of_the_pages():
    assert urltools.page_base("http://a.dev/", ["https://a.dev/x"]) == "https://a.dev/"
    assert urltools.page_base("https://a.dev/", []) == "https://a.dev/"


# ---------------------------------------------------------------- sync output
def test_a_failed_google_read_is_not_reported_as_not_in_search_console(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)

    def broken(write=False):
        raise RuntimeError("HTTP 500 backendError")

    monkeypatch.setattr(google_api, "gsc", broken)
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["sites"][0]["google"]["known"] is None

    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    line = next(ln for ln in out.splitlines() if ln.startswith("| a.dev "))
    cells = [c.strip() for c in line.strip("|").split("|")]
    assert "not read" in cells and "not in Search Console" not in out


def test_a_host_google_does_not_list_is_still_not_in_search_console(
    cfg, monkeypatch, capsys, tmp_path, today
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    w = World(monkeypatch)
    service = w.service

    def no_sites():
        svc = service()
        svc.sites = lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(execute=lambda: {"siteEntry": []})
        )
        return svc

    monkeypatch.setattr(google_api, "gsc", lambda write=False: no_sites())
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["sites"][0]["google"] == {"known": False, "property": None}


def calls_of(tmp_path):
    """[(day, property, calls)] of the inspection ledger."""
    return [
        (datetime.date.fromisoformat(r["day"]), r["property"], r["calls"])
        for r in db(tmp_path, "SELECT * FROM inspect_calls ORDER BY day, property")
    ]


# ---------------------------------------------------------------- the inspection order
def test_pages_whose_inspection_keeps_failing_do_not_starve_the_rest(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 2\n")
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c", "/d"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and w.inspected == ["https://a.dev/", "https://a.dev/a"]
    assert doc["sites"][0]["google"]["failed_urls"] == [
        "https://a.dev/",
        "https://a.dev/a",
    ]

    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)  # the next day: the failures go last
    assert w.inspected == ["https://a.dev/b", "https://a.dev/c"]

    today(2)
    w.forget()
    sync_json(monkeypatch, capsys)
    assert w.inspected == ["https://a.dev/d", "https://a.dev/b"]

    p = pages_of(tmp_path, 3)
    assert p["/d"]["g_checked"] == str(D0 + datetime.timedelta(days=2))


def test_failed_inspections_count_toward_the_budget_of_the_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 3\n")
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c", "/d"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    sync_json(monkeypatch, capsys)
    assert len(w.inspected) == 3  # two failed, one answered

    w.forget()
    _, doc, _ = sync_json(monkeypatch, capsys)  # the same day: nothing left
    assert w.inspected == []
    g = doc["sites"][0]["google"]
    assert g["stopped"] == "inspect_budget"
    assert calls_of(tmp_path) == [(D0, "sc-domain:a.dev", 3)]  # two failed, one answered

    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)  # the next day the budget is new
    assert len(w.inspected) == 3


def test_the_failures_of_a_day_add_up_over_the_syncs_of_that_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 7\n")
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c", "/d"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    sync_json(monkeypatch, capsys)  # 2 failed, 3 answered
    w.forget()
    sync_json(monkeypatch, capsys)  # the two failures again: 7 of 7 used
    assert len(w.inspected) == 2

    w.forget()
    _, doc, _ = sync_json(monkeypatch, capsys)
    assert w.inspected == []
    assert calls_of(tmp_path) == [
        (D0, "sc-domain:a.dev", 7)
    ]  # 5, then the two failures again


def test_the_failures_of_an_interrupted_sync_still_count_after_it_is_resumed(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 5\n")
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c", "/d"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    def stop_after_the_third(seconds):  # inspect_urls sleeps after each URL
        if len(w.inspected) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", stop_after_the_third)
    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 130 and len(w.inspected) == 3  # two failed, one answered

    monkeypatch.setattr(time, "sleep", lambda s: None)
    w.forget()
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["resumed"] is True
    assert len(w.inspected) == 2  # 5 - 1 answered - 2 failed

    assert calls_of(tmp_path) == [
        (D0, "sc-domain:a.dev", 5)
    ]  # 3 before the interrupt, 2 after


def test_failed_inspections_of_another_host_of_the_property_count(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 4\n")  # both hosts are in the one property
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    sync_json(monkeypatch, capsys, "a.dev")
    assert len(w.inspected) == 3  # two failed, one answered

    w.forget()
    sync_json(monkeypatch, capsys, "b.dev")
    assert (
        len(w.inspected) == 1
    )  # 4 - 3: the failed calls of a.dev used quota of the property
    assert calls_of(tmp_path) == [(D0, "sc-domain:a.dev", 4)]


def test_failures_survive_a_resume_that_names_another_host(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 5\n")
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.answers = {f"https://a.dev{p}": RuntimeError("bad url") for p in ("/", "/a")}

    def stop_after_the_third(seconds):  # inspect_urls sleeps after each URL
        if len(w.inspected) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", stop_after_the_third)
    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 130 and len(w.inspected) == 3  # a.dev: two failed, one answered

    monkeypatch.setattr(time, "sleep", lambda s: None)
    w.forget()
    _, doc, _ = sync_json(monkeypatch, capsys, "b.dev")  # carries a.dev, as it was
    assert doc["resumed"] is True and len(w.inspected) == 2  # 5 - 3

    w.forget()
    sync_json(monkeypatch, capsys, "a.dev")
    assert w.inspected == []  # the 5 calls of the day are all spent
    assert calls_of(tmp_path) == [(D0, "sc-domain:a.dev", 5)]


def test_a_fresh_run_stays_within_the_budget_of_the_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 2\n")
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    assert len(w.inspected) == 2

    w.forget()
    sync_json(monkeypatch, capsys)  # the same day: nothing left
    assert w.inspected == []

    sync_json(
        monkeypatch, capsys, "--fresh"
    )  # --fresh makes every page stale, not the budget bigger
    assert w.inspected == []
    assert calls_of(tmp_path) == [(D0, "sc-domain:a.dev", 2)]

    today(1)
    sync_json(monkeypatch, capsys, "--fresh")  # the next day the budget is new
    assert len(w.inspected) == 2
    assert calls_of(tmp_path)[-1][1:] == ("sc-domain:a.dev", 2)


def test_a_skipped_inspection_is_not_a_call(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/a": GErr(
            403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'
        )
    }

    sync_json(monkeypatch, capsys)
    assert w.inspected == [
        "https://a.dev/",
        "https://a.dev/a",
    ]  # Google stopped at the second
    assert calls_of(tmp_path) == [(D0, "sc-domain:a.dev", 1)]


def test_a_page_that_is_inspected_again_successfully_leaves_the_failed_list(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {"https://a.dev/a": RuntimeError("bad url")}

    _, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["sites"][0]["google"]["failed_urls"] == ["https://a.dev/a"]

    w.answers = {}
    today(1)
    _, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["sites"][0]["google"]["failed_urls"] == []


# ---------------------------------------------------------------- submit
def test_a_rejected_google_sitemap_submit_exits_1_and_is_logged_redacted(
    cfg, monkeypatch, capsys, tmp_path
):
    cfg("")
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(config, "bing_connected", lambda: False)
    monkeypatch.setattr(bing_api, "bing_sites", lambda: [])
    monkeypatch.setattr(output, "KEY", KEY)
    monkeypatch.setattr(google_api, "google_hosts", lambda: [])
    monkeypatch.setattr(engines, "all_sites", lambda: ["https://a.dev/"])
    monkeypatch.setattr(web, "sitemaps_of", lambda site: [site + "sitemap.xml"])

    def refuse():
        raise RuntimeError(f"HTTP 400 apikey={KEY}")

    svc = types.SimpleNamespace(
        sites=lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(
                execute=lambda: {
                    "siteEntry": [
                        {"siteUrl": "sc-domain:a.dev", "permissionLevel": "siteOwner"}
                    ]
                }
            )
        ),
        sitemaps=lambda: types.SimpleNamespace(
            list=lambda siteUrl: types.SimpleNamespace(execute=lambda: {"sitemap": []}),
            submit=lambda siteUrl, feedpath: types.SimpleNamespace(execute=refuse),
        ),
    )

    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)
    code = submit.cmd_submit(sub_args(apply=True, bing_only=False))
    out, err = capsys.readouterr()
    doc = json.loads(out)

    assert code == 1 and doc["exit"] == 1
    (g,) = doc["google"]
    assert g["result"].startswith("RuntimeError: HTTP 400") and KEY not in out + err
    log = (pathlib.Path(config.CFG["data_dir"]) / "writes.log").read_text()
    assert "RuntimeError: HTTP 400" in log and KEY not in log


def google_of_a_only(monkeypatch):
    """Sites http://a.dev/ and http://b.dev/ whose pages are https://, and a Search Console that has only
    https://a.dev/ and no sitemap."""
    submit_setup(monkeypatch, FakeBing())
    monkeypatch.setattr(config, "bing_connected", lambda: False)
    monkeypatch.setattr(engines, "all_sites", lambda: ["http://a.dev/", "http://b.dev/"])
    monkeypatch.setattr(  # the Bing site is http://, the sitemaps and the pages https://
        web, "sitemaps_of", lambda site: [site.replace("http:", "https:") + "s.xml"]
    )

    svc = types.SimpleNamespace(
        sites=lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(
                execute=lambda: {
                    "siteEntry": [
                        {"siteUrl": "https://a.dev/", "permissionLevel": "siteOwner"}
                    ]
                }
            )
        ),
        sitemaps=lambda: types.SimpleNamespace(
            list=lambda siteUrl: types.SimpleNamespace(execute=lambda: {"sitemap": []})
        ),
    )

    monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)


def test_submit_finds_the_property_by_the_scheme_of_the_pages(cfg, monkeypatch, capsys):
    cfg("")
    google_of_a_only(monkeypatch)

    code = submit.cmd_submit(sub_args(bing_only=False))
    doc = json.loads(capsys.readouterr().out)

    assert code == 0
    assert doc["google"] == [
        {
            "sitemap": "https://a.dev/s.xml",
            "reason": "not in Search Console",
            "result": None,
        }
    ]
    assert doc["no_property"] == ["b.dev"]


def test_submit_text_says_which_hosts_are_not_in_search_console(
    cfg, monkeypatch, capsys
):
    cfg("")
    google_of_a_only(monkeypatch)

    assert submit.cmd_submit(sub_args(bing_only=False, json=False)) == 0

    out = capsys.readouterr().out
    assert out.startswith("DRY RUN: nothing is submitted. Sitemaps count as stale after")
    assert out[out.index("GOOGLE") :] == (
        "GOOGLE\n"
        "+-------------+-----------------------+--------+\n"
        "| sitemap     | reason                | result |\n"
        "+-------------+-----------------------+--------+\n"
        "| a.dev/s.xml | not in Search Console | -      |\n"
        "+-------------+-----------------------+--------+\n"
        "\n"
        "b.dev: not in Search Console, skipped\n"
        "\n"
        "Next: indexwatch submit --apply\n"
    )


def test_submit_apply_names_the_google_permission_and_writes_no_next_line(
    cfg, monkeypatch, capsys
):
    cfg("")
    google_of_a_only(monkeypatch)

    assert (
        submit.cmd_submit(sub_args(bing_only=False, json=False, apply=True)) == 1
    )  # the fake has no submit
    out = capsys.readouterr().out
    assert "(writing needs Full permission" in out and "Next:" not in out


def test_google_hosts_without_credentials_or_a_property_list_does_not_die(
    cfg, monkeypatch, capsys
):
    cfg("")
    monkeypatch.setattr(
        google_api, "gsc", lambda write=False: output.die("Google credentials not found")
    )
    assert google_api.google_hosts() == []
    assert "credentials" in capsys.readouterr().err

    monkeypatch.setattr(
        google_api,
        "gsc",
        lambda write=False: type(
            "S",
            (),
            {"sites": lambda self: type("M", (), {"list": lambda self, **k: None})()},
        )(),
    )  # the property list cannot be read: recorded, not fatal
    assert google_api.google_hosts() == []
    assert any("sites.list" in x for x in output.FAILS)


OK_INSPECT = {"inspectionResult": {"indexStatusResult": {"verdict": "PASS"}}}


@pytest.mark.parametrize(
    "err",
    [
        GErr(429),
        GErr(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'),
        GErr(403, b'{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}'),
    ],
)
def test_inspect_stops_when_quota_is_spent(cfg, monkeypatch, err):
    cfg("")
    calls = fake_gsc(monkeypatch, [OK_INSPECT, err])

    rows = google_api.inspect_urls(
        ["https://a.dev/1", "https://a.dev/2", "https://a.dev/3", "https://a.dev/4"],
        "sc-domain:a.dev",
    )

    assert calls == [
        "https://a.dev/1",
        "https://a.dev/2",
    ]  # no retry of the quota answer, nothing after it
    assert [r["verdict"] for r in rows] == ["PASS", "SKIPPED", "SKIPPED", "SKIPPED"]
    assert {r["coverageState"] for r in rows[1:]} == {"quota spent"}


def test_inspect_other_errors_are_not_quota(cfg, monkeypatch):
    cfg("")
    calls = fake_gsc(
        monkeypatch,
        [
            GErr(
                403, b'{"error":{"message":"User does not have sufficient permission"}}'
            ),
            OK_INSPECT,
        ],
    )

    rows = google_api.inspect_urls(
        ["https://a.dev/1", "https://a.dev/2"], "sc-domain:a.dev"
    )

    assert [r["verdict"] for r in rows] == ["ERROR", "PASS"] and len(calls) == 2
    assert not google_api.quota_spent(GErr(500)) and not google_api.quota_spent(
        ValueError("quota")
    )


def test_sync_goes_on_when_the_google_client_cannot_be_used(
    cfg, monkeypatch, capsys, tmp_path, today
):
    """A revoked login is a failure of this run, not the end of it."""
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    assert sync_json(monkeypatch, capsys)[0] == 0
    today(2)

    def revoked(write=False):
        output.die(
            "the stored Google login has expired or was withdrawn.\nLog in again with: indexwatch connect google --oauth CLIENT_SECRETS"
        )

    monkeypatch.setattr(google_api, "gsc", revoked)
    capsys.readouterr()

    code, doc, err = sync_json(monkeypatch, capsys, "--fresh")
    assert code == 3 and doc["snapshot"] == 2
    assert any("indexwatch connect google again" in x for x in doc["errors"])
    snaps = db(tmp_path, "SELECT finished FROM snapshot ORDER BY id")
    assert all(x["finished"] for x in snaps)

    a = pages_of(tmp_path, 2)["/a"]
    assert a["g_indexed"] == 1 and a["g_checked"] == str(D0)  # the old values stay
    assert a["b_checked"] == str(D0 + datetime.timedelta(days=2))  # Bing went on
    assert w.lookups()


# ---------------------------------------------------------------- the whole answer is kept
REAL = "https://blog.example.dev/en/02-eda/"


def real_answer():
    """What the API gave for a page that Google crawled and did not index, as the full inspectionResult."""
    answer = gsc("inspections.json")[REAL]
    return {
        "inspectionResult": {
            **answer,
            "mobileUsabilityResult": {"verdict": "VERDICT_UNSPECIFIED"},
        }
    }


def test_inspect_rows_carry_the_answer_without_what_the_history_does_not_keep(
    cfg, monkeypatch
):
    cfg("")
    fake_gsc(monkeypatch, [real_answer(), GErr(500)])
    monkeypatch.setattr(time, "sleep", lambda s: None)

    rows = google_api.inspect_urls([REAL, "https://a.dev/2"], "sc-domain:example.dev")
    kept = gsc("inspections.json")[REAL]
    assert rows[0]["answer"] == kept and set(rows[0]["answer"]) == set(
        google_api.ANSWER_KEYS
    ) - {"richResultsResult"}

    assert rows[0]["answer"]["indexStatusResult"]["referringUrls"] == [
        "https://blog.example.dev/sitemap.xml"
    ]
    assert rows[0]["link"] == kept["inspectionResultLink"]  # the flat keys stay
    assert rows[0]["coverageState"] == "Crawled - currently not indexed"
    assert rows[1]["verdict"] == "ERROR" and "answer" not in rows[1]


def test_inspect_keeps_the_rich_results_of_an_indexed_page(cfg, monkeypatch):
    cfg("")
    indexed_url = "https://wiki.example.dev/t/13th_Youth_in_Film_Awards"
    answer = gsc("inspections.json")[indexed_url]
    fake_gsc(monkeypatch, [{"inspectionResult": answer}])
    monkeypatch.setattr(time, "sleep", lambda s: None)

    (row_,) = google_api.inspect_urls([indexed_url], "sc-domain:example.dev")
    assert row_["answer"] == answer and row_["richResults"] == "PASS"
    assert (
        row_["answer"]["richResultsResult"]["detectedItems"][0]["richResultType"]
        == "Breadcrumbs"
    )


def test_traffic_tells_which_urls_google_saw_as_it_wrote_them(today, monkeypatch):
    analytics(
        monkeypatch,
        lambda body: [
            row("https://a.dev/a/", 5, 50, 3),
            row("https://a.dev/a", 1, 10, 8),
            row("https://a.dev/t/X?size=8000", 0, 4, 9),
        ],
    )

    seen = {}
    traffic = google_api.google_page_traffic(
        gather.TRAFFIC_DAYS, "sc-domain:a.dev", seen=seen
    )
    assert seen == {
        "https://a.dev/a/": 50,
        "https://a.dev/a": 10,
        "https://a.dev/t/X?size=8000": 4,
    }
    assert sorted(traffic) == [
        "https://a.dev/a",
        "https://a.dev/t/X?size=8000",
    ]  # "/a/" and "/a" are one page after norm()

    assert (
        google_api.google_page_traffic(gather.TRAFFIC_DAYS, "sc-domain:a.dev") == traffic
    )


def test_the_real_search_rows_are_all_seen(today, monkeypatch):
    rows = gsc("search_pages.json")
    analytics(monkeypatch, lambda body: rows)
    seen = {}
    google_api.google_page_traffic(
        gather.TRAFFIC_DAYS, "sc-domain:example.dev", seen=seen
    )
    assert len(seen) == len(rows) > 100
    assert seen["https://wiki.example.dev/t/Rojda_Sekers%C3%B6z?size=8000"] == 2


def test_sync_stores_each_answer_by_url_and_day_and_none_for_a_failure(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/a": real_answer(),
        "https://a.dev/b": RuntimeError("bad url"),
    }

    code, doc, _ = sync_json(monkeypatch, capsys)
    conn = store.open_ro(tmp_path / "data")
    day = str(D0)
    keys = [(f"https://a.dev{p}", day) for p in ("/", "/a", "/b")]
    got = store.answers(conn, keys)

    assert sorted(got) == [
        "https://a.dev/",
        "https://a.dev/a",
    ]  # the failed one has no answer
    assert got["https://a.dev/a"] == gsc("inspections.json")[REAL]
    assert got["https://a.dev/"]["indexStatusResult"]["verdict"] == "PASS"
    row_ = db(tmp_path, "SELECT property FROM inspection WHERE url='https://a.dev/a'")[0]
    assert row_["property"] == "sc-domain:a.dev"
    conn.close()

    today(1)
    w.forget()
    w.answers.pop("https://a.dev/b")
    sync_json(monkeypatch, capsys)

    conn = store.open_ro(tmp_path / "data")
    tomorrow = str(D0 + datetime.timedelta(days=1))
    assert set(store.answers(conn, [("https://a.dev/b", tomorrow)])) == {
        "https://a.dev/b"
    }
    assert set(store.answers(conn, [("https://a.dev/a", day)])) == {
        "https://a.dev/a"
    }  # kept, not replaced
    conn.close()
