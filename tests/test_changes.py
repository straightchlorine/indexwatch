"""The change engine: what `changes` and the change part of `sync` report between two snapshots.

Shared fixtures come from conftest.py; plain helpers from helpers.py."""

import re

import pytest
from helpers import (
    T1,
    T2,
    T3,
    World,
    changes,
    conf,
    finding,
    put_snapshot,
    run_cli,
    sync_json,
    traffic_pages,
)

from indexwatch import audit, output, snapshots, store

pytestmark = pytest.mark.usefixtures("engines_connected")


def page(status=200, title="T", canonical="https://a.dev/a"):
    return {
        "a_checked": "2026-11-10",
        "status": status,
        "title": title,
        "canonical": canonical,
        "g_indexed": None,
        "g_state": None,
        "b_known": None,
    }


def owned_by_other_host(tmp_path, first, second):
    """Two snapshots of a.dev and b.dev where the one URL https://a.dev/p moves from a.dev's sitemap to b.dev's.
    first and second are the page columns of the URL in each."""
    conn = store.open_db(tmp_path / "data")
    url = "https://a.dev/p"
    for finished, owner, cols in ((T1, "a.dev", first), (T2, "b.dev", second)):
        snap = conn.execute(
            "INSERT INTO snapshot(started, finished) VALUES (?, ?)", (finished, finished)
        ).lastrowid
        for host in ("a.dev", "b.dev"):
            store.put_site(conn, snap, host, {"pages": 0})
            store.set_pages(conn, snap, host, {url: None} if host == owner else {})
        store.update_page(conn, snap, url, **cols)

    conn.commit()
    conn.close()


def test_a_page_that_moves_to_another_host_is_still_one_page(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    owned_by_other_host(
        tmp_path,
        {"g_indexed": 1, "g_state": "Submitted and indexed"},
        {"g_indexed": 0, "g_state": "Excluded"},
    )

    code, d, _ = changes(monkeypatch, capsys)
    assert code == 1 and d["worse"] is True
    assert d["counts"]["google_lost"] == 1
    assert d["counts"]["pages_added"] == d["counts"]["pages_removed"] == 0
    (site,) = [s for s in d["sites"] if s["count"]]
    assert site["host"] == "b.dev"
    assert site["google_lost"] == [{"url": "https://a.dev/p", "state": "Excluded"}]


def test_a_page_that_only_moves_to_another_host_is_no_change(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    same = {"g_indexed": 1, "g_state": "Submitted and indexed"}
    owned_by_other_host(tmp_path, same, same)
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["counts"]["total"] == 0


def test_a_page_that_turns_404_is_one_change():
    d = snapshots.diff_pages(
        {"https://a.dev/a": page()},
        {"https://a.dev/a": page(404, None, None)},
    )
    assert d["status_changed"] == [{"url": "https://a.dev/a", "old": 200, "new": 404}]
    assert d["title_changed"] == d["canonical_changed"] == []


def test_title_and_canonical_of_a_page_that_answers_200_still_count():
    d = snapshots.diff_pages(
        {"https://a.dev/a": page()},
        {"https://a.dev/a": page(200, "New", "https://a.dev/b")},
    )
    assert len(d["title_changed"]) == len(d["canonical_changed"]) == 1
    assert d["status_changed"] == []


def test_a_missing_google_state_is_never_printed_as_none(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path, T1, {"a.dev": {"/lost": {"g_indexed": 1, "g_state": "Indexed"}}}
    )

    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/lost": {"g_indexed": 0, "g_state": None},
                "/new": {"g_indexed": 0, "g_state": None},
            }
        },
    )

    _, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert "None" not in out and out.count("no reason given") == 2

    _, out, _ = run_cli(monkeypatch, capsys, "status")
    assert "None" not in out and "no reason given" in out


def test_the_site_less_findings_have_a_site_entry_only_when_there_are_some(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T1, {"a.dev": {"/": {}}})
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {}}})

    _, d, _ = changes(monkeypatch, capsys)
    assert [s["host"] for s in d["sites"]] == ["a.dev"]

    conn = store.open_db(tmp_path / "data")
    store.replace_findings(
        conn,
        2,
        "",
        [output.fnd("list-stale", "warning", "List", "/x/list.txt", "1 line", "act")],
    )
    conn.commit()
    conn.close()

    _, d, _ = changes(monkeypatch, capsys)
    assert [s["host"] for s in d["sites"]] == ["a.dev", ""]
    assert d["sites"][1]["count"] == 1


