"""The status and issues commands: one screen from the latest snapshot, and its stored findings."""

import datetime
import json
import re

import pytest
from helpers import (
    D0,
    T2,
    T3,
    World,
    conf,
    no_network,
    put_snapshot,
    run_cli,
    status,
    sync_json,
    two_syncs,
)

from indexwatch import config, diagnosis, output, store

pytestmark = pytest.mark.usefixtures("engines_connected")


def test_status_one_screen_from_the_latest_snapshot(
    cfg, monkeypatch, capsys, tmp_path, today
):
    two_syncs(cfg, monkeypatch, capsys, tmp_path, today)
    run_cli(monkeypatch, capsys, "sync")
    no_network(monkeypatch)
    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"]["id"] == 2 and d["unfinished"] is None

    through = str(D0 + datetime.timedelta(days=1 - 3))  # the second sync ran a day later
    assert d["through"] == {"google": through, "bing": through}
    assert d["not_connected"] == []

    (row,) = d["sites"]
    assert (row["host"], row["pages"]) == ("a.dev", 3)
    assert (row["google_indexed"], row["google_looked_up"]) == (2, 3)
    assert (row["bing_known"], row["bing_looked_up"]) == (3, 3)
    assert (row["google_impressions"], row["google_clicks"]) == (10, 2)
    assert (row["bing_impressions"], row["bing_clicks"]) == (5, 1)
    assert d["total"]["pages"] == 3 and d["total"]["google_impressions"] == 10
    assert d["google_not_indexed"] == [
        {"url": "https://a.dev/a", "state": "Crawled - currently not indexed"}
    ]
    assert d["bing_unknown"] == []
    assert row["findings"]["warning"] >= 1

    code, out, _ = run_cli(monkeypatch, capsys, "status")
    lines = out.splitlines()
    assert code == 0
    assert re.match(r"Snapshot 2, .* UTC \((just now|.+ ago)\)$", lines[0])
    assert lines[1] == "traffic data: Google to 2026-11-14, Bing to 2026-11-14"
    assert "not connected" not in lines[0]

    head = next(i for i, x in enumerate(lines) if x.startswith("| site"))
    assert "G indexed" in lines[head] and "B known" in lines[head]  # one-line headers
    assert any(x.startswith("| a.dev") and "2/3" in x for x in lines)
    assert any(x.startswith("| total") for x in lines)
    assert "Pages missing from Google or Bing (1)" in out
    row = next(x for x in lines if x.startswith("| a.dev/a"))
    assert "| crawled " in row and "unknown" not in row


