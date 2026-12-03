"""Tests of sync: the run itself, the history database (schema checks, read-only opens, the finding copy) and the one-sync-at-a-time
lock, with what `sync`, `status` and `doctor` make of them."""

import datetime
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
import types
from pathlib import Path

import pytest
from helpers import (
    D0,
    HTMLH,
    KEY,
    PAGE_COLS,
    REAL_GSC,
    THROTTLE,
    V1_SCHEMA,
    FakeResp,
    GErr,
    World,
    bing_4xx,
    codes_of,
    conf,
    db,
    fake_google_libs,
    finding_keys,
    good_page,
    google_places,
    indexed,
    msd,
    no_description,
    no_network,
    not_indexed,
    page_table,
    pages_of,
    run_cli,
    serve,
    status,
    sync_json,
    two_syncs,
)

from indexwatch import audit, bing_api, config, google_api, output, store, sync, web

pytestmark = pytest.mark.usefixtures("engines_connected")

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder modes")


def make_history(folder):
    """A history.db at `folder` that holds a snapshot, as a closed database file."""
    conn = store.open_db(folder)
    conn.execute("INSERT INTO snapshot(started, finished) VALUES ('t', 't')")
    conn.commit()
    conn.close()
    return folder / "history.db"


# ---------------------------------------------------------------- the sync lock
def test_the_sync_lock_is_held_by_one_process_until_it_is_closed(tmp_path):
    first = store.lock_sync(tmp_path / "data")
    assert first is not None
    assert store.lock_sync(tmp_path / "data") is None
    assert store.sync_running(tmp_path / "data") is True

    first.close()
    assert store.sync_running(tmp_path / "data") is False
    again = store.lock_sync(tmp_path / "data")
    assert again is not None
    again.close()
    assert (tmp_path / "data" / "sync.lock").stat().st_mode & 0o777 == 0o600


def test_sync_running_creates_nothing(tmp_path):
    assert store.sync_running(tmp_path / "data") is False
    assert not (tmp_path / "data").exists()