def test_days_are_elapsed_days_not_calendar_dates(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, "2026-11-14T23:30:00Z", {"a.dev": {"/": {}}})
    put_snapshot(tmp_path, "2026-11-15T00:10:00Z", {"a.dev": {"/": {}}})

    code, d, _ = changes(monkeypatch, capsys)
    assert d["days"] == 0

    _, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert "less than a day apart" in out


def test_the_finding_reported_as_resolved_is_the_one_that_went_away():
    a, b, c = (finding("bing-crawl-issue", "a.dev", "error", t) for t in "ABC")
    d = snapshots.diff_findings([a, b, c], [b, c])
    assert d["findings_resolved"] == [a] and d["findings_appeared"] == []
    d = snapshots.diff_findings([b, c], [a, b, c])
    assert d["findings_appeared"] == [a] and d["findings_resolved"] == []


def test_a_changed_counter_in_the_text_is_still_no_difference_among_many():
    a, b = (finding("icon-broken", "a.dev", text=t) for t in ("same", "1 of 3"))
    new = finding("icon-broken", "a.dev", text="2 of 3")
    assert snapshots.diff_findings([a, b], [a, new]) == {
        "findings_appeared": [],
        "findings_resolved": [],
    }


def duplicates(n, title="Same", host="a.dev"):
    return {
        f"https://{host}/p{i}": {"canonical": None, "title": title, "description": ""}
        for i in range(n)
    }


def test_a_duplicate_group_that_changes_size_stays_the_same_finding():
    old = audit.cross_findings(duplicates(4))
    new = audit.cross_findings(duplicates(3))

    assert old[0]["where"] == new[0]["where"]
    assert old[0]["finding"] != new[0]["finding"]
    d = snapshots.diff_findings(old, new)
    assert d == {"findings_appeared": [], "findings_resolved": []}
    assert not snapshots.is_worse(
        {"google_lost": 0, "bing_lost": 0, "status_changed": [], **d}
    )


def test_two_duplicate_groups_on_one_host_stay_apart():
    both = {
        **duplicates(2, "One"),
        **{f"{u}x": p for u, p in duplicates(2, "Two").items()},
    }
    one = duplicates(2, "One")

    d = snapshots.diff_findings(audit.cross_findings(both), audit.cross_findings(one))
    assert [x["where"] for x in d["findings_resolved"]] == ["a.dev: Two"]

    d = snapshots.diff_findings(
        audit.cross_findings(both), audit.cross_findings(duplicates(2, "Two"))
    )
    assert [x["where"] for x in d["findings_resolved"]] == ["a.dev: One"]


def test_the_suggested_action_names_the_command_by_its_current_name(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T1, {"a.dev": {"/": {}}})

    conn = store.open_db(tmp_path / "data")
    store.replace_findings(
        conn,
        1,
        "a.dev",
        [
            output.fnd(
                "bing-sitemap-status",
                "error",
                "Bing",
                "a.dev/sitemap.xml",
                "sitemap status Failed",
                "fix the sitemap or run searchvis bing submit --apply",
            )
        ],
    )
    conn.commit()
    conn.close()

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    assert "searchvis" not in out and "indexwatch bing submit --apply" in out