def test_status_with_one_engine_not_connected(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(config, "bing_connected", lambda: False)
    assert sync_json(monkeypatch, capsys)[0] == 0

    no_network(monkeypatch)
    code, d, _ = status(monkeypatch, capsys)
    assert d["not_connected"] == ["bing"] and d["through"]["bing"] is None
    assert d["sites"][0]["bing_known"] == 0 and d["sites"][0]["bing_looked_up"] == 0
    assert d["sites"][0]["bing_impressions"] is None and d["bing_unknown"] == []

    out = run_cli(monkeypatch, capsys, "status")[1]
    lines = out.splitlines()
    assert lines[0].endswith("; Bing not connected")
    assert lines[1] == f"traffic data: Google to {d['through']['google']}, Bing to -"
    assert "Google not connected" not in out


def test_status_says_when_the_newest_snapshot_is_unfinished(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync_json(monkeypatch, capsys)
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-17T08:00:00Z')")
    conn.commit()
    conn.close()

    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"]["id"] == 1 and d["unfinished"] == 2

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert out[0] == (
        "snapshot 2 was interrupted; showing the latest finished one. Run indexwatch sync to continue."
    )
    assert out[1].startswith("Snapshot 1, ")


def test_pages_of_a_host_an_engine_does_not_know_are_not_in_it_not_unchecked(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    ok = {"g_indexed": 1, "b_known": 1}
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {"/": ok, "/late": {"g_indexed": 1, "b_known": None}},
            "b.dev": {"/": {}, "/x": {}, "/y": {}},
        },
        data={
            "a.dev": {"pages": 2, "google": {"known": True}, "bing": {"known": True}},
            "b.dev": {"pages": 3, "google": {"known": False}, "bing": {"known": False}},
        },
    )

    code, d, _ = status(monkeypatch, capsys)
    a, b = d["sites"]
    assert (a["bing_not_in"], a["google_not_in"]) == (0, 0)
    assert (b["bing_not_in"], b["google_not_in"]) == (3, 3)
    assert (d["total"]["bing_not_in"], d["total"]["google_not_in"]) == (3, 3)

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    row_a = next(x for x in out if x.startswith("| a.dev"))
    row_b = next(x for x in out if x.startswith("| b.dev"))
    total = next(x for x in out if x.startswith("| total"))

    assert (
        "1/1+1?" in row_a
    )  # a page of a known host that was not looked up yet is unchecked
    assert row_b.count("no site") == 1 and row_b.count("no property") == 1
    assert "1/1+1? (+3 no site)" in total and "2/2 (+3 no property)" in total
    assert "+4?" not in total and "?" not in row_b


def test_status_with_no_snapshot_at_all(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    no_network(monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys, "status")
    assert code == 0 and out.startswith("no snapshot yet. Run: indexwatch sync")
    code, d, _ = status(monkeypatch, capsys)
    assert code == 0 and d["snapshot"] is None and d["exit"] == 0


def test_status_counts_a_page_missing_from_both_engines_once(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {
                "/g": {
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                    "b_known": 1,
                },
                "/b": {"g_indexed": 1, "b_known": 0},
                "/both": {
                    "g_indexed": 0,
                    "g_state": "Crawled - currently not indexed",
                    "b_known": 0,
                },
            }
        },
    )

    out = run_cli(monkeypatch, capsys, "status")[1]
    assert "Pages missing from Google or Bing (3)" in out


def test_status_cuts_the_missing_table_at_fifteen_rows(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    gone = {
        "g_indexed": 0,
        "g_state": "Discovered - currently not indexed",
        "b_known": 0,
    }

    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {f"/{n:02d}": gone for n in range(20)}
            | {"/ok": {"g_indexed": 1, "b_known": 1}}
        },
    )

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert "Pages missing from Google or Bing (20)" in out
    rows = [x for x in out if x.startswith("| a.dev/")]
    assert len(rows) == 15 and rows[0].startswith("| a.dev/00")
    assert rows[-1].startswith("| a.dev/14")
    assert all("discovered" in x and "unknown" in x for x in rows)
    assert "and 5 more: 5 on a.dev; indexwatch ui lists every page" in out
    assert not any(x.startswith("| a.dev/ok") for x in out)

    code, d, _ = status(monkeypatch, capsys)
    assert len(d["google_not_indexed"]) == len(d["bing_unknown"]) == 20  # JSON is whole


def test_issues_reads_the_stored_findings_without_network(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1}

    put_snapshot(
        tmp_path,
        T2,
        {"a.dev": {"/": page}},
        {"a.dev": [("title-length", "info", "a.dev/old")]},
    )
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/": page}, "b.dev": {"/": page}},
        {
            "a.dev": [("title-length", "warning", "a.dev/x")],
            "b.dev": [
                ("page-status", "error", "b.dev/y"),
                ("lang-missing", "info", "b.dev/z"),
            ],
        },
    )

    no_network(monkeypatch)
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)
    assert code == 1 and d["exit"] == 1
    assert d["snapshot"] == {"id": 2, "started": T3, "finished": T3}

    assert [(x["severity"], x["where"]) for x in d["findings"]] == [
        ("error", "b.dev/y"),
        ("warning", "a.dev/x"),
        ("info", "b.dev/z"),
    ]
    assert d["counts"] == {"error": 1, "warning": 1, "info": 1}
    assert all(
        {"code", "severity", "source", "where", "finding", "action"} <= x.keys()
        for x in d["findings"]
    )

    argv = ("issues", "--site", "https://a.dev/", "--json")
    code, out, _ = run_cli(monkeypatch, capsys, *argv)
    assert code == 0 and [x["where"] for x in json.loads(out)["findings"]] == ["a.dev/x"]

    code, out, err = run_cli(monkeypatch, capsys, "issues", "--site", "x.dev")
    assert code == 2 and "x.dev is not in snapshot 2" in err

    out = run_cli(monkeypatch, capsys, "issues")[1]
    assert out.startswith("findings of snapshot 2, finished 2026-11-16 08:00 UTC")
    assert (
        "\nb.dev ---" in out and "  /y" in out and "/old" not in out
    )  # the host is the heading