def test_a_second_sync_stops_before_it_reads_anything(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    no_network(monkeypatch)
    held = store.lock_sync(tmp_path / "data")
    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    held.close()

    doc = json.loads(out)
    assert code == 2 and doc["command"] == "sync" and doc["exit"] == 2
    assert "another sync or import is running" in err
    assert not (tmp_path / "data" / "history.db").exists()


def test_a_sync_gives_the_lock_back_when_it_ends(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    assert sync_json(monkeypatch, capsys)[0] == 0
    assert store.sync_running(tmp_path / "data") is False
    sync_json(monkeypatch, capsys)  # a second run is not refused


def test_a_sync_that_dies_does_not_leave_the_lock_behind(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)

    def boom(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(sync, "run_sync", boom)
    assert sync_json(monkeypatch, capsys)[0] == 130
    assert store.sync_running(tmp_path / "data") is False


def unfinished_second_snapshot(tmp_path):
    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-17T08:00:00Z')")
    conn.commit()
    conn.close()


def test_status_says_a_sync_is_running_instead_of_interrupted(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync_json(monkeypatch, capsys)
    unfinished_second_snapshot(tmp_path)
    held = store.lock_sync(tmp_path / "data")

    code, d, _ = status(monkeypatch, capsys)
    first = run_cli(monkeypatch, capsys, "status")[1].splitlines()[0]
    held.close()

    assert code == 0 and d["unfinished"] == 2 and d["sync_running"] is True
    assert first == (
        "snapshot 2 is being taken by a running sync; showing the latest finished one."
    )

    d = status(monkeypatch, capsys)[1]
    assert d["unfinished"] == 2 and d["sync_running"] is False


# ---------------------------------------------------------------- the sitemap page count
def sitemap_site(monkeypatch, cfg, tmp_path, pages, sitemaps):
    """A site a.dev whose robots.txt names the given sitemaps ({name: [paths]}) and config says `pages`."""
    conf(cfg, tmp_path, f'[sites."a.dev"]\npages = {pages}\n')
    w = World(monkeypatch)

    w.table["https://a.dev/robots.txt"] = "".join(
        f"Sitemap: https://a.dev/{name}\n" for name in sitemaps
    ).encode()

    for name, paths in sitemaps.items():
        w.table[f"https://a.dev/{name}"] = (
            "<urlset>"
            + "".join(f"<url><loc>https://a.dev{p}</loc></url>" for p in paths)
            + "</urlset>"
        ).encode()

    for p in {p for paths in sitemaps.values() for p in paths}:
        url = f"https://a.dev{p}"
        w.table[url] = (200, good_page(url), HTMLH)


def mismatches(tmp_path):
    return [
        r["finding"]
        for r in db(
            tmp_path, "SELECT finding FROM finding WHERE code='config-pages-mismatch'"
        )
    ]


def test_pages_in_config_is_compared_with_the_distinct_pages(
    cfg, monkeypatch, capsys, tmp_path, today
):
    sitemap_site(
        monkeypatch,
        cfg,
        tmp_path,
        3,
        {"s1.xml": ["/", "/x"], "s2.xml": ["/x", "/y"]},
    )

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["sites"][0]["pages"] == 3
    assert mismatches(tmp_path) == []


def test_a_page_listed_twice_does_not_hide_a_pages_mismatch(
    cfg, monkeypatch, capsys, tmp_path, today
):
    sitemap_site(
        monkeypatch, cfg, tmp_path, 3, {"s1.xml": ["/", "/x"], "s2.xml": ["/x"]}
    )
    assert sync_json(monkeypatch, capsys)[1]["sites"][0]["pages"] == 2
    assert mismatches(tmp_path) == ["sitemap lists 2 pages, config expects 3"]


# ---------------------------------------------------------------- set_pages
def test_set_pages_copies_the_values_of_a_page_and_leaves_its_findings_to_sync(tmp_path):
    conn = store.open_db(tmp_path)
    urls = {f"https://a.dev/p{n}": None for n in range(40)}
    snap, _ = store.open_snapshot(conn, "2026-11-10T08:00:00Z")
    store.set_pages(conn, snap, "a.dev", urls)

    for u in urls:
        store.update_page(conn, snap, u, g_indexed=0, g_checked="2026-11-10")

    store.replace_findings(
        conn,
        snap,
        "a.dev",
        [output.fnd("google-not-indexed", "warning", "Google", "a.dev/p3", "s", "a")],
    )

    store.finish_snapshot(conn, snap, "2026-11-10T09:00:00Z")
    snap2, _ = store.open_snapshot(conn, "2026-11-11T08:00:00Z")

    reads = []
    conn.set_trace_callback(
        lambda sql: reads.append(sql) if "FROM finding" in sql else None
    )
    store.set_pages(conn, snap2, "a.dev", urls)
    conn.set_trace_callback(None)

    assert reads == []
    assert store.get_findings(conn, snap2) == []  # sync works them out from the answers
    assert {p["g_checked"] for p in store.pages(conn, snap2)} == {"2026-11-10"}
    conn.close()


# ---------------------------------------------------------------- what the file holds
def test_open_db_refuses_a_version_1_file_without_its_tables(tmp_path):
    (tmp_path / "data").mkdir()
    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    raw.execute("PRAGMA user_version = 1")
    raw.close()

    with pytest.raises(store.StoreError, match="damaged .no table finding, page"):
        store.open_db(tmp_path / "data")
    with pytest.raises(store.StoreError, match="damaged"):
        store.open_ro(tmp_path / "data")


def test_sync_says_a_damaged_history_is_a_setup_problem(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)

    (tmp_path / "data").mkdir()
    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    raw.execute("PRAGMA user_version = 1")
    raw.close()

    code, doc, err = sync_json(monkeypatch, capsys)
    assert code == 2 and "is damaged" in err and "Move it aside" in err


def test_a_version_0_file_that_has_tables_is_not_a_history(tmp_path):
    (tmp_path / "data").mkdir()
    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    raw.execute("CREATE TABLE snapshot(a, b)")
    raw.commit()
    raw.close()

    for opener in (store.open_db, store.open_ro):
        with pytest.raises(store.StoreError, match="not an indexwatch history"):
            opener(tmp_path / "data")

    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 0  # not stamped
    raw.close()


def test_open_ro_reads_an_empty_file_as_no_snapshot(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "history.db").write_bytes(b"")
    conn = store.open_ro(tmp_path / "data")
    assert store.snapshots(conn) == []
    conn.close()


@not_root
def test_open_ro_reads_a_folder_that_cannot_be_written_to(tmp_path):
    folder = tmp_path / "data"
    make_history(folder)
    folder.chmod(0o500)
    try:
        conn = store.open_ro(folder)
        assert [s["id"] for s in store.snapshots(conn)] == [1]
        conn.close()
    finally:
        folder.chmod(0o700)


@not_root
def test_open_ro_does_not_read_past_a_write_ahead_log_it_cannot_open(tmp_path):
    folder, copy = tmp_path / "data", tmp_path / "copy"
    conn = store.open_db(folder)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO snapshot(started, finished) VALUES ('t', 't')")
    conn.commit()

    copy.mkdir()
    for name in ("history.db", "history.db-wal"):  # a copy without the -shm file
        shutil.copy(folder / name, copy / name)

    conn.close()
    assert (copy / "history.db-wal").stat().st_size > 0

    copy.chmod(0o500)
    try:
        with pytest.raises(store.StoreError, match="only in history.db-wal"):
            store.open_ro(copy)
    finally:
        copy.chmod(0o700)


def test_open_snapshot_rolls_back_when_it_fails(tmp_path):
    conn = store.open_db(tmp_path)
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-01T08:00:00Z')")
    conn.commit()

    conn.execute("DROP TABLE site")
    with pytest.raises(sqlite3.OperationalError):
        store.open_snapshot(conn, "2026-11-20T08:00:00Z")

    assert not conn.in_transaction
    assert conn.execute("SELECT count(*) FROM snapshot").fetchone()[0] == 1
    conn.close()


# ---------------------------------------------------------------- doctor reads the history like the other commands
@pytest.mark.parametrize("name", ["data", "seo#data", "seo?x", "seo%41"])
def test_doctor_reads_a_history_in_any_folder(cfg, monkeypatch, capsys, tmp_path, name):
    folder = tmp_path / name
    make_history(folder)
    cfg(f'data_dir = "{folder}"\n')
    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    d = json.loads(out)["data"]
    assert d["problem"] is None and d["snapshots"] == 1


def test_doctor_calls_an_empty_history_file_no_snapshot_yet(
    cfg, monkeypatch, capsys, tmp_path
):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "history.db").write_bytes(b"")
    cfg(f'data_dir = "{tmp_path / "data"}"\n')

    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    d = json.loads(out)["data"]
    assert code == 0 and d["problem"] is None and d["snapshots"] == 0


def test_doctor_names_a_damaged_history(cfg, monkeypatch, capsys, tmp_path):
    (tmp_path / "data").mkdir()
    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    raw.execute("PRAGMA user_version = 1")
    raw.close()

    cfg(f'data_dir = "{tmp_path / "data"}"\n')
    code, out, _ = run_cli(monkeypatch, capsys, "doctor", "--json")
    d = json.loads(out)["data"]
    assert code == 1 and "is damaged" in d["problem"]


def test_sync_first_run_from_nothing(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    code, doc, err = sync_json(monkeypatch, capsys)

    assert (
        code == 0
        and doc["errors"] == []
        and (doc["snapshot"], doc["resumed"]) == (1, False)
    )
    assert doc["database"] == str(tmp_path / "data" / "history.db")

    (s,) = doc["sites"]
    assert (
        s["host"] == "a.dev"
        and s["pages"] == 3
        and s["audit"] == {"fetched": 3, "incomplete": 0}
    )
    assert (
        s["google"]["inspected"] == 3
        and s["bing"]["looked_up"] == 3
        and s["not_connected"] == []
    )

    assert s["google"]["traffic"] == {
        "days": 28,
        "through": str(D0 - datetime.timedelta(days=3)),
    }
    assert s["bing"]["through"] == {
        "crawl_stats": str(D0 - datetime.timedelta(days=2)),
        "traffic": str(D0 - datetime.timedelta(days=3)),
    }
    assert s["bing"]["crawl"]["in_index"] == 10

    (snap,) = db(tmp_path, "SELECT * FROM snapshot")
    assert snap["finished"] and re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", snap["started"]
    )

    a = pages_of(tmp_path, 1)["/a"]
    assert (
        (a["status"], a["h1"], a["a_checked"]) == (200, 1, str(D0))
        and a["title"]
        and a["canonical"] == "https://a.dev/a"
    )

    assert (a["g_indexed"], a["g_state"], a["g_crawled"], a["g_checked"]) == (
        1,
        "Submitted and indexed",
        "2026-11-10",
        str(D0),
    )
    assert (
        a["g_link"].startswith("https://search.google.com/")
        and a["g_canonical"] == "https://a.dev/a"
    )

    assert (a["b_known"], a["b_seen"], a["b_crawled"], a["b_checked"]) == (
        1,
        "2026-01-01",
        "2026-02-01",
        str(D0),
    )

    assert (a["g_clicks"], a["g_impressions"], a["b_clicks"], a["b_impressions"]) == (
        2,
        10,
        1,
        5,
    )

    assert pages_of(tmp_path, 1)["/b"]["g_clicks"] == 0
    assert all(b["dataState"] == "final" for b in w.bodies)
    codes = {
        r["code"] for r in db(tmp_path, "SELECT code FROM finding WHERE snapshot_id=1")
    }
    assert "list-file-missing" in codes


def test_second_sync_the_same_day_asks_the_engines_nothing_again(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    first = pages_of(tmp_path, 1)
    w.forget()

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["snapshot"] == 2 and doc["resumed"] is False
    assert w.lookups() == [] and w.inspected == []
    assert "https://a.dev/s.xml" in w.seen  # the sitemaps and the pages are read again
    assert pages_of(tmp_path, 2) == {
        k: {**v, "snapshot_id": 2} for k, v in first.items()
    }


def test_sync_a_day_later_checks_again_and_fresh_ignores_the_dates(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)

    assert (
        sorted(w.lookups())
        == sorted(w.inspected)
        == [f"https://a.dev{p}" for p in ("/", "/a", "/b")]
    )
    d1 = str(D0 + datetime.timedelta(days=1))
    assert {
        (r["g_checked"], r["b_checked"], r["a_checked"])
        for r in pages_of(tmp_path, 2).values()
    } == {(d1, d1, d1)}

    w.forget()
    sync_json(monkeypatch, capsys)  # the same day again: nothing to do
    assert w.lookups() == [] and w.inspected == []

    sync_json(monkeypatch, capsys, "--fresh")
    assert len(w.lookups()) == len(w.inspected) == 3


def test_interrupted_bing_lookups_resume_without_repeating_any(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    def stop_at_the_third(url):
        if len(w.lookups()) == 3:
            raise KeyboardInterrupt

    w.paths["a.dev"] = ["/", "/a", "/b", "/c"]
    w.rebuild()
    w.on_lookup = stop_at_the_third
    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 130

    assert db(tmp_path, "SELECT finished FROM snapshot") == [{"finished": None}]
    assert sum(r["b_checked"] is not None for r in pages_of(tmp_path, 1).values()) == 2

    done = list(w.lookups()[:2])
    w.on_lookup = None
    w.forget()
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 1
    assert w.inspected == []  # Google was done before the interruption
    assert len(w.lookups()) == 2 and not set(w.lookups()) & set(done)

    assert db(tmp_path, "SELECT count(*) AS n FROM snapshot WHERE finished IS NULL") == [
        {"n": 0}
    ]
    assert all(r["b_checked"] == str(D0) for r in pages_of(tmp_path, 1).values())


def test_inspect_budget_oldest_first_and_the_budget_is_per_day(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 2\n")
    w = World(monkeypatch)

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and w.inspected == ["https://a.dev/", "https://a.dev/a"]
    )

    g = doc["sites"][0]["google"]
    assert (g["inspected"], g["left"], g["stopped"]) == (2, 1, "inspect_budget")
    assert doc["skipped"] == [
        {"host": "a.dev", "what": "1 Google inspections", "why": "inspect_budget"}
    ]
    assert (
        pages_of(tmp_path, 1)["/b"]["g_checked"] is None
        and pages_of(tmp_path, 1)["/b"]["g_indexed"] is None
    )

    w.forget()
    sync_json(monkeypatch, capsys)  # the same day: the budget is spent
    assert w.inspected == []
    today(1)
    sync_json(monkeypatch, capsys)  # the page never inspected first, then the oldest
    assert w.inspected == ["https://a.dev/b", "https://a.dev/"]


def test_quota_spent_stops_inspecting_keeps_old_values_and_is_not_a_failure(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    w.forget()

    w.answers = {
        "https://a.dev/": indexed("https://a.dev/", "Indexed, changed"),
        "https://a.dev/a": GErr(
            403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}'
        ),
    }

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []
    assert w.inspected == [
        "https://a.dev/",
        "https://a.dev/a",
    ]  # nothing after the quota answer, no retry

    p = pages_of(tmp_path, 2)
    d1 = str(D0 + datetime.timedelta(days=1))
    assert (p["/"]["g_state"], p["/"]["g_checked"]) == ("Indexed, changed", d1)

    for k in ("/a", "/b"):
        assert (p[k]["g_state"], p[k]["g_checked"], p[k]["g_indexed"]) == (
            "Submitted and indexed",
            str(D0),
            1,
        )

    g = doc["sites"][0]["google"]
    assert (g["left"], g["stopped"], g["failed"]) == (2, "quota spent", 0)
    assert doc["skipped"][0]["why"] == "quota spent"


@pytest.mark.parametrize("breakage", ["sitemap", "robots"])
def test_unreadable_sitemap_carries_the_site_forward_and_exits_3(
    breakage, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    sync_json(monkeypatch, capsys)
    first, old_findings = (
        pages_of(tmp_path, 1),
        db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1 AND host='a.dev'"),
    )
    assert any(f["code"] == "google-not-indexed" for f in old_findings)

    today(1)
    w.forget()
    w.table[
        "https://a.dev/s.xml" if breakage == "sitemap" else "https://a.dev/robots.txt"
    ] = (500, b"down")

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["exit"] == 3 and doc["errors"]
    assert pages_of(tmp_path, 2) == {
        k: {**v, "snapshot_id": 2} for k, v in first.items()
    }
    assert (
        w.lookups() == []
        and w.inspected == []
        and not [u for u in w.seen if u.endswith(("/a", "/b"))]
    )

    (s,) = doc["sites"]
    assert s["carried"]["from"] == 1 and "could not be read" in s["carried"]["why"]
    assert doc["skipped"][0]["what"] == "the whole site, carried forward"

    new = db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2 AND host='a.dev'")
    assert [{k: v for k, v in f.items() if k != "snapshot_id"} for f in new] == [
        {k: v for k, v in f.items() if k != "snapshot_id"} for f in old_findings
    ]

    assert db(tmp_path, "SELECT finished IS NOT NULL AS f FROM snapshot WHERE id=2") == [
        {"f": 1}
    ]


@pytest.mark.parametrize("status", [500, 400])
def test_a_failed_lookup_keeps_the_old_value_and_date(
    status, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    sync_json(monkeypatch, capsys)
    today(1)
    w.forget()

    w.lookup_fail = {"https://a.dev/a": status}
    w.answers = {"https://a.dev/b": GErr(500)}
    code, doc, err = sync_json(monkeypatch, capsys)
    assert code == 3 and KEY not in json.dumps(doc) + err

    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["b_known"], p["/a"]["b_checked"], p["/b"]["b_checked"]) == (
        1,
        str(D0),
        d1,
    )
    assert (p["/b"]["g_indexed"], p["/b"]["g_state"], p["/b"]["g_checked"]) == (
        0,
        "Crawled - currently not indexed",
        str(D0),
    )

    assert p["/a"]["g_checked"] == d1
    assert any(e.startswith("Bing GetUrlInfo: 1 of") for e in doc["errors"])
    assert any(e.startswith("Google URL inspection: 1 of") for e in doc["errors"])

    google = [
        f["place"]
        for f in db(
            tmp_path, "SELECT * FROM finding WHERE snapshot_id=2 AND source='Google'"
        )
    ]
    assert google == [
        "a.dev/b"
    ]  # the finding of the page whose inspection failed is carried forward

    g, b = doc["sites"][0]["google"], doc["sites"][0]["bing"]
    assert (g["failed"], b["failed"]) == (1, 1)


def test_an_engine_that_is_not_connected_leaves_its_columns_empty(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    bing_4xx(w)
    monkeypatch.setattr(config, "bing_connected", lambda: False)

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and doc["sites"][0]["not_connected"] == ["bing"]
    )
    assert "bing" not in doc["sites"][0] and not w.bing_calls

    p = pages_of(tmp_path, 1)["/a"]
    assert (
        p["b_known"],
        p["b_seen"],
        p["b_crawled"],
        p["b_checked"],
        p["b_clicks"],
    ) == (None,) * 5
    assert p["g_checked"] == str(D0)

    assert finding_keys(tmp_path, 1, "Bing") == []
    google = finding_keys(tmp_path, 1, "Google")
    assert ("google-not-indexed", "a.dev/b") in google

    monkeypatch.setattr(config, "bing_connected", lambda: True)
    monkeypatch.setattr(config, "google_connected", lambda: False)
    w.forget()
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert (  # 1: Bing's 4xx error is new in this snapshot, so something got worse
        code == 1
        and doc["sites"][0]["not_connected"] == ["google"]
        and w.inspected == []
    )

    p = pages_of(tmp_path, 2)["/a"]
    assert p["b_checked"] == str(D0) and p["g_checked"] == str(
        D0
    )  # the old Google values are carried on
    assert finding_keys(tmp_path, 2, "Google") == google  # and so are the findings
    bing = finding_keys(tmp_path, 2, "Bing")
    assert ("bing-client-errors", "a.dev/") in bing

    monkeypatch.setattr(config, "bing_connected", lambda: False)
    code, doc, _ = sync_json(
        monkeypatch, capsys
    )  # neither engine: both sets of findings stay
    assert code == 0 and doc["sites"][0]["not_connected"] == ["bing", "google"]
    assert finding_keys(tmp_path, 3, "Bing") == bing
    assert finding_keys(tmp_path, 3, "Google") == google


def test_no_engine_no_config_still_syncs_a_tracked_host_with_the_audit_only(
    bare_env, monkeypatch, capsys, tmp_path
):
    monkeypatch.setenv("INDEXWATCH_CONFIG", str(tmp_path / "c.toml"))
    (tmp_path / "c.toml").write_text(f'data_dir = "{tmp_path / "data"}"\n')
    monkeypatch.delenv("BING_API_KEY", raising=False)
    monkeypatch.setattr(config, "TODAY", D0)
    monkeypatch.setattr(config, "today", lambda: D0)

    code, _, err = run_cli(monkeypatch, capsys, "sync", "--json")
    assert code == 2 and "no sites to sync" in err

    serve(monkeypatch, page_table("c.dev", ["/", "/x"]))
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--only", "c.dev", "--json")
    assert code == 0
    assert json.loads(out)["sites"] == [
        {"host": "c.dev", "tracked": True, "engines": [], "pages": None}
    ]

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert (
        code == 0
        and doc["errors"] == []
        and doc["sites"][0]["not_connected"] == ["bing", "google"]
    )
    assert pages_of(tmp_path, 1, "c.dev")["/x"]["status"] == 200
    assert pages_of(tmp_path, 1, "c.dev")["/x"]["g_checked"] is None


def test_sync_site_reads_only_that_site_and_carries_the_others(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))

    sync_json(monkeypatch, capsys)
    b_before = pages_of(tmp_path, 1, "b.dev")
    today(1)
    w.forget()
    code, doc, _ = sync_json(monkeypatch, capsys, "a.dev")

    assert code == 0 and doc["snapshot"] == 2
    assert not [u for u in w.seen + w.inspected + w.lookups() if "b.dev" in u]
    assert pages_of(tmp_path, 2, "b.dev") == {
        k: {**v, "snapshot_id": 2} for k, v in b_before.items()
    }
    assert pages_of(tmp_path, 2, "a.dev")["/a"]["a_checked"] == str(
        D0 + datetime.timedelta(days=1)
    )

    by = {s["host"]: s for s in doc["sites"]}
    assert by["b.dev"]["carried"] == {"from": 1, "why": "not named on the command line"}
    assert doc["skipped"] == [
        {
            "host": "b.dev",
            "what": "the whole site, carried forward",
            "why": "not named on the command line",
        }
    ]

    assert db(
        tmp_path,
        "SELECT count(*) AS n FROM finding WHERE snapshot_id=2 AND host='b.dev'",
    ) == db(
        tmp_path,
        "SELECT count(*) AS n FROM finding WHERE snapshot_id=1 AND host='b.dev'",
    )

    code, _, err = run_cli(monkeypatch, capsys, "sync", "c.dev")
    assert code == 2 and "not a tracked site" in err


def row(out, host):
    """The cells of a site's row in the table of the sync text."""
    line = next(ln for ln in out.splitlines() if ln.startswith(f"| {host} "))
    return [c.strip() for c in line.strip("|").split("|")]


def test_pages_are_not_looked_up_in_a_bing_site_of_the_other_scheme(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.bing_sites = ["http://a.dev/"]  # the pages are https
    w.table["http://a.dev/robots.txt"] = b"Sitemap: https://a.dev/s.xml\n"

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and w.lookups() == []
    assert doc["sites"][0]["bing"] == {"known": False, "other_site": "http://a.dev/"}
    assert finding_keys(tmp_path, 1, "Bing") == [("bing-site-scheme", "a.dev")]
    found = db(tmp_path, "SELECT * FROM finding WHERE code='bing-site-scheme'")[0]
    assert "http://a.dev/" in found["finding"] and "https://a.dev/" in found["action"]
    assert {p["b_clicks"] for p in pages_of(tmp_path, 1).values()} == {None}

    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert row(out, "a.dev")[-1] == "only http://a.dev/"


def test_the_findings_of_a_bing_site_of_the_other_scheme_are_reported(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.bing_sites = ["http://a.dev/"]  # the pages are https
    w.table["http://a.dev/robots.txt"] = b"Sitemap: https://a.dev/s.xml\n"
    answer = w.bing_answer

    def blocked(url):
        if "GetBlockedUrls" in url:
            return FakeResp(url, [], json.dumps({"d": [{"Url": "x"}]}).encode())
        return answer(url)

    w.bing_answer = blocked
    sync_json(monkeypatch, capsys)

    assert finding_keys(tmp_path, 1, "Bing") == [
        ("bing-site-scheme", "a.dev"),
        (
            "bing-urls-blocked",
            "a.dev/",
        ),  # of the http:// site, next to the scheme finding
    ]


def test_pages_are_looked_up_in_the_bing_site_of_their_scheme(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.bing_sites = ["http://a.dev/", "https://a.dev/"]
    w.table["http://a.dev/robots.txt"] = b"Sitemap: https://a.dev/s.xml\n"

    _, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["sites"][0]["bing"]["known"] is True and len(w.lookups()) == 3
    assert finding_keys(tmp_path, 1, "Bing") == []


def test_sites_only_all_and_the_listing(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path, '[sites."c.dev"]\nnotes = "x"\n')
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.bing_sites = ["a.dev"]  # b.dev is only in Search Console

    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["chosen"] is False
    assert doc["sites"] == [
        {"host": "a.dev", "tracked": True, "engines": ["bing", "google"], "pages": None},
        {"host": "b.dev", "tracked": True, "engines": ["google"], "pages": None},
        {"host": "c.dev", "tracked": True, "engines": [], "pages": None},
    ]

    code, out, _ = run_cli(
        monkeypatch, capsys, "sites", "--only", "b.dev", "https://c.dev/", "--json"
    )
    doc = json.loads(out)
    assert doc["chosen"] is True and [s["tracked"] for s in doc["sites"]] == [
        False,
        True,
        True,
    ]

    assert db(tmp_path, "SELECT host FROM tracked ORDER BY host") == [
        {"host": "b.dev"},
        {"host": "c.dev"},
    ]

    w.table.update(page_table("c.dev", ["/"]))
    sync_json(monkeypatch, capsys)
    assert {r["host"] for r in db(tmp_path, "SELECT DISTINCT host FROM page")} == {
        "b.dev",
        "c.dev",
    }

    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--json")
    assert {s["host"]: s["pages"] for s in json.loads(out)["sites"]} == {
        "a.dev": None,
        "b.dev": 3,
        "c.dev": 1,
    }

    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--all", "--json")
    assert (
        json.loads(out)["chosen"] is False
        and db(tmp_path, "SELECT * FROM tracked") == []
    )

    code, out, _ = run_cli(monkeypatch, capsys, "sites")
    assert code == 0 and "known to" in out and "every site is tracked" in out
    assert (
        "tracked |" not in out
    )  # no choice made: the column would say yes in every row
    assert "Next: indexwatch sites --only HOST..." in out

    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--only", "b.dev")
    assert "tracked" in out and "changes the choice" in out
    assert "indexwatch sites --all" in out and "tracks every site again" in out
    assert "both" in out or "bing" in out or "google" in out

    code, _, _ = run_cli(monkeypatch, capsys, "sites", "--only", "a.dev", "--all")
    assert code == 2


def test_a_page_added_to_and_removed_from_a_sitemap(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    w.paths["a.dev"] = ["/", "/a", "/new"]
    w.rebuild()
    w.forget()

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["sites"][0]["pages"] == 3
    assert sorted(pages_of(tmp_path, 2)) == ["/", "/a", "/new"]
    assert sorted(pages_of(tmp_path, 1)) == [
        "/",
        "/a",
        "/b",
    ]  # history keeps the removed page

    assert pages_of(tmp_path, 2)["/new"]["g_checked"] == str(
        D0 + datetime.timedelta(days=1)
    )
    assert "https://a.dev/new" in w.lookups()

    assert not [
        f
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2")
        if f["place"] == "a.dev/b"
    ]
    assert [
        r["snapshot_id"]
        for r in db(tmp_path, "SELECT snapshot_id FROM page WHERE url='https://a.dev/b'")
    ] == [1]


def test_the_page_audit_and_the_findings_across_pages(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, paths=("/", "/a", "/b"))

    same = good_page("https://a.dev/a")
    w.table["https://a.dev/b"] = (
        200,
        same.replace(b"https://a.dev/a", b"https://a.dev/b"),
        HTMLH,
    )
    w.table["https://a.dev/"] = (404, b"gone", HTMLH)

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0

    p = pages_of(tmp_path, 1)
    assert (p["/"]["status"], p["/"]["title"], p["/"]["h1"]) == (404, None, None)

    found = {
        (f["code"], f["place"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1")
    }
    assert ("page-status", "a.dev/") in found

    # a page whose audit fails keeps its old facts, its old date and its old findings
    today(1)
    w.table["https://a.dev/"] = (503, b"x", HTMLH)
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3

    q = pages_of(tmp_path, 2)
    assert (q["/"]["status"], q["/"]["a_checked"]) == (404, str(D0))
    assert ("page-status", "a.dev/") in {
        (f["code"], f["place"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=2")
    }
    assert doc["sites"][0]["audit"] == {"fetched": 2, "incomplete": 1}


def test_findings_of_both_engines_are_stored(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    orig = w.bing_answer

    def bing_with_errors(url):
        if "GetCrawlStats" in url:
            return FakeResp(
                url,
                [],
                json.dumps(
                    {
                        "d": [
                            {
                                **dict.fromkeys(bing_api.CRAWL_FIELDS, 0),
                                "Code4xx": 4,
                                "Date": msd(D0),
                                "InIndex": 1,
                                "CrawledPages": 1,
                            }
                        ]
                    }
                ).encode(),
            )

        return orig(url)

    w.bing_answer = bing_with_errors
    sync_json(monkeypatch, capsys)

    got = {
        (f["source"], f["code"])
        for f in db(tmp_path, "SELECT * FROM finding WHERE snapshot_id=1")
    }
    assert ("Google", "google-not-indexed") in got and (
        "Bing",
        "bing-client-errors",
    ) in got

    assert db(tmp_path, "SELECT DISTINCT host FROM finding WHERE source='Bing'") == [
        {"host": "a.dev"}
    ]


# ---- the store
def test_schema_version_wal_and_directory_mode(tmp_path):
    folder = tmp_path / "deep" / "indexwatch"
    old = os.umask(0o022)
    try:
        conn = store.open_db(folder)
    finally:
        os.umask(old)

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.VERSION == 3
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    cols = [r[1] for r in conn.execute("PRAGMA table_info(page)")]
    assert tuple(cols) == PAGE_COLS

    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == {
        "snapshot",
        "tracked",
        "site",
        "page",
        "finding",
        "inspect_calls",
        "inspection",
        "known_url",
        "report",
        "report_row",
        "report_url",
    }

    idx = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert idx == {"page_url", "finding_snapshot", "known_url_host"}

    store.open_snapshot(
        conn, "2026-11-01T00:00:00Z"
    )  # a write: the -wal and -shm files exist
    names = sorted(f.name for f in folder.iterdir())
    assert names == ["history.db", "history.db-shm", "history.db-wal"]

    for name in names:
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600, name

    conn.close()
    store.open_db(folder).close()  # opening again is fine
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_database_from_a_newer_version_is_refused_with_exit_2(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    store.open_db(tmp_path / "data").close()
    c = sqlite3.connect(tmp_path / "data" / "history.db")
    c.execute("PRAGMA user_version = 99")
    c.close()

    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    assert code == 2 and "schema version 99" in err and json.loads(out)["exit"] == 2


def test_sync_makes_the_data_directory_private(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    sync_json(monkeypatch, capsys)
    assert stat.S_IMODE((tmp_path / "data").stat().st_mode) == 0o700


def test_no_credential_text_reaches_the_database(
    cfg, monkeypatch, capsys, tmp_path, today
):
    secret = "SECRETSECRET"
    creds = tmp_path / "creds.json"
    creds.write_text(
        json.dumps(
            {
                "client_email": "robot@fake-project.iam.gserviceaccount.com",
                "private_key": f"-----BEGIN PRIVATE KEY-----\n{secret}\n-----END PRIVATE KEY-----",
            }
        )
    )

    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(creds))
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    fake_google_libs(monkeypatch)

    read = []

    def from_file(path, scopes):  # the real gsc() reads the file through this
        read.append(Path(path).read_text())
        return types.SimpleNamespace(creds=read[-1])

    sys.modules["google.oauth2.service_account"].Credentials = types.SimpleNamespace(
        from_service_account_file=from_file
    )
    sys.modules["googleapiclient.discovery"].build = lambda *a, **k: w.service()
    monkeypatch.setattr(google_api, "gsc", REAL_GSC)  # not the World's shortcut

    w.lookup_fail = {"https://a.dev/a": 500}  # an error answer that echoes the key
    pem = json.loads(creds.read_text())["private_key"]
    w.answers = {"https://a.dev/b": GErr(500, f"apikey={KEY} {pem}".encode())}

    code, doc, err = sync_json(monkeypatch, capsys)
    assert code == 3
    assert read and secret in read[0]  # the credentials file was read by the code path
    files = list((tmp_path / "data").iterdir())
    assert {f.name for f in files} >= {"history.db"}
    blob = b"".join(f.read_bytes() for f in files)  # the database and its -wal file
    assert len(blob) > 1000

    for text in (KEY, secret, "PRIVATE KEY", "apikey=", "fake-project", str(creds)):
        assert text.encode() not in blob
    assert KEY not in json.dumps(doc) + err and secret not in json.dumps(doc) + err


def test_a_new_page_row_is_a_copy_of_the_urls_latest_earlier_row(tmp_path):
    conn = store.open_db(tmp_path)
    s1, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, s1, "a.dev", {"https://a.dev/x": "2026-01-01"})
    store.update_page(
        conn, s1, "https://a.dev/x", g_state="indexed", g_checked="2026-11-01", title="T"
    )
    store.finish_snapshot(conn, s1, "2026-11-01T00:01:00Z")

    s2, resumed = store.open_snapshot(conn, "2026-11-02T00:00:00Z")
    assert (s2, resumed) == (2, False)
    store.set_pages(conn, s2, "a.dev", {})  # the page leaves the sitemap
    store.finish_snapshot(conn, s2, "x")

    s3, _ = store.open_snapshot(conn, "2026-11-03T00:00:00Z")
    store.set_pages(
        conn, s3, "a.dev", {"https://a.dev/x": "2026-11-02", "https://a.dev/y": ""}
    )
    x = {
        r["url"]: dict(r) for r in conn.execute("SELECT * FROM page WHERE snapshot_id=3")
    }

    assert (
        x["https://a.dev/x"]["g_state"],
        x["https://a.dev/x"]["g_checked"],
        x["https://a.dev/x"]["title"],
    ) == ("indexed", "2026-11-01", "T")
    assert (
        x["https://a.dev/x"]["lastmod"] == "2026-11-02"
    )  # the sitemap's value, not the copy's

    assert x["https://a.dev/y"]["g_checked"] is None
    assert (
        conn.execute("SELECT count(*) FROM page WHERE snapshot_id=2").fetchone()[0] == 0
    )

    with pytest.raises(ValueError):
        store.update_page(conn, s3, "https://a.dev/x", nope="evil")
    conn.close()


def test_sync_text_output_and_progress_on_stderr(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))

    code, out, err = run_cli(monkeypatch, capsys, "sync")
    text = " ".join(out.split())
    assert code == 0
    assert row(out, "a.dev") == ["a.dev", "3", "3", "3", "3"]
    assert "Snapshot 1: reading 2 sites" in err and "Snapshot 1 finished" not in text
    assert (
        "a.dev: auditing pages 1/3" in err and "Google: inspecting 6 of 6 pages" in err
    )
    assert "Bing: looking up pages 1/6" in err

    today(1)
    w.table["https://b.dev/s.xml"] = (500, b"down")

    code, out, err = run_cli(monkeypatch, capsys, "sync")
    text = " ".join(out.split())
    assert (
        code == 3
        and "b.dev: 3 pages carried forward from snapshot 1: the sitemaps could not be read"
        in text
    )
    assert "failed:" in err


def failing_lookups(cfg, monkeypatch, tmp_path, status, body, paths):
    """A World where every Bing URL lookup answers `status` with `body`."""
    conf(cfg, tmp_path)
    w = World(monkeypatch, paths=paths)
    w.lookup_body = body
    w.lookup_fail = {f"https://a.dev{p}": status for p in paths}
    return w


def test_a_throttle_answer_ends_the_bing_lookups_and_the_rest_are_not_checked(
    cfg, monkeypatch, capsys, tmp_path
):
    w = failing_lookups(
        cfg, monkeypatch, tmp_path, 400, THROTTLE, ["/", "/a", "/b", "/c"]
    )

    code, out, _ = run_cli(monkeypatch, capsys, "sync")

    assert code == 3 and set(w.lookups()) == {"https://a.dev/"}
    assert row(out, "a.dev") == [
        "a.dev",
        "4",
        "4",
        "4",
        "0, 3 not checked, 1 failed",
    ]
    assert "3 Bing lookups left for the next run (Bing throttled the lookups)" in out


def test_the_throttled_lookups_are_in_the_json_of_the_sync(
    cfg, monkeypatch, capsys, tmp_path
):
    failing_lookups(cfg, monkeypatch, tmp_path, 400, THROTTLE, ["/", "/a", "/b", "/c"])

    code, doc, _ = sync_json(monkeypatch, capsys)

    b = doc["sites"][0]["bing"]
    assert code == 3
    assert (b["looked_up"], b["failed"], b["left"], b["stopped"]) == (
        0,
        1,
        3,
        "throttled",
    )
    assert doc["skipped"] == [
        {"host": "a.dev", "what": "3 Bing lookups", "why": "Bing throttled the lookups"}
    ]


def test_five_failed_bing_lookups_in_a_row_end_the_lookups(
    cfg, monkeypatch, capsys, tmp_path
):
    paths = [f"/{n}" for n in range(8)]
    w = failing_lookups(cfg, monkeypatch, tmp_path, 500, "boom", paths)

    code, doc, _ = sync_json(monkeypatch, capsys)

    b = doc["sites"][0]["bing"]
    assert code == 3 and len(set(w.lookups())) == 5
    assert (b["looked_up"], b["failed"], b["left"], b["stopped"]) == (
        0,
        5,
        3,
        "HTTP 500",
    )
    assert doc["skipped"] == [
        {
            "host": "a.dev",
            "what": "3 Bing lookups",
            "why": "the lookups failed (HTTP 500)",
        }
    ]


def test_sync_text_counts_the_pages_it_could_not_fetch(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/a"] = (503, b"x", HTMLH)

    code, out, _ = run_cli(monkeypatch, capsys, "sync")

    assert code == 3
    assert row(out, "a.dev") == ["a.dev", "3", "2, 1 not fetched", "3", "3"]


def test_sync_text_says_a_host_is_not_in_search_console(
    cfg, monkeypatch, capsys, tmp_path
):
    cfg(f'data_dir = "{tmp_path / "data"}"\n')  # no property in the config
    w = World(monkeypatch)
    service = w.service

    def no_sites():
        svc = service()
        svc.sites = lambda: types.SimpleNamespace(
            list=lambda: types.SimpleNamespace(execute=lambda: {"siteEntry": []})
        )
        return svc

    monkeypatch.setattr(google_api, "gsc", lambda write=False: no_sites())

    code, out, _ = run_cli(monkeypatch, capsys, "sync")

    assert code == 0
    assert row(out, "a.dev") == ["a.dev", "3", "3", "no property", "3"]


def test_sync_text_names_an_engine_that_is_not_connected(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(config, "google_connected", lambda: False)

    code, out, _ = run_cli(monkeypatch, capsys, "sync")

    assert code == 0
    assert row(out, "a.dev") == ["a.dev", "3", "3", "3"]
    assert "Google" in out and "not connected" in out
    assert "run: indexwatch connect google" in " ".join(out.split())


def test_failures_are_recorded_in_the_sites_data(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.lookup_fail = {"https://a.dev/a": 500}
    w.answers = {"https://a.dev/b": GErr(500)}
    w.table["https://a.dev/"] = (503, b"x", HTMLH)

    sync_json(monkeypatch, capsys)
    (row,) = db(tmp_path, "SELECT data FROM site WHERE snapshot_id=1")
    data = json.loads(row["data"])

    assert data["errors"] == [
        "1 pages could not be fetched",
        "1 Google inspections failed",
        "1 Bing lookups failed",
    ]
    assert data["sitemaps"] == [{"url": "https://a.dev/s.xml", "urls": 3}]


def test_config_keys_for_the_history(cfg, monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    cfg("")
    assert config.CFG["data_dir"] == tmp_path / "xdg" / "indexwatch"
    assert (config.CFG["max_age_days"], config.CFG["inspect_budget"]) == (1, 1800)

    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg("")
    assert config.CFG["data_dir"] == tmp_path / ".local" / "share" / "indexwatch"

    cfg('data_dir = "~/d"\nmax_age_days = 3\ninspect_budget = 0\n')
    assert (
        config.CFG["data_dir"],
        config.CFG["max_age_days"],
        config.CFG["inspect_budget"],
    ) == (
        tmp_path / "d",
        3,
        0,
    )

    for bad in (
        'max_age_days = "x"\n',
        "inspect_budget = -1\n",
        "max_age_days = true\n",
    ):
        with pytest.raises(SystemExit) as e:
            cfg(bad)
        assert e.value.code == 2


def test_max_age_days_decides_when_a_value_is_old(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "max_age_days = 2\n")
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)
    assert w.lookups() == [] and w.inspected == []  # one day old, younger than 2

    today(2)
    sync_json(monkeypatch, capsys)
    assert len(w.lookups()) == len(w.inspected) == 3


def test_a_fixed_page_and_a_newly_indexed_page_lose_their_findings(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    w.table["https://a.dev/a"] = (200, no_description("https://a.dev/a"), HTMLH)
    w.answers = {
        "https://a.dev/b": indexed(
            "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
        )
    }
    sync_json(monkeypatch, capsys)
    assert ("Page", "description-missing", "a.dev/a") in codes_of(tmp_path, 1)
    assert ("Google", "google-not-indexed", "a.dev/b") in codes_of(tmp_path, 1)

    today(1)
    w.table["https://a.dev/a"] = (200, good_page("https://a.dev/a"), HTMLH)  # fixed
    w.answers = {}  # and the other page is indexed now

    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 0
    assert not [x for x in codes_of(tmp_path, 2) if x[2] in ("a.dev/a", "a.dev/b")]
    assert pages_of(tmp_path, 2)["/b"]["g_indexed"] == 1


@pytest.mark.parametrize("answer", ["403", "html"])
def test_a_robots_answer_that_is_neither_a_page_nor_a_404_is_a_failure(
    answer, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/robots.txt"] = (
        (403, b"waf") if answer == "403" else (200, b"<html>app</html>", HTMLH)
    )
    w.table.pop("https://a.dev/s.xml")  # and no /sitemap.xml either

    code, doc, _ = sync_json(monkeypatch, capsys)  # the first run: nothing to keep
    assert doc["sites"][0]["pages"] == 0
    if (
        answer == "403"
    ):  # an HTML answer is a 2xx: on a first run it is a site without a sitemap
        assert code == 3 and any("HTTP 403" in e for e in doc["errors"])

    w.rebuild()
    today(1)
    sync_json(monkeypatch, capsys)
    first = pages_of(tmp_path, 2)
    assert len(first) == 3

    today(2)
    w.table["https://a.dev/robots.txt"] = (
        (403, b"waf") if answer == "403" else (200, b"<html>app</html>", HTMLH)
    )
    w.table.pop("https://a.dev/s.xml")

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["errors"]
    assert pages_of(tmp_path, 3) == {
        k: {**v, "snapshot_id": 3} for k, v in first.items()
    }
    assert doc["sites"][0]["carried"]["from"] == 2


def test_a_site_that_lost_its_sitemap_keeps_its_pages_and_says_so(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync_json(monkeypatch, capsys)

    today(1)
    w.table["https://a.dev/robots.txt"] = (
        404,
        b"none",
    )  # nothing declared, nothing at /sitemap.xml
    w.table.pop("https://a.dev/s.xml")

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3
    assert "a.dev: no sitemap found; the previous pages were kept" in doc["errors"]
    assert sorted(pages_of(tmp_path, 2)) == ["/", "/a", "/b"]
    assert doc["sites"][0]["pages"] == 3

    # a site that never had pages and has no sitemap is simply empty, not a failure
    w2 = tmp_path / "other"
    assert not w2.exists()


def test_a_site_that_never_had_a_sitemap_is_not_a_failure(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.table["https://a.dev/robots.txt"] = (404, b"none")
    w.table.pop("https://a.dev/s.xml")
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == [] and doc["sites"][0]["pages"] == 0


@pytest.mark.parametrize("how", ["discovery fails", "not connected"])
def test_hosts_known_only_through_an_engine_stay_tracked(
    how, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.bing_sites = ["a.dev"]  # b.dev is only in Search Console

    sync_json(monkeypatch, capsys)
    before = pages_of(tmp_path, 1, "b.dev")
    assert before
    today(1)
    w.forget()

    if how == "not connected":
        monkeypatch.setattr(config, "google_connected", lambda: False)
    else:
        svc = w.service()
        svc.sitemaps = lambda: types.SimpleNamespace(
            list=lambda siteUrl: types.SimpleNamespace(
                execute=lambda: (_ for _ in ()).throw(GErr(403, b"nope"))
            )
        )
        monkeypatch.setattr(google_api, "gsc", lambda write=False: svc)

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert [s["host"] for s in doc["sites"]] == ["a.dev", "b.dev"]
    assert code == (3 if how == "discovery fails" else 0)
    assert (how == "discovery fails") == any("sitemaps.list" in e for e in doc["errors"])
    assert pages_of(tmp_path, 2, "b.dev").keys() == before.keys()
    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2 ORDER BY host") == [
        {"host": "a.dev"},
        {"host": "b.dev"},
    ]

    # an explicit choice is not widened
    run_cli(monkeypatch, capsys, "sites", "--only", "a.dev", "--json")
    today(2)
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert [s["host"] for s in doc["sites"]] == ["a.dev"]


@pytest.mark.parametrize("body", [b"", b"{}", b'{"d": null}', b'{"d": {}}'])
def test_a_bing_answer_without_a_list_is_a_failure_not_zero_traffic(
    body, cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    bing_4xx(w)
    sync_json(monkeypatch, capsys)
    assert pages_of(tmp_path, 1)["/a"]["b_clicks"] == 1
    bing = codes_of(tmp_path, 1, "Bing")
    assert ("Bing", "bing-client-errors", "a.dev/") in bing

    good = w.bing_answer
    today(1)

    def odd(
        url,
    ):  # every list call answers 200 with something else; GetUrlInfo and GetUserSites are fine
        if "GetUrlInfo" in url or "GetUserSites" in url:
            return good(url)
        return FakeResp(url, [], body)

    w.bing_answer = odd
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3
    assert "Bing: the traffic could not be read" in doc["sites"][0]["errors"]
    assert "Bing: GetCrawlStats failed" in doc["sites"][0]["errors"]

    p = pages_of(tmp_path, 2)["/a"]
    assert (p["b_clicks"], p["b_impressions"]) == (1, 5)  # kept, not 0
    assert codes_of(tmp_path, 2, "Bing") == bing  # the findings are kept too


def test_a_bing_empty_list_is_still_an_answer(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    good = w.bing_answer

    def empty(url):
        if "GetPageStats" in url:
            return FakeResp(url, [], b'{"d": []}')
        return good(url)

    w.bing_answer = empty
    code, doc, _ = sync_json(monkeypatch, capsys)

    assert code == 0 and doc["errors"] == []
    assert pages_of(tmp_path, 1)["/a"]["b_clicks"] == 0


def test_has_site_looks_at_the_site_table_only(tmp_path):
    conn = store.open_db(tmp_path)
    snap, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, snap, "b.dev", {"https://b.dev/x": ""})
    assert not store.has_site(conn, snap, "b.dev")
    store.put_site(conn, snap, "b.dev", {"pages": 1})
    assert store.has_site(conn, snap, "b.dev")
    conn.close()


def test_the_inspection_ledger_counts_per_day_and_property(tmp_path):
    conn = store.open_db(tmp_path)
    assert store.inspect_calls(conn, "2026-11-01", "sc-domain:a.dev") == 0

    for day, prop in (
        ("2026-11-01", "sc-domain:a.dev"),
        ("2026-11-01", "sc-domain:a.dev"),
        ("2026-11-01", "sc-domain:b.dev"),
        ("2026-11-02", "sc-domain:a.dev"),
    ):
        store.count_inspect_call(conn, day, prop)
    conn.commit()

    assert [
        store.inspect_calls(conn, d, p)
        for d, p in (
            ("2026-11-01", "sc-domain:a.dev"),
            ("2026-11-01", "sc-domain:b.dev"),
            ("2026-11-02", "sc-domain:a.dev"),
            ("2026-11-02", "sc-domain:b.dev"),
        )
    ] == [2, 1, 1, 0]

    store.count_inspect_call(conn, "2026-11-01", "sc-domain:a.dev")
    conn.rollback()  # the caller commits it with the page row, so it goes with it
    assert store.inspect_calls(conn, "2026-11-01", "sc-domain:a.dev") == 2
    conn.close()


def v1_database(folder):
    """A history.db as version 1 wrote it: no inspect_calls table; a finished site, and one with only the day's
    failed inspections, which version 1 kept meanwhile."""
    folder.mkdir()
    raw = sqlite3.connect(folder / "history.db")
    raw.executescript(V1_SCHEMA)

    raw.execute(
        "INSERT INTO snapshot(started, finished) VALUES ('2026-11-01T00:00:00Z', '2026-11-01T00:01:00Z')"
    )
    raw.execute("INSERT INTO site VALUES (1, 'a.dev', '{\"pages\": 3}')")
    raw.execute(
        "INSERT INTO site VALUES (1, 'b.dev', "
        '\'{"google": {"failed_today": {"day": "2026-11-01", "count": 2}}}\')'
    )
    raw.commit()
    raw.close()


def schema_of(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    names = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return version, {r[0] for r in names}


def test_open_db_migrates_a_version_1_file_and_keeps_its_data(tmp_path):
    v1_database(tmp_path / "data")
    conn = store.open_db(tmp_path / "data")
    version, tables = schema_of(conn)
    assert version == store.VERSION == 3 and "inspect_calls" in tables

    assert store.sites(conn, 1) == {
        "a.dev": {"pages": 3}
    }  # the half-written row is no site
    assert store.inspect_calls(conn, "2026-11-01", "sc-domain:a.dev") == 0
    store.count_inspect_call(conn, "2026-11-01", "sc-domain:a.dev")
    conn.commit()
    conn.close()

    conn = store.open_db(tmp_path / "data")  # opened again: nothing is done twice
    assert schema_of(conn)[0] == 3
    assert store.inspect_calls(conn, "2026-11-01", "sc-domain:a.dev") == 1
    conn.close()


def test_a_version_1_file_is_read_as_a_migrated_copy_and_left_as_it_is(tmp_path):
    v1_database(tmp_path / "data")
    conn = store.open_ro(tmp_path / "data")
    assert [s["id"] for s in store.snapshots(conn)] == [1]
    assert store.sites(conn, 1) == {"a.dev": {"pages": 3}}  # the copy is migrated too
    assert (
        schema_of(conn) == (3, schema_of(conn)[1])
        and "inspect_calls" in schema_of(conn)[1]
    )
    conn.close()

    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    assert "inspect_calls" not in schema_of(raw)[1]
    raw.close()

    conn = sqlite3.connect(tmp_path / "data" / "history.db")
    assert schema_of(conn)[0] == 1
    conn.close()


def test_a_version_1_file_without_its_tables_is_damaged_not_migrated(tmp_path):
    (tmp_path / "data").mkdir()
    raw = sqlite3.connect(tmp_path / "data" / "history.db")
    raw.execute("CREATE TABLE snapshot(id INTEGER)")
    raw.execute("PRAGMA user_version = 1")
    raw.close()

    with pytest.raises(store.StoreError, match="damaged .no table finding, page, site"):
        store.open_db(tmp_path / "data")


def test_a_version_2_file_without_the_ledger_is_damaged(tmp_path):
    conn = store.open_db(tmp_path / "data")
    conn.execute("DROP TABLE inspect_calls")
    conn.commit()
    conn.close()

    with pytest.raises(store.StoreError, match="damaged .no table inspect_calls"):
        store.open_db(tmp_path / "data")


def test_page_history_gives_the_rows_and_findings_of_a_url_by_snapshot(tmp_path):
    conn = store.open_db(tmp_path)
    x, other = "https://a.dev/x", "https://a.dev/y"
    s1, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, s1, "a.dev", {x: "", other: ""})

    store.replace_findings(
        conn,
        s1,
        "a.dev",
        [
            output.fnd(
                "title-length", "warning", "Page", "a.dev/x", "s", "run searchvis check"
            ),
            output.fnd("title-length", "warning", "Page", "a.dev/y", "s", "a"),
        ],
    )

    store.finish_snapshot(conn, s1, "2026-11-01T00:01:00Z")
    s2, _ = store.open_snapshot(conn, "2026-11-02T00:00:00Z")
    store.set_pages(conn, s2, "a.dev", {x: ""})

    rows, found = store.page_history(conn, x)
    assert sorted(rows) == [s1, s2] and rows[s1]["url"] == x
    assert list(found) == [s1]  # no finding in the second snapshot

    [f] = found[s1]
    assert (f["code"], f["where"], f["action"]) == (
        "title-length",
        "a.dev/x",
        "run indexwatch check",  # as get_findings spells it
    )

    assert store.page_history(conn, "https://a.dev/none") == ({}, {})
    conn.close()


def test_an_interrupt_followed_by_a_named_sync_gives_the_other_host_its_rows(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))
    w.table["https://b.dev/a"] = (200, no_description("https://b.dev/a"), HTMLH)

    sync_json(monkeypatch, capsys)
    today(1)

    def stop(url):
        raise KeyboardInterrupt

    w.on_lookup = stop
    code, _, _ = sync_json(
        monkeypatch, capsys
    )  # both hosts have page rows now, and no site row
    assert code == 130
    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2") == []
    assert pages_of(tmp_path, 2, "b.dev")

    w.on_lookup = None
    code, doc, _ = sync_json(monkeypatch, capsys, "a.dev")
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 2

    assert db(tmp_path, "SELECT host FROM site WHERE snapshot_id=2 ORDER BY host") == [
        {"host": "a.dev"},
        {"host": "b.dev"},
    ]
    assert codes_of(tmp_path, 2, "Page") == codes_of(tmp_path, 1, "Page")
    assert ("Page", "description-missing", "b.dev/a") in codes_of(tmp_path, 2)

    assert db(tmp_path, "SELECT finished IS NOT NULL AS f FROM snapshot WHERE id=2") == [
        {"f": 1}
    ]
    assert sorted(pages_of(tmp_path, 2, "b.dev")) == sorted(
        pages_of(tmp_path, 1, "b.dev")
    )


def test_an_inspection_without_a_verdict_is_a_failed_lookup_for_that_url(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    w.forget()

    w.answers = {"https://a.dev/a": {"inspectionResult": {}}}
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3
    assert sorted(w.inspected) == [
        f"https://a.dev{p}" for p in ("/", "/a", "/b")
    ]  # the failed page does not stop the others

    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["g_checked"], p["/a"]["g_indexed"]) == (str(D0), 1)  # the old value
    assert p["/b"]["g_checked"] == p["/"]["g_checked"] == d1
    assert any(
        e.startswith("Google URL inspection: 1 of 3 failed") for e in doc["errors"]
    )
    assert doc["sites"][0]["google"]["failed"] == 1


def test_a_bing_date_too_large_for_a_timestamp_is_a_failed_lookup_for_that_url(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    today(1)
    good = w.bing_answer

    def odd(url):
        if "GetUrlInfo" in url and "a.dev%2Fa" in url:
            info = {
                "DiscoveryDate": "/Date(99999999999999999999)/",
                "LastCrawledDate": "/Date(0)/",
            }
            return FakeResp(url, [], json.dumps({"d": info}).encode())

        return good(url)

    w.bing_answer = odd
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3

    p, d1 = pages_of(tmp_path, 2), str(D0 + datetime.timedelta(days=1))
    assert (p["/a"]["b_checked"], p["/a"]["b_seen"]) == (str(D0), "2026-01-01")
    # The failed page does not stop the others.
    assert p["/b"]["b_checked"] == p["/"]["b_checked"] == d1
    assert any(e.startswith("Bing GetUrlInfo: 1 of 3") for e in doc["errors"])


def test_bings_never_date_is_stored_as_null(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    good = w.bing_answer
    never = "/Date(-62135596800000)/"

    def answer(url):
        info = {
            "a.dev%2Fa": {
                "DiscoveryDate": msd(datetime.date(2026, 1, 1)),
                "LastCrawledDate": never,
            },
            "a.dev%2Fb": {"DiscoveryDate": never, "LastCrawledDate": never},
        }

        for key, d in info.items():
            if "GetUrlInfo" in url and key in url:
                return FakeResp(url, [], json.dumps({"d": d}).encode())

        return good(url)

    w.bing_answer = answer
    code, _, _ = sync_json(monkeypatch, capsys)
    p = pages_of(tmp_path, 1)
    assert code == 0

    assert (p["/a"]["b_known"], p["/a"]["b_seen"], p["/a"]["b_crawled"]) == (
        1,
        "2026-01-01",
        None,
    )
    assert (p["/b"]["b_known"], p["/b"]["b_seen"], p["/b"]["b_crawled"]) == (
        0,
        None,
        None,
    )
    assert (p["/"]["b_seen"], p["/"]["b_crawled"]) == ("2026-01-01", "2026-02-01")


def test_no_write_transaction_stays_open_while_the_network_is_used(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, paths=("/", "/a", "/b", "/c"))
    w.rebuild()
    path = tmp_path / "data" / "history.db"
    blocked, probes = [], []

    def probe(what):  # another process could write right now
        c = sqlite3.connect(path, timeout=0)
        try:
            c.execute("BEGIN IMMEDIATE")
            c.rollback()
        except sqlite3.OperationalError:
            blocked.append(what)
        finally:
            c.close()

        probes.append(what)

    real_audit = audit.audit_page
    monkeypatch.setattr(
        audit, "audit_page", lambda u, *a: (probe("page"), real_audit(u, *a))[1]
    )
    monkeypatch.setattr(
        time, "sleep", lambda s: probe("lookup")
    )  # after each Bing/Google call

    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and blocked == []
    assert probes.count("page") == 4 and probes.count("lookup") >= 8


def test_the_connection_waits_30_seconds_and_a_lock_is_one_clear_message(
    cfg, monkeypatch, capsys, tmp_path, today
):
    assert store.BUSY_SECONDS == 30
    conn = store.open_db(tmp_path / "x")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    conn.close()

    conf(cfg, tmp_path)
    World(monkeypatch)
    holder = store.open_db(tmp_path / "data")
    holder.execute("BEGIN IMMEDIATE")  # another indexwatch is writing
    monkeypatch.setattr(store, "BUSY_SECONDS", 0.1)

    code, out, err = run_cli(monkeypatch, capsys, "sync", "--json")
    holder.rollback()
    holder.close()

    assert code == 3
    assert err.strip() == (
        "another indexwatch is writing the history database; try again when it has finished"
    )
    assert json.loads(out)["exit"] == 3 and "locked" not in err


def test_two_processes_starting_together_share_one_new_snapshot(tmp_path):
    one, two = store.open_db(tmp_path), store.open_db(tmp_path)
    assert store.open_snapshot(one, "2026-11-01T00:00:00Z") == (1, False)
    assert store.open_snapshot(two, "2026-11-01T00:00:01Z") == (1, True)
    assert one.execute("SELECT count(*) FROM snapshot").fetchone()[0] == 1

    one.execute("BEGIN IMMEDIATE")  # the check and the insert are one write transaction
    two.execute("PRAGMA busy_timeout=50")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        store.open_snapshot(two, "2026-11-01T00:00:02Z")

    one.rollback()
    one.close()
    two.close()


def test_only_a_snapshot_younger_than_24_hours_is_resumed(tmp_path):
    conn = store.open_db(tmp_path)
    old, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    store.set_pages(conn, old, "a.dev", {"https://a.dev/x": ""})
    store.put_site(conn, old, "a.dev", {"pages": 1})

    store.replace_findings(
        conn,
        old,
        "a.dev",
        [
            {
                "code": "c",
                "severity": "info",
                "source": "Page",
                "where": "w",
                "finding": "f",
                "action": "a",
            }
        ],
    )
    conn.commit()

    snap, resumed = store.open_snapshot(conn, "2026-11-01T23:59:59Z")
    assert (snap, resumed) == (old, True)

    snap, resumed = store.open_snapshot(conn, "2026-11-02T00:00:01Z")
    assert resumed is False
    assert [tuple(r) for r in conn.execute("SELECT id, started FROM snapshot")] == [
        (snap, "2026-11-02T00:00:01Z")
    ]

    for table in ("page", "site", "finding"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    conn.close()


def test_sync_deletes_an_old_unfinished_snapshot_and_starts_a_new_one(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    monkeypatch.setattr(config, "utc_now", lambda: "2026-11-16T12:00:00Z")

    conn = store.open_db(tmp_path / "data")
    conn.execute("INSERT INTO snapshot(started) VALUES ('2026-11-15T11:59:59Z')")
    conn.execute(
        "INSERT INTO page(snapshot_id, url, host) VALUES (1, 'https://a.dev/old', 'a.dev')"
    )
    conn.commit()
    conn.close()

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is False
    (snap,) = db(tmp_path, "SELECT started FROM snapshot")
    assert snap["started"] == "2026-11-16T12:00:00Z"
    assert not db(tmp_path, "SELECT * FROM page WHERE url='https://a.dev/old'")


def test_a_changed_tracked_set_on_resume_removes_the_untracked_host(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))

    def stop(url):
        raise KeyboardInterrupt

    w.on_lookup = stop
    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 130
    assert {r["host"] for r in db(tmp_path, "SELECT host FROM page")} == {
        "a.dev",
        "b.dev",
    }

    w.on_lookup = None
    run_cli(monkeypatch, capsys, "sites", "--only", "b.dev", "--json")
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["resumed"] is True and doc["snapshot"] == 1
    assert [s["host"] for s in doc["sites"]] == ["b.dev"]
    assert db(tmp_path, "SELECT DISTINCT host FROM page") == [{"host": "b.dev"}]
    assert db(tmp_path, "SELECT host FROM site") == [{"host": "b.dev"}]
    assert {r["host"] for r in db(tmp_path, "SELECT host FROM finding")} <= {"b.dev", ""}


def test_the_inspection_budget_is_per_property_and_day_not_per_run(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 4\n")
    w = World(monkeypatch, hosts=("a.dev", "b.dev"))

    code, doc, _ = sync_json(monkeypatch, capsys, "a.dev")
    assert code == 0 and len(w.inspected) == 3

    w.forget()
    code, doc, _ = sync_json(
        monkeypatch, capsys, "b.dev"
    )  # 3 pages of a.dev were inspected today
    assert code == 0 and len(w.inspected) == 1
    g = [s for s in doc["sites"] if s["host"] == "b.dev"][0]["google"]
    assert (g["inspected"], g["left"], g["stopped"]) == (1, 2, "inspect_budget")

    today(1)
    w.forget()
    sync_json(monkeypatch, capsys, "b.dev")  # the next day it starts again
    assert len(w.inspected) == 3


def test_today_is_taken_once_per_run_from_the_clock(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    days = iter([D0, D0 + datetime.timedelta(days=5)])
    monkeypatch.setattr(config, "today", lambda: next(days))

    sync_json(monkeypatch, capsys)
    assert config.TODAY == D0 and {
        r["a_checked"] for r in db(tmp_path, "SELECT a_checked FROM page")
    } == {str(D0)}

    sync_json(monkeypatch, capsys)
    assert config.TODAY == D0 + datetime.timedelta(days=5)


@pytest.mark.parametrize(
    "arg, host",
    [
        ("A.DEV", "a.dev"),
        ("A.DEV:443", "a.dev"),
        ("a.dev.", "a.dev"),
        ("https://A.dev:443/x/y?q=1", "a.dev"),
        ("HTTP://a.dev:80", "a.dev"),
        ("http://a.dev:8080/", "a.dev:8080"),
        ("https://a.dev:80", "a.dev:80"),
    ],
)
def test_a_site_given_by_the_user_is_normalised(
    arg, host, cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    assert web.site_host(arg) == host
    code, out, _ = run_cli(monkeypatch, capsys, "sites", "--only", arg, "--json")
    assert code == 0 and db(tmp_path, "SELECT host FROM tracked") == [{"host": host}]


def test_a_url_in_two_sitemaps_belongs_to_the_host_processed_first(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("b.dev", "a.dev"))  # discovered in the other order

    w.table["https://b.dev/s.xml"] = (
        "<urlset>"
        + "".join(
            f"<url><loc>https://{u}</loc></url>"
            for u in ("b.dev/", "a.dev/a", "b.dev/b")
        )
        + "</urlset>"
    ).encode()

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0
    rows = {r["url"]: r["host"] for r in db(tmp_path, "SELECT url, host FROM page")}
    assert rows["https://a.dev/a"] == "a.dev"

    for s in doc["sites"]:
        assert s["pages"] == sum(h == s["host"] for h in rows.values())
        assert (
            s["pages"]
            == db(tmp_path, "SELECT count(*) AS n FROM page WHERE host=?", s["host"])[0][
                "n"
            ]
        )
    assert [s["pages"] for s in doc["sites"]] == [3, 2]

    sync_json(monkeypatch, capsys)  # again: the same owner
    assert db(
        tmp_path, "SELECT host FROM page WHERE snapshot_id=2 AND url='https://a.dev/a'"
    ) == [{"host": "a.dev"}]


def test_a_page_whose_audit_failed_everywhere_keeps_the_hosts_findings(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    for u in (
        "/",
        "/a",
        "/b",
    ):  # no og:image on any page, and one icon that does not resolve
        w.table["https://a.dev" + u] = (
            200,
            good_page("https://a.dev" + u).replace(
                b'<meta property="og:image" content="https://a.dev/og.png">', b""
            ),
            HTMLH,
        )

    sync_json(monkeypatch, capsys)
    first = [x for x in codes_of(tmp_path, 1, "Page") if x[1] in audit.HOST_CODES]
    assert ("Page", "og-image-missing", "a.dev") in first

    today(1)
    for u in ("/", "/a", "/b"):
        w.table["https://a.dev" + u] = (503, b"down", HTMLH)

    w.table["https://a.dev/i.png"] = (503, b"down")
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["sites"][0]["audit"] == {"fetched": 0, "incomplete": 3}
    assert [
        x for x in codes_of(tmp_path, 2, "Page") if x[1] in audit.HOST_CODES
    ] == first
    assert not [x for x in codes_of(tmp_path, 2) if x[1] == "icon-none"]


def test_sync_prints_the_changes_and_exits_1_when_something_got_worse(
    cfg, monkeypatch, capsys, tmp_path, today
):
    two_syncs(cfg, monkeypatch, capsys, tmp_path, today)

    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert code == 1
    assert (
        "| site " in out and "finished" not in out
    )  # the table, no repeated snapshot line

    tail = out[out.index("changes from") :]
    assert "2 changes\n" in tail and "Google lost   a.dev/a" in tail
    assert "(Crawled - currently not indexed)" in tail

    # the same text `changes` prints for the same two snapshots
    again = run_cli(monkeypatch, capsys, "changes")[1]
    assert again == tail


def test_sync_json_has_a_changes_object_and_the_first_sync_has_nothing_to_compare(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    World(monkeypatch)
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["changes"]["from"] is None
    assert doc["changes"]["to"]["id"] == 1 and doc["changes"]["worse"] is False

    code, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert code == 0 and "nothing changed" in out  # a second run the same day


def test_sync_exit_codes_3_beats_1_beats_0(cfg, monkeypatch, capsys, tmp_path, today):
    w = two_syncs(cfg, monkeypatch, capsys, tmp_path, today)
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert (
        code == 1
        and doc["changes"]["counts"]["google_lost"] == 1
        and doc["errors"] == []
    )

    today(2)
    w.lookup_fail = {"https://a.dev/b": 500}  # a failure, and nothing new got worse
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["changes"]["worse"] is False

    today(3)
    w.answers["https://a.dev/b"] = indexed(
        "https://a.dev/b", "Crawled - currently not indexed", "NEUTRAL"
    )
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["changes"]["worse"] is True  # both: 3 wins


def test_a_resumed_run_has_the_findings_of_the_pages_the_interrupted_run_inspected(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)

    sync_json(monkeypatch, capsys)
    assert google_places(tmp_path, 1) == set()

    today(1)
    w.forget()
    w.answers = {
        "https://a.dev/": indexed(
            "https://a.dev/", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    def stop_after_the_first(seconds):  # inspect_urls sleeps after saving each URL
        if len(w.inspected) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", stop_after_the_first)
    code, _, _ = sync_json(monkeypatch, capsys)
    assert code == 130

    # the interrupted run stored the values and the answer in one commit, and no finding: those come with the site
    assert not_indexed(tmp_path, 2) == {"a.dev/"}
    assert google_places(tmp_path, 2) == set()
    assert db(
        tmp_path,
        "SELECT url FROM inspection WHERE day=?",
        str(D0 + datetime.timedelta(days=1)),
    ) == [{"url": "https://a.dev/"}]

    monkeypatch.setattr(time, "sleep", lambda s: None)
    w.forget()
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert doc["resumed"] is True and doc["snapshot"] == 2
    assert "https://a.dev/" not in w.inspected  # not asked again, the old process had it
    assert not_indexed(tmp_path, 2) == {"a.dev/"}
    assert google_places(tmp_path, 2) == {"a.dev/"}  # worked out from the stored answer
    assert code == 1 and doc["changes"]["counts"]["google_lost"] == 1


def test_a_page_not_looked_up_keeps_the_previous_findings_with_its_values(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 1\n")
    w = World(monkeypatch)

    w.answers = {
        u: indexed(u, "Soft 404", "NEUTRAL")
        for u in ("https://a.dev/", "https://a.dev/a")
    }

    sync_json(monkeypatch, capsys)  # the budget lets one page through: "/"
    assert not_indexed(tmp_path, 1) == google_places(tmp_path, 1) == {"a.dev/"}

    today(1)
    w.forget()
    sync_json(
        monkeypatch, capsys
    )  # never inspected pages come first: "/a"; "/" is not asked again

    assert w.inspected == ["https://a.dev/a"]
    assert pages_of(tmp_path, 2)["/"]["g_checked"] == str(D0)
    assert (
        not_indexed(tmp_path, 2) == google_places(tmp_path, 2) == {"a.dev/", "a.dev/a"}
    )


def test_a_new_page_copies_the_values_of_the_row_it_copies_and_no_finding(tmp_path):
    conn = store.open_db(tmp_path)
    s1, _ = store.open_snapshot(conn, "2026-11-01T00:00:00Z")
    x = "https://a.dev/x"
    store.set_pages(conn, s1, "a.dev", {x: ""})
    store.update_page(conn, s1, x, g_indexed=0, g_checked="2026-11-01")

    keep = output.fnd("google-not-indexed", "warning", "Google", "a.dev/x", "s", "a")
    store.replace_findings(conn, s1, "a.dev", [keep])
    store.finish_snapshot(conn, s1, "2026-11-01T00:01:00Z")

    s2, _ = store.open_snapshot(conn, "2026-11-02T00:00:00Z")
    store.set_pages(conn, s2, "a.dev", {x: ""})
    store.set_pages(conn, s2, "a.dev", {x: ""})  # again (a resume)

    (row,) = store.pages(conn, s2)
    assert (row["g_indexed"], row["g_checked"]) == (0, "2026-11-01")
    assert store.get_findings(conn, s2) == []
    conn.close()


def test_sync_stores_the_hash_of_the_html_and_the_hreflang_of_each_page(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    sync_json(monkeypatch, capsys)

    rows = pages_of(tmp_path, 1)
    assert set(rows) == {"/", "/a", "/b"}
    hashes = {r["html_hash"] for r in rows.values()}
    assert len(hashes) == 3 and all(re.fullmatch(r"[0-9a-f]{16}", h) for h in hashes)
    assert json.loads(rows["/a"]["hreflang"]) == {"lang": "en", "links": []}

    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)
    assert {p: r["html_hash"] for p, r in pages_of(tmp_path, 2).items()} == {
        p: r["html_hash"] for p, r in rows.items()
    }  # the same pages, the same hashes


def test_an_engine_with_nothing_to_ask_again_is_up_to_date_and_bing_names_no_engine():
    g = {"known": True, "inspected": 0, "left": 0, "failed": 0}
    assert sync.google_cell(g) == sync.UP_TO_DATE
    assert sync.google_cell({**g, "inspected": 2}) == "2"
    assert sync.google_cell({**g, "known": False}) == "[unsure]no property[/]"

    b = {"known": True, "looked_up": 0, "left": 0, "failed": 0}
    assert sync.bing_cell(b) == sync.UP_TO_DATE
    assert sync.bing_cell({**b, "known": False}) == "[unsure]unknown[/]"