def test_changes_reports_every_kind_once(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "Submitted and indexed", "b_known": 1}
    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/gone": ix,
                "/lost": ix,
                "/gain": {**ix, "g_indexed": 0, "g_state": "Discovered"},
                "/state": {"g_indexed": 0, "g_state": "Discovered"},
                "/bl": ix,
                "/bg": {"b_known": 0},
                "/st": {"status": 200, "title": "Same", "a_checked": "2026-11-10"},
                "/ti": {
                    "title": "Old title",
                    "canonical": "https://a.dev/ti",
                    "a_checked": "2026-11-10",
                },
                "/same": ix,
            },
            "b.dev": {"/": ix},
        },
        {
            "a.dev": [
                ("title-length", "warning", "a.dev/same"),
                ("canonical-missing", "info", "a.dev/ti"),
            ]
        },
    )

    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/lost": {
                    **ix,
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                },
                "/gain": ix,
                "/state": {"g_indexed": 0, "g_state": "Crawled - currently not indexed"},
                "/bl": {**ix, "b_known": 0},
                "/bg": {"b_known": 1},
                "/st": {"status": 404, "title": "Same", "a_checked": "2026-11-16"},
                "/ti": {
                    "title": "New title",
                    "canonical": "https://a.dev/other",
                    "a_checked": "2026-11-16",
                },
                "/same": ix,
                "/new": {
                    "g_indexed": 0,
                    "g_state": "URL is unknown to Google",
                    "b_known": 0,
                },
            },
            "b.dev": {"/": ix},
        },
        {
            "a.dev": [
                (
                    "title-length",
                    "warning",
                    "a.dev/same",
                ),  # same code + place, other text
                ("page-status", "error", "a.dev/st"),
            ]
        },
    )

    code, d, _ = changes(monkeypatch, capsys)
    assert code == 1 and d["exit"] == 1 and d["worse"] is True
    assert (d["from"], d["to"]) == (
        {"id": 1, "finished": T2},
        {"id": 2, "finished": T3},
    )
    assert d["days"] == 6 and d["note"] is None
    assert [s["host"] for s in d["sites"]] == ["a.dev", "b.dev"]

    a = d["sites"][0]
    assert a["pages_added"] == [
        {
            "url": "https://a.dev/new",
            "google_indexed": 0,
            "google_state": "URL is unknown to Google",
            "bing_known": 0,
            "findings": [],
        }
    ]
    assert a["pages_removed"] == [{"url": "https://a.dev/gone", "findings": []}]

    assert a["google_gained"] == [
        {"url": "https://a.dev/gain", "state": "Submitted and indexed"}
    ]
    assert a["google_lost"] == [
        {"url": "https://a.dev/lost", "state": "Crawled - currently not indexed"}
    ]
    assert a["google_state_changed"] == [
        {
            "url": "https://a.dev/state",
            "old": "Discovered",
            "new": "Crawled - currently not indexed",
        }
    ]

    assert a["bing_gained"] == [{"url": "https://a.dev/bg"}]
    assert a["bing_lost"] == [{"url": "https://a.dev/bl"}]

    assert a["status_changed"] == [{"url": "https://a.dev/st", "old": 200, "new": 404}]
    assert a["title_changed"] == [
        {"url": "https://a.dev/ti", "old": "Old title", "new": "New title"}
    ]
    assert a["canonical_changed"] == [
        {
            "url": "https://a.dev/ti",
            "old": "https://a.dev/ti",
            "new": "https://a.dev/other",
        }
    ]

    assert [(f["code"], f["where"]) for f in a["findings_appeared"]] == [
        ("page-status", "a.dev/st")
    ]
    assert [(f["code"], f["where"]) for f in a["findings_resolved"]] == [
        ("canonical-missing", "a.dev/ti")
    ]

    assert a["count"] == 12 and d["sites"][1]["count"] == 0
    assert d["counts"]["total"] == 12 and d["counts"]["sites"] == 1
    assert d["counts"]["google_lost"] == 1 and d["new_sites"] == d["gone_sites"] == []
    assert set(a["traffic"]) == {"google", "bing"}
    assert set(a["traffic"]["google"]) == {"impressions", "clicks"}


def test_changes_text_is_short_and_worst_news_first(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "Submitted and indexed", "b_known": 1}

    def t(i, c):
        return {"g_impressions": i, "g_clicks": c, "b_impressions": 5, "b_clicks": 1}

    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/gain": {**ix, "g_indexed": 0, **t(10, 2)},
                "/lost": ix,
                "/old": ix,
            },
            "b.dev": {"/": ix},
        },
    )

    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/gain": {**ix, **t(14, 3)},
                "/lost": {
                    **ix,
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                },
            },
            "b.dev": {"/": ix},
        },
        {"a.dev": [("page-status", "error", "a.dev/lost")]},
    )

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    lines = out.splitlines()
    assert code == 1
    assert lines[0] == (
        "changes from 2026-11-10 08:00 to 2026-11-16 08:00 UTC (6 days apart): 4 changes"
    )

    body = [x.strip() for x in lines[2:]]
    assert body[0].startswith("a.dev --")
    kinds = [x.split("  ")[0] for x in body[1:4]]
    assert kinds == ["Google lost", "removed", "new finding"]  # bad news first
    assert body[4].startswith("Google gained")
    assert not any(x.startswith("Next:") for x in body)
    assert (
        body[-1]
        == "traffic       Google impressions 10 -> 14 (+4), clicks 2 -> 3 (+1)"  # Bing did not move
    )
    assert "b.dev" not in out  # a site without changes is left out