@pytest.mark.parametrize("off", ["bing", "google"])
def test_issues_shows_an_engine_that_was_not_connected_as_one_info_line(
    cfg, monkeypatch, capsys, tmp_path, today, off
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(config, f"{off}_connected", lambda: False)
    sync_json(monkeypatch, capsys)

    monkeypatch.setattr(
        config, "bing_connected", lambda: True
    )  # both are connected now, but the stored snapshot keeps its own finding
    monkeypatch.setattr(config, "google_connected", lambda: True)

    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    got = [
        x for x in json.loads(out)["findings"] if x["code"].endswith("-not-connected")
    ]
    assert [(x["code"], x["severity"]) for x in got] == [
        (f"{off}-not-connected", "info")
    ]
    assert code == 0


def test_issues_with_no_snapshot(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 0 and out.startswith("no snapshot yet")
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    d = json.loads(out)
    assert code == 0 and d["snapshot"] is None and d["findings"] == []


def test_status_missing_table_mixes_sites_with_few_missing_pages_first(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    gone = {
        "g_indexed": 0,
        "g_state": "Discovered - currently not indexed",
        "b_known": 0,
    }
    put_snapshot(tmp_path, T3, {f"s{n:02d}.dev": {"/": gone} for n in range(12)})

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert any("Pages missing from Google or Bing (12)" in x for x in out)
    rows = [x for x in out if x.startswith("| s") and "unknown" in x]

    assert [x.split("|")[1].strip() for x in rows] == [
        f"s{n:02d}.dev/" for n in range(12)
    ]
    assert not any(x.startswith("and ") for x in out)  # 12 fit in 15 rows


def test_status_ends_with_no_next_line_old_snapshot_or_fresh(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    put_snapshot(tmp_path, T3, {"a.dev": {"/": {"g_indexed": 1}}})
    old = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert not any(x.startswith("Next:") for x in old)

    now = datetime.datetime.now(datetime.UTC).strftime(store.STAMP)
    put_snapshot(
        tmp_path,
        now,
        {"a.dev": {"/": {"g_indexed": 1}}},
        {"a.dev": [("title-missing", "warning", "a.dev/")]},
    )
    fresh = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert not any(x.startswith("Next:") for x in fresh)


def test_a_google_state_has_a_short_name_and_a_new_one_stays_as_google_wrote_it():
    assert diagnosis.short_state("Crawled - currently not indexed") == "crawled"
    assert diagnosis.short_state("URL is unknown to Google") == "unknown"
    assert (
        diagnosis.short_state("A state Google adds next year")
        == "A state Google adds next year"
    )
    assert set(diagnosis.SHORT_STATES) == set(
        diagnosis.GOOGLE_STATES
    )  # every known state has one


def test_status_missing_table_lists_the_smallest_site_first_and_names_where_the_rest_hides(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    gone = {
        "g_indexed": 0,
        "g_state": "Discovered - currently not indexed",
        "b_known": 0,
    }
    put_snapshot(
        tmp_path,
        T3,
        {
            "a.dev": {f"/{n:02d}": gone for n in range(20)},
            "b.dev": {f"/{n:02d}": gone for n in range(2)},
        },
    )

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    rows = [
        x.split("|")[1].strip() for x in out if x.startswith("| ") and "unknown" in x
    ]
    assert (
        rows[:2] == ["b.dev/00", "b.dev/01"]
        and rows[2] == "a.dev/00"
        and len(rows) == 15
    )
    assert "and 7 more: 7 on a.dev; indexwatch ui lists every page" in out


def test_status_names_at_most_three_sites_among_the_hidden_rows(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    gone = {
        "g_indexed": 0,
        "g_state": "Discovered - currently not indexed",
        "b_known": 0,
    }
    put_snapshot(
        tmp_path,
        T3,
        {f"s{n:02d}.dev": {f"/{m}": gone for m in range(3)} for n in range(10)},
    )

    out = run_cli(monkeypatch, capsys, "status")[1].splitlines()
    assert (
        "and 15 more: 3 on s05.dev, 3 on s06.dev, 3 on s07.dev, …; indexwatch ui lists every page"
        in out
    )


def test_status_counts_only_the_findings_no_root_cause_explains(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snap = put_snapshot(tmp_path, T3, {"a.dev": {"/x": {}, "/y": {}}})
    conn = store.open_db(tmp_path / "data")
    try:
        store.replace_findings(
            conn,
            snap,
            "a.dev",
            output.absorb(
                [
                    output.fnd(
                        "app-shell",
                        "warning",
                        "Page",
                        "a.dev/set",
                        "t",
                        "a",
                        members=["a.dev/x"],
                    ),
                    output.fnd("title-length", "warning", "Page", "a.dev/x", "t", "a"),
                    output.fnd("title-length", "warning", "Page", "a.dev/y", "t", "a"),
                ]
            ),
        )
        conn.commit()
    finally:
        conn.close()

    d = status(monkeypatch, capsys)[1]
    assert d["sites"][0]["findings"] == {"error": 0, "warning": 2, "info": 0}
    assert d["total"]["findings"]["warning"] == 2
