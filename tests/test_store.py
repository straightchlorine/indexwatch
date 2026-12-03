"""The history database at schema version 3: migrations from older files, the in-memory read of an old file,
findings with extra keys, the Google answers, the known URLs and the imported reports."""

import sqlite3

import pytest
from helpers import PAGE_COLS, V1_SCHEMA, V2_SCHEMA

from indexwatch import output, store

T = "2026-11-01T08:00:00Z"
NEW_TABLES = {"inspection", "known_url", "report", "report_row", "report_url"}


def old_database(folder, schema):
    """A history.db as an older version wrote it: a finished snapshot with one page and one finding."""
    folder.mkdir()
    raw = sqlite3.connect(folder / "history.db")
    raw.executescript(schema)

    raw.execute("INSERT INTO snapshot(started, finished) VALUES (?, ?)", (T, T))
    raw.execute("INSERT INTO site VALUES (1, 'a.dev', '{\"pages\": 1}')")
    if (
        schema == V1_SCHEMA
    ):  # version 1 kept the day's failed inspections in a row of its own
        raw.execute(
            "INSERT INTO site VALUES (1, 'b.dev', "
            '\'{"google": {"failed_today": {"day": "2026-11-01", "count": 2}}}\')'
        )
    raw.execute(
        "INSERT INTO page(snapshot_id, url, host, title) VALUES (1, 'https://a.dev/', 'a.dev', 'T')"
    )
    raw.execute(
        "INSERT INTO finding VALUES (1, 'title-length', 'info', 'Page', 'a.dev', 'a.dev/', 'f', 'a')"
    )

    raw.commit()
    raw.close()


def shape(conn):
    """{table: [(column, type, notnull, default)]} of the tables, to compare a migrated file with a new one."""
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]

    return {
        n: [tuple(r)[1:5] for r in conn.execute(f"PRAGMA table_info({n})")]
        for n in names
    }


@pytest.mark.parametrize("schema", [V1_SCHEMA, V2_SCHEMA])
def test_an_older_file_is_migrated_and_keeps_its_rows(tmp_path, schema):
    old_database(tmp_path / "data", schema)
    conn = store.open_db(tmp_path / "data")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.VERSION == 3
    page = store.pages(conn, 1)[0]

    assert (
        page["title"] == "T" and page["html_hash"] is None and page["hreflang"] is None
    )
    assert [f["code"] for f in store.get_findings(conn, 1)] == ["title-length"]
    assert store.get_findings(conn, 1)[0].keys() == {*store.FINDING_KEYS}
    assert NEW_TABLES <= set(shape(conn))
    fresh = store.open_db(tmp_path / "fresh")
    assert shape(conn) == shape(
        fresh
    )  # the migration and a new file make the same tables
    assert [r[1] for r in conn.execute("PRAGMA table_info(page)")] == [*PAGE_COLS]
    assert "inspect_calls" in shape(conn)
    assert store.sites(conn, 1) == {
        "a.dev": {"pages": 1}
    }  # the half-written row is no site

    assert store.inspect_calls(conn, T[:10], "sc-domain:a.dev") == 0
    store.count_inspect_call(conn, T[:10], "sc-domain:a.dev")
    conn.commit()
    conn.close()
    fresh.close()

    conn = store.open_db(tmp_path / "data")  # opened again: nothing is done twice
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert store.inspect_calls(conn, T[:10], "sc-domain:a.dev") == 1
    conn.close()


@pytest.mark.parametrize(("schema", "version"), [(V1_SCHEMA, 1), (V2_SCHEMA, 2)])
def test_an_older_file_is_read_as_a_migrated_copy_and_stays_unchanged(
    tmp_path, schema, version
):
    folder = tmp_path / "data"
    old_database(folder, schema)
    before = (folder / "history.db").read_bytes()
    conn = store.open_ro(folder)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert [s["id"] for s in store.snapshots(conn)] == [1]
    assert store.sites(conn, 1) == {"a.dev": {"pages": 1}}  # the copy is migrated too
    assert "inspect_calls" in shape(conn)
    assert store.pages(conn, 1)[0]["hreflang"] is None
    assert store.known_urls(conn) == [] and store.reports(conn) == []

    conn.execute(
        "INSERT INTO tracked VALUES ('x.dev')"
    )  # the copy is in memory: no effect on the file
    conn.close()
    assert (folder / "history.db").read_bytes() == before

    raw = sqlite3.connect(folder / "history.db")
    assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    assert NEW_TABLES.isdisjoint(shape(raw))
    assert ("inspect_calls" in shape(raw)) == (version == 2)
    assert not (folder / "history.db-wal").exists()
    raw.close()