def test_changes_nothing_changed_is_one_line_and_exit_0(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1, "g_state": "ok", "title": "T", "status": 200}
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/")]},
    )

    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/")]},
    )

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0
    assert out.splitlines() == [
        "changes from 2026-11-10 08:00 to 2026-11-16 08:00 UTC (6 days apart): nothing changed",
    ]


def test_a_value_missing_on_one_side_is_not_a_change(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T2,
        {
            "a.dev": {
                "/a": {},  # nothing known yet
                "/b": {
                    "status": 200,
                    "title": "T",
                    "canonical": "c",
                    "g_indexed": 1,
                    "g_state": "s",
                    "b_known": 1,
                },
            }
        },
    )

    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/a": {
                    "g_indexed": 0,
                    "g_state": "x",
                    "b_known": 0,
                    "status": 500,
                    "title": "N",
                    "canonical": "d",
                },
                "/b": {},  # the lookups failed or the engine is not connected
            }
        },
    )

    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["counts"]["total"] == 0 and d["worse"] is False


def test_a_new_page_is_added_once_and_not_gained_and_a_removed_one_once(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/old": {"g_indexed": 1, "b_known": 1}}})
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/new": {
                    "g_indexed": 1,
                    "g_state": "Submitted and indexed",
                    "b_known": 1,
                }
            }
        },
    )

    code, d, _ = changes(monkeypatch, capsys)
    a = d["sites"][0]
    assert code == 0 and d["counts"]["total"] == 2

    assert (
        a["pages_added"][0]["google_indexed"] == 1
        and a["pages_added"][0]["bing_known"] == 1
    )
    assert (
        a["google_gained"]
        == a["bing_gained"]
        == a["google_lost"]
        == a["bing_lost"]
        == []
    )
    assert a["pages_removed"] == [{"url": "https://a.dev/old", "findings": []}]


@pytest.mark.parametrize(
    "old, new, finding, code",
    [
        ({"g_indexed": 1}, {"g_indexed": 0}, None, 1),
        ({"b_known": 1}, {"b_known": 0}, None, 1),
        ({"status": 200}, {"status": 500}, None, 1),
        ({"status": 301}, {"status": 200}, None, 0),
        ({"status": 404}, {"status": 410}, None, 0),
        ({"g_indexed": 0}, {"g_indexed": 1}, None, 0),
        ({}, {}, ("title-length", "warning"), 1),
        ({}, {}, ("page-status", "error"), 1),
        ({}, {}, ("canonical-missing", "info"), 0),
        ({"title": "a"}, {"title": "b"}, None, 0),
    ],
)
def test_changes_exit_1_only_when_something_got_worse(
    cfg, monkeypatch, capsys, tmp_path, old, new, finding, code
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T2, {"a.dev": {"/": {**old, "a_checked": "2026-11-10"}}})

    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": {**new, "a_checked": "2026-11-16"}}},
        {"a.dev": [(finding[0], finding[1], "a.dev/")]} if finding else None,
    )

    got, d, _ = changes(monkeypatch, capsys)
    assert got == code and d["exit"] == code and d["worse"] is bool(code)


def test_changes_since_a_number_of_days_or_a_date(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    for t, title in ((T1, "one"), (T2, "two"), (T3, "three")):
        put_snapshot(
            tmp_path, t, {"a.dev": {"/": {"title": title, "a_checked": t[:10]}}}
        )

    def base(*argv):
        code, d, _ = changes(monkeypatch, capsys, *argv)
        return (
            code,
            d["from"]["id"],
            d["to"]["id"],
            d["note"],
            d["sites"][0]["title_changed"][0]["old"],
        )

    assert base() == (0, 2, 3, None, "two")
    assert base("--since", "7")[1:3] == (1, 3)  # the 10th is only 6 days older
    assert base("--since", "6")[1:3] == (2, 3)
    assert base("--since", "5")[1:3] == (2, 3)
    assert base("--since", "2026-11-05")[1:3] == (1, 3)
    assert base("--since", "2026-11-10")[1:3] == (2, 3)  # finished on that day
    assert base("--since", "2026-11-09")[1:3] == (1, 3)

    # none that old: the oldest one, and it says so
    code, d, _ = changes(monkeypatch, capsys, "--since", "30")
    assert d["from"]["id"] == 1 and "oldest" in d["note"]
    code, d, _ = changes(monkeypatch, capsys, "--since", "2026-10-01")
    assert d["from"]["id"] == 1 and "oldest" in d["note"]

    out = run_cli(monkeypatch, capsys, "changes", "--since", "30")[1]
    assert out.splitlines()[0] == (
        "no snapshot is 30 days older than the latest; compared with the oldest, snapshot 1"
    )
    code, out, err = run_cli(monkeypatch, capsys, "changes", "--since", "soon")
    assert code == 2 and "number of days or a date" in err


def test_changes_with_one_snapshot_or_none_has_nothing_to_compare(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0 and "no snapshot yet" in out
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["to"] is None and d["from"] is None and d["sites"] == []

    put_snapshot(tmp_path, T3, {"a.dev": {"/": {}}})
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 0 and "nothing to compare with yet" in out
    code, d, _ = changes(monkeypatch, capsys)
    assert code == 0 and d["from"] is None and d["to"] == {"id": 1, "finished": T3}
    assert d["worse"] is False and d["counts"]["total"] == 0


def test_findings_are_matched_with_multiplicity_and_severity():
    a, b = (
        finding("icon-broken", "a.dev", text="1 of 2"),
        finding("icon-broken", "a.dev"),
    )

    d = snapshots.diff_findings([a, b], [b])
    assert (len(d["findings_resolved"]), d["findings_appeared"]) == (1, [])
    d = snapshots.diff_findings([b], [a, b])
    assert (d["findings_resolved"], len(d["findings_appeared"])) == ([], 1)

    d = snapshots.diff_findings([b], [finding("icon-broken", "a.dev", "error")])
    assert [x["severity"] for x in d["findings_resolved"]] == ["warning"]
    assert [x["severity"] for x in d["findings_appeared"]] == ["error"]

    d = snapshots.diff_findings([a], [finding("icon-broken", "a.dev", text="other 99")])
    assert d == {
        "findings_appeared": [],
        "findings_resolved": [],
    }  # the text never matters


def test_a_removed_canonical_or_title_is_a_change_when_both_were_audited(
    cfg, monkeypatch, capsys, tmp_path
):
    """No canonical tag is a value; a page never audited is still not compared."""
    conf(cfg, tmp_path)
    old = {
        "status": 200,
        "title": "T",
        "canonical": "https://a.dev/x",
        "a_checked": "2026-11-10",
    }

    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/x": old, "/n": {"title": "T"}, "/up": {**old, "canonical": None}}},
    )

    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/x": {
                    **old,
                    "canonical": None,
                    "title": None,
                    "a_checked": "2026-11-16",
                },
                "/n": {"title": None},
                "/up": {**old, "a_checked": "2026-11-16"},
            }
        },
    )

    code, d, _ = changes(monkeypatch, capsys)
    s = d["sites"][0]
    assert [(e["url"], e["new"]) for e in s["canonical_changed"]] == [
        ("https://a.dev/up", "https://a.dev/x"),
        ("https://a.dev/x", None),
    ]
    assert [e["url"] for e in s["title_changed"]] == ["https://a.dev/x"]