def test_a_current_file_is_opened_read_only_as_it_is(tmp_path):
    store.open_db(tmp_path).close()
    conn = store.open_ro(tmp_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("INSERT INTO tracked VALUES ('x.dev')")
    conn.close()


@pytest.mark.parametrize(
    ("dropped", "missing"),
    [
        (None, "finding, page, site"),
        ("inspect_calls", "inspect_calls"),
        ("known_url", "known_url"),
    ],
)
def test_a_file_without_its_tables_is_damaged_not_migrated(tmp_path, dropped, missing):
    folder = tmp_path / "data"
    if dropped:
        conn = store.open_db(folder)
        conn.execute(f"DROP TABLE {dropped}")
        conn.commit()
        conn.close()
    else:  # a version 1 file with one table of its own
        folder.mkdir()
        raw = sqlite3.connect(folder / "history.db")
        raw.execute("CREATE TABLE snapshot(id INTEGER)")
        raw.execute("PRAGMA user_version = 1")
        raw.close()

    for opener in (store.open_db, store.open_ro):
        with pytest.raises(store.StoreError, match=f"damaged .no table {missing}"):
            opener(folder)


# ---------------------------------------------------------------- findings with extra keys
def test_the_extra_keys_of_a_finding_round_trip_in_data(tmp_path):
    conn = store.open_db(tmp_path)
    snap, _ = store.open_snapshot(conn, T)

    plain = output.fnd("title-length", "info", "Page", "a.dev/p", "f", "a")
    rich = {
        **output.fnd("google-not-indexed", "warning", "Google", "a.dev/q", "g", "b"),
        "detail": "d",
        "link": "https://search.google.com/x?a=1",
        "count": 3,
        "examples": [{"where": "a.dev/q", "detail": "d", "link": None}],
        "under": "google-sitemap-unsubmitted a.dev/s.xml",
        "members": ["a.dev/q"],
    }

    store.replace_findings(conn, snap, "a.dev", [plain, rich])
    got = store.get_findings(conn, snap, "a.dev")

    assert got[0] == plain and list(got[0]) == list(store.FINDING_KEYS)
    assert "members" not in got[1] and list(got[1])[:6] == list(store.FINDING_KEYS)
    assert {k: v for k, v in got[1].items() if k not in plain} == {
        k: v for k, v in rich.items() if k not in plain and k != "members"
    }
    assert (
        conn.execute("SELECT data FROM finding ORDER BY rowid").fetchall()[0][0] == "{}"
    )
    conn.close()


def test_a_carried_site_keeps_the_extra_keys_of_its_findings(tmp_path):
    conn = store.open_db(tmp_path)
    s1, _ = store.open_snapshot(conn, T)
    store.put_site(conn, s1, "a.dev", {"pages": 0})
    f = {
        **output.fnd("google-not-indexed", "info", "Google", "a.dev/t/{slug}", "x", "y"),
        "count": 7,
    }
    store.replace_findings(conn, s1, "a.dev", [f])
    store.finish_snapshot(conn, s1, T)
    s2, _ = store.open_snapshot(conn, "2026-11-02T08:00:00Z")

    assert store.carry_site(conn, s2, "a.dev", {"why": "test"}) == s1
    assert store.get_findings(conn, s2, "a.dev") == [f]
    conn.close()


def test_a_new_page_row_is_a_copy_of_the_urls_latest_earlier_row(tmp_path):
    conn = store.open_db(tmp_path)
    x, y = "https://a.dev/x", "https://a.dev/y"
    s1, _ = store.open_snapshot(conn, T)
    store.set_pages(conn, s1, "a.dev", {x: "2026-01-01"})
    store.update_page(
        conn,
        s1,
        x,
        g_state="indexed",
        g_indexed=0,
        g_checked="2026-11-01",
        title="T",
        html_hash="abc",
        hreflang='{"lang": "en", "links": []}',
    )
    keep = output.fnd("google-not-indexed", "warning", "Google", "a.dev/x", "s", "a")
    store.replace_findings(conn, s1, "a.dev", [keep])
    store.finish_snapshot(conn, s1, T)

    s2, resumed = store.open_snapshot(conn, "2026-11-02T08:00:00Z")
    assert (s2, resumed) == (2, False)
    store.set_pages(conn, s2, "a.dev", {})  # the page leaves the sitemap
    store.finish_snapshot(conn, s2, "x")

    s3, _ = store.open_snapshot(conn, "2026-11-03T08:00:00Z")
    store.set_pages(conn, s3, "a.dev", {x: "2026-11-02", y: ""})
    store.set_pages(conn, s3, "a.dev", {x: "2026-11-02", y: ""})  # again (a resume)
    rows = {r["url"]: dict(r) for r in store.pages(conn, s3)}

    assert set(rows) == {x, y}
    assert (rows[x]["g_state"], rows[x]["g_indexed"], rows[x]["g_checked"]) == (
        "indexed",
        0,
        "2026-11-01",
    )
    assert rows[x]["title"] == "T" and rows[x]["html_hash"] == "abc"
    assert rows[x]["hreflang"] == '{"lang": "en", "links": []}'
    assert rows[x]["lastmod"] == "2026-11-02"  # the sitemap's value, not the copy's
    assert rows[y]["g_checked"] is None
    assert store.get_findings(conn, s3) == []
    assert store.pages(conn, s2) == []

    with pytest.raises(ValueError):
        store.update_page(conn, s3, x, nope="evil")
    conn.close()


# ---------------------------------------------------------------- the Google answers and the budget
def test_answers_are_kept_per_url_and_day(tmp_path):
    conn = store.open_db(tmp_path)
    a1 = {"indexStatusResult": {"coverageState": "Submitted and indexed"}}
    a2 = {"indexStatusResult": {"coverageState": "Crawled – currently not indexed"}}
    store.save_answer(conn, "https://a.dev/", "2026-11-01", "sc-domain:a.dev", a1)
    store.save_answer(conn, "https://a.dev/", "2026-11-02", "sc-domain:a.dev", a2)
    store.save_answer(conn, "https://a.dev/b", "2026-11-02", "sc-domain:a.dev", a1)

    got = store.answers(
        conn,
        [
            ("https://a.dev/", "2026-11-01"),
            ("https://a.dev/b", "2026-11-02"),
            ("https://a.dev/c", "2026-11-02"),
        ],
    )
    assert got == {"https://a.dev/": a1, "https://a.dev/b": a1}

    store.save_answer(
        conn, "https://a.dev/", "2026-11-02", "sc-domain:a.dev", a1
    )  # replaces that day's

    assert store.answers(conn, [("https://a.dev/", "2026-11-02")]) == {
        "https://a.dev/": a1
    }
    assert store.answers(conn, []) == {}
    conn.close()


def test_answers_asks_for_many_keys_in_few_queries_and_the_later_key_of_a_url_wins(
    tmp_path, monkeypatch
):
    conn = store.open_db(tmp_path)
    monkeypatch.setattr(store, "ANSWER_BATCH", 4)
    keys = []
    for n in range(10):
        url = f"https://a.dev/{n}"
        store.save_answer(conn, url, "2026-11-01", "sc-domain:a.dev", {"n": n})
        keys.append((url, "2026-11-01"))

    store.save_answer(
        conn, "https://a.dev/0", "2026-11-02", "sc-domain:a.dev", {"n": "later"}
    )
    queries = []
    conn.set_trace_callback(queries.append)
    got = store.answers(
        conn,
        [*keys, ("https://a.dev/x", "2026-11-01"), ("https://a.dev/0", "2026-11-02")],
    )
    conn.set_trace_callback(None)

    assert len(queries) == 3  # 12 keys in batches of 4, not a query for each
    assert got == {
        **{f"https://a.dev/{n}": {"n": n} for n in range(1, 10)},
        "https://a.dev/0": {"n": "later"},
    }
    assert store.answers(conn, iter(keys[:2])) == {
        "https://a.dev/0": {"n": 0},
        "https://a.dev/1": {"n": 1},
    }
    conn.close()


def test_the_inspection_ledger_counts_per_day_and_property_and_the_budget_is_what_is_left(
    tmp_path,
):
    conn = store.open_db(tmp_path)
    a, b = "sc-domain:a.dev", "sc-domain:b.dev"
    assert store.inspect_calls(conn, "2026-11-01", a) == 0
    assert store.calls_left(conn, "2026-11-01", a, 5) == 5

    for day, prop in (
        ("2026-11-01", a),
        ("2026-11-01", a),
        ("2026-11-01", b),
        ("2026-11-02", a),
    ):
        store.count_inspect_call(conn, day, prop)
    conn.commit()

    cells = [("2026-11-01", a), ("2026-11-01", b), ("2026-11-02", a), ("2026-11-02", b)]
    assert [store.inspect_calls(conn, d, p) for d, p in cells] == [2, 1, 1, 0]
    assert [store.calls_left(conn, d, p, 5) for d, p in cells] == [3, 4, 4, 5]

    store.count_inspect_call(conn, "2026-11-01", a)
    conn.rollback()  # the caller commits it with the page row, so it goes with it
    assert store.inspect_calls(conn, "2026-11-01", a) == 2

    for _ in range(4):
        store.count_inspect_call(conn, "2026-11-01", a)
    assert store.calls_left(conn, "2026-11-01", a, 5) == 0  # never negative
    conn.close()


# ---------------------------------------------------------------- the known URLs
def test_note_urls_keeps_the_first_seen_and_the_best_source(tmp_path):
    conn = store.open_db(tmp_path)
    p = "sc-domain:a.dev"
    store.note_urls(conn, p, [("https://a.dev/x", "a.dev", "link", None)], "2026-11-01")
    store.note_urls(conn, p, [("https://a.dev/x", "a.dev", "search", 12)], "2026-11-02")
    store.note_urls(conn, p, [("https://a.dev/x", "a.dev", "link", None)], "2026-11-03")
    (row,) = store.known_urls(conn, p)

    assert (row["source"], row["first_seen"], row["last_seen"], row["impressions"]) == (
        "search",
        "2026-11-01",
        "2026-11-03",
        12,
    )
    assert row["checked"] is None and row["tried"] is None

    store.note_urls(conn, p, [("https://a.dev/x", "a.dev", "import", 5)], "2026-11-04")
    assert store.known_urls(conn, p)[0]["source"] == "import"
    assert store.known_urls(conn, p)[0]["impressions"] == 5
    conn.close()


def test_note_urls_ignores_new_urls_at_the_cap_but_updates_old_ones(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(store, "DISCOVER_MAX", 3)
    conn = store.open_db(tmp_path)
    p, q = "sc-domain:a.dev", "sc-domain:b.dev"
    rows = [(f"https://a.dev/{n}", "a.dev", "link", None) for n in range(5)]
    store.note_urls(conn, p, rows, "2026-11-01")
    assert [r["url"] for r in store.known_urls(conn, p)] == [
        f"https://a.dev/{n}" for n in range(3)
    ]

    store.note_urls(
        conn,
        p,
        [
            ("https://a.dev/1", "a.dev", "search", 9),
            ("https://a.dev/9", "a.dev", "search", 9),
        ],
        "2026-11-02",
    )
    got = {r["url"]: r for r in store.known_urls(conn, p)}
    assert len(got) == 3 and got["https://a.dev/1"]["impressions"] == 9

    store.note_urls(conn, q, [("https://b.dev/0", "b.dev", "link", None)], "2026-11-02")
    assert len(store.known_urls(conn, q)) == 1  # the cap is per property
    conn.close()


def test_known_urls_filter_and_the_checked_and_tried_days(tmp_path):
    conn = store.open_db(tmp_path)
    p = "sc-domain:a.dev"
    store.note_urls(
        conn,
        p,
        [
            ("https://a.dev/x", "a.dev", "link", None),
            ("https://blog.a.dev/y", "blog.a.dev", "link", None),
        ],
        "2026-11-01",
    )

    assert [r["url"] for r in store.known_urls(conn, hosts={"blog.a.dev"})] == [
        "https://blog.a.dev/y"
    ]
    assert (
        len(store.known_urls(conn)) == 2
        and store.known_urls(conn, "sc-domain:z.dev") == []
    )

    store.url_tried(conn, p, "https://a.dev/x", "2026-11-02")
    row = store.known_urls(conn, p, {"a.dev"})[0]
    assert row["tried"] == "2026-11-02" and row["checked"] is None

    store.url_checked(conn, p, "https://a.dev/x", "2026-11-03")
    row = store.known_urls(conn, p, {"a.dev"})[0]
    assert row["tried"] == row["checked"] == "2026-11-03"
    conn.close()


# ---------------------------------------------------------------- the imported reports
def meta(digest="d1", **kw):
    return {
        "property": "sc-domain:a.dev", "kind": "overview", "reason": None, "digest": digest, "file": "x.zip",
        "exported": "2026-11-27", "through": "2026-11-23", "imported": T,
        "chart": {"columns": ["Date", "Not indexed"], "rows": [["2026-11-23", 5]]}, **kw,
    }  # fmt: skip


def test_a_report_round_trips_and_its_digest_is_unique(tmp_path):
    conn = store.open_db(tmp_path)
    rows = [
        {"reason": "Excluded by 'noindex' tag", "source": "Website", "validation": "Not Started", "pages": 8699, "critical": True},
        {"reason": "Page with redirect", "source": "Website", "validation": None, "pages": None, "critical": False},
    ]  # fmt: skip
    rid = store.add_report(conn, meta(), rows, [])

    assert isinstance(rid, int)
    assert (
        store.add_report(conn, meta(file="again.zip"), rows, []) is None
    )  # same digest: nothing written
    assert conn.execute("SELECT count(*) FROM report").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM report_row").fetchone()[0] == 2

    got = store.report_by_digest(conn, "d1")
    assert (
        got["id"] == rid
        and got["file"] == "x.zip"
        and got["chart"]["rows"] == [["2026-11-23", 5]]
    )
    assert store.report_by_digest(conn, "nope") is None
    assert store.report_rows(conn, rid) == [
        {**rows[0], "critical": 1},
        {**rows[1], "critical": 0},
    ]

    with pytest.raises(sqlite3.IntegrityError):  # the table itself says so too
        conn.execute(
            "INSERT INTO report(property, kind, digest, file, exported, imported, chart) VALUES ('p', 'k', 'd1', 'f', 'e', 'i', '{}')"
        )
    conn.close()


def test_reports_come_newest_export_first_and_can_be_filtered(tmp_path):
    conn = store.open_db(tmp_path)
    a = store.add_report(conn, meta("a", exported="2026-11-20"), [], [])
    b = store.add_report(conn, meta("b", exported="2026-11-27"), [], [])
    c = store.add_report(
        conn, meta("c", kind="drilldown", reason="Soft 404", exported="2026-11-25"), [],
        [("https://a.dev/z", "2026-11-21"), ("https://a.dev/y", None)],
    )  # fmt: skip
    d = store.add_report(
        conn, meta("d", property="sc-domain:b.dev", exported="2026-11-30"), [], []
    )

    assert [r["id"] for r in store.reports(conn)] == [d, b, c, a]
    assert [r["id"] for r in store.reports(conn, "sc-domain:a.dev")] == [b, c, a]
    assert [r["id"] for r in store.reports(conn, "sc-domain:a.dev", "drilldown")] == [c]
    assert store.reports(conn, kind="overview")[0]["id"] == d
    assert store.report_urls(conn, c) == [
        {"url": "https://a.dev/y", "last_crawled": None},
        {"url": "https://a.dev/z", "last_crawled": "2026-11-21"},
    ]
    assert store.report_urls(conn, a) == []
    conn.close()