def test_changes_prints_a_site_traffic_line_exactly_when_traffic_differs(
    cfg, monkeypatch, capsys, tmp_path
):
    """All four kinds of site, and the human text."""
    conf(cfg, tmp_path)
    ix = {"g_indexed": 1, "g_state": "ok"}
    put_snapshot(
        tmp_path,
        T2,
        {
            "both.dev": {"/": {**ix, "g_impressions": 10, "g_clicks": 1}, "/gone": ix},
            "only.dev": {"/": {"g_impressions": 5, "g_clicks": 0}},
            "pages.dev": {"/": {**ix, "g_impressions": 3, "g_clicks": 0}, "/gone": ix},
            "quiet.dev": {"/": {"g_impressions": 1, "g_clicks": 1}},
        },
    )

    put_snapshot(
        tmp_path,
        T3,
        {
            "both.dev": {"/": {**ix, "g_impressions": 14, "g_clicks": 1}},
            "only.dev": {"/": {"g_impressions": 9, "g_clicks": 0}},
            "pages.dev": {"/": {**ix, "g_impressions": 3, "g_clicks": 0}},
            "quiet.dev": {"/": {"g_impressions": 1, "g_clicks": 1}},
            "new.dev": {"/": {**ix}},
        },
    )

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    lines = [re.sub(r"^(\S+) -{3,}$", r"\1", x.strip()) for x in out.splitlines()]
    assert lines[0].endswith("2 changes on 2 sites")

    blocks = {}
    for x in lines[1:]:
        if x and not x.startswith("new in the later"):
            blocks.setdefault(x if "  " not in x else list(blocks)[-1], []).append(x)

    assert list(blocks) == ["both.dev", "only.dev", "pages.dev"]
    assert any(
        x.startswith("traffic") and "impressions 10 -> 14 (+4)" in x
        for x in blocks["both.dev"]
    )
    assert [x.split("  ")[0] for x in blocks["only.dev"][1:]] == ["traffic"]
    assert not any(x.startswith("traffic") for x in blocks["pages.dev"])
    assert "quiet.dev" not in out
    assert (
        lines[-1]
        == "new in the later snapshot: new.dev (only their errors are compared)"
    )


def test_changes_header_when_only_traffic_moved(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    old, new = traffic_pages((5, 0), (9, 0))
    put_snapshot(tmp_path, T2, {"a.dev": old})
    put_snapshot(tmp_path, T3, {"a.dev": new})

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert (
        code == 0 and "no page or finding changes, only traffic" in out.splitlines()[0]
    )
    assert "Google impressions 5 -> 9 (+4)" in out


def test_since_is_checked_before_the_history_is(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)

    for argv in (("--since", "garbage"), ("--since", "2026-13-45"), ("--since", "-3")):
        assert run_cli(monkeypatch, capsys, "changes", *argv)[0] == 2

    put_snapshot(tmp_path, T2, {"a.dev": {"/": {}}})
    code, _, err = run_cli(monkeypatch, capsys, "changes", "--since", "garbage")
    assert code == 2 and "--since takes" in err
    assert run_cli(monkeypatch, capsys, "changes", "--since", "7")[0] == 0


# ---------------------------------------------------------------- a site that is new to the comparison
def snapshots_with_a_new_site(tmp_path, new_findings):
    """a.dev alone in the first snapshot, a.dev and b.dev in the second; b.dev has these findings."""
    put_snapshot(tmp_path, T1, {"a.dev": {"/": {}}})
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/": {}}, "b.dev": {"/": {}, "/x": {}}},
        findings={"b.dev": new_findings},
    )


def test_the_errors_of_a_new_site_count_as_appeared_and_make_the_change_worse(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snapshots_with_a_new_site(
        tmp_path,
        [
            ("sitemap-missing", "error", "b.dev/s.xml"),
            ("title-length", "warning", "b.dev/x"),
            ("og-image-missing", "info", "b.dev/"),
        ],
    )

    code, d, _ = changes(monkeypatch, capsys)
    [site] = [s for s in d["sites"] if s["count"]]

    assert code == 1 and d["worse"] is True
    assert d["new_sites"] == ["b.dev"] and site["host"] == "b.dev"
    assert [(f["code"], f["severity"]) for f in site["findings_appeared"]] == [
        ("sitemap-missing", "error")
    ]  # the warning and the note of a new site are not news
    assert site["pages_added"] == [] and site["count"] == 1
    assert d["counts"]["findings_appeared"] == 1 and d["counts"]["sites"] == 1

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert (
        code == 1 and "ERR  no sitemap in robots.txt and no /sitemap.xml  /s.xml" in out
    )
    assert "new in the later snapshot: b.dev (only their errors are compared)" in out


def test_a_new_site_with_only_warnings_is_no_change(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    snapshots_with_a_new_site(tmp_path, [("title-length", "warning", "b.dev/x")])

    code, d, _ = changes(monkeypatch, capsys)

    assert code == 0 and d["worse"] is False and d["counts"]["total"] == 0
    assert d["new_sites"] == ["b.dev"]


def test_the_first_snapshot_ever_has_nothing_to_compare_whatever_it_finds(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T1,
        {"a.dev": {"/": {}}},
        findings={"a.dev": [("sitemap-missing", "error", "a.dev/s.xml")]},
    )

    code, d, _ = changes(monkeypatch, capsys)

    assert code == 0 and d["from"] is None and d["worse"] is False


def test_a_new_site_with_an_error_makes_sync_exit_1(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    assert sync_json(monkeypatch, capsys)[0] == 0

    today(1)
    w.hosts.append("b.dev")
    w.bing_sites.append("b.dev")
    w.paths["b.dev"] = ["/", "/gone"]
    w.rebuild()
    del w.table["https://b.dev/gone"]  # a sitemap URL that answers 404: an error

    code, doc, _ = sync_json(monkeypatch, capsys)

    assert doc["changes"]["new_sites"] == ["b.dev"]
    assert code == 1 and doc["changes"]["worse"] is True
    assert [
        f["code"] for s in doc["changes"]["sites"] for f in s["findings_appeared"]
    ] == ["page-status"]


def test_the_findings_of_a_swapped_page_are_listed_on_its_line_and_are_no_news(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/old": {"g_indexed": 1}, "/stay": {"g_indexed": 1}}},
        {"a.dev": [("title-length", "warning", "a.dev/old")]},
    )
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/new": {"g_indexed": 0, "g_state": "Crawled - currently not indexed"},
                "/stay": {"g_indexed": 1},
            }
        },
        {
            "a.dev": [
                ("title-length", "warning", "a.dev/new"),
                ("page-status", "error", "a.dev/new"),
            ]
        },
    )

    code, d, _ = changes(monkeypatch, capsys)
    [site] = d["sites"]
    assert code == 0 and d["worse"] is False
    assert site["findings_appeared"] == site["findings_resolved"] == []
    assert d["counts"]["total"] == site["count"] == 2

    [new] = site["pages_added"]
    assert sorted((f["code"], f["severity"]) for f in new["findings"]) == [
        ("page-status", "error"),
        ("title-length", "warning"),
    ]
    [old] = site["pages_removed"]
    assert [f["code"] for f in old["findings"]] == ["title-length"]

    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    lines = [x.strip() for x in out.splitlines()]
    assert "2 changes" in lines[0]
    assert any(
        x.startswith("added")
        and "/new" in x
        and "not indexed (crawled)" in x
        and x.endswith("(2 findings)")
        for x in lines
    )
    assert any(
        x.startswith("removed")
        and "/old" in x
        and "(WARN: title outside 50-60 characters)" in x
        for x in lines
    )
    assert not any(x.startswith(("new finding", "resolved")) for x in lines)


def test_a_finding_of_a_page_that_stays_still_counts(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    pages = {"a.dev": {"/stay": {"g_indexed": 1}}}
    put_snapshot(tmp_path, T2, pages)
    put_snapshot(
        tmp_path, T3, pages, {"a.dev": [("title-length", "warning", "a.dev/stay")]}
    )

    code, d, _ = changes(monkeypatch, capsys)
    assert code == 1 and d["sites"][0]["findings_appeared"][0]["where"] == "a.dev/stay"


def test_an_encoded_percent_in_a_place_is_decoded_once():
    page = {"url": "https://a.dev/p%2541", "findings": []}
    found = {"where": "a.dev/p%2541", "code": "title-length", "severity": "warning"}

    assert snapshots.change_text("pages_removed", page, "a.dev").endswith("/p%41")
    assert snapshots.change_text("pages_removed", page).endswith("/p%41")
    assert snapshots.change_text("findings_appeared", found, "a.dev").endswith("/p%41")
