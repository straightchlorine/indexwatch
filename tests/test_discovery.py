"""Collecting beyond the sitemaps: the URLs the traffic and the answers name, the inspections of them within the
daily budget they share with the pages, and the hosts that have Google traffic and are not tracked."""

import json

import pytest
from helpers import (
    D0,
    GErr,
    World,
    conf,
    db,
    fake_gsc,
    indexed,
    run_cli,
    sync_json,
)

from indexwatch import config, gather, store

pytestmark = pytest.mark.usefixtures("engines_connected")
PROP = "sc-domain:a.dev"


def known(tmp_path):
    return {
        r["url"]: r
        for r in db(tmp_path, "SELECT * FROM known_url WHERE property=?", PROP)
    }


def with_links(url, refs=(), canonical=None, state="Crawled - currently not indexed"):
    a = indexed(url, state, "NEUTRAL")
    idx = a["inspectionResult"]["indexStatusResult"]
    idx["referringUrls"] = list(refs)
    if canonical:
        idx["googleCanonical"] = canonical
    return a


def outside(w, impressions):
    """URLs of the site that no sitemap lists, with their impressions, in the traffic of the fake Google."""
    w.g_traffic = {"https://a.dev/a": (2, 10)}
    w.g_traffic.update(
        {f"https://a.dev/o{n}": (0, i) for n, i in enumerate(impressions)}
    )


# ---------------------------------------------------------------- what the traffic and the answers name
def test_the_traffic_names_urls_outside_the_sitemap_and_the_hosts_nobody_tracks(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_traffic = {
        "https://a.dev/a": (2, 10),
        "https://a.dev/b/": (1, 4),  # a page, written with a slash
        "https://a.dev/old": (0, 7),
        "https://a.dev/old?x=1": (0, 3),
        "https://other.dev/p": (1, 2),
        "https://other.dev/q": (0, 1),
    }

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0

    rows = known(tmp_path)
    assert sorted(rows) == ["https://a.dev/old", "https://a.dev/old?x=1"]
    assert (
        rows["https://a.dev/old"]["source"],
        rows["https://a.dev/old"]["impressions"],
    ) == (
        "search",
        7,
    )
    assert doc["untracked"] == [{"host": "other.dev", "property": PROP, "urls": 2}]

    (f,) = db(tmp_path, "SELECT * FROM finding WHERE code='google-host-untracked'")
    assert (f["host"], f["place"], f["severity"], f["source"]) == (
        "",
        "other.dev",
        "warning",
        "Google",
    )

    assert f["finding"] == (
        "2 URLs of other.dev have Google impressions in the last 28 days, but the host is not tracked"
    )
    assert f["action"] == 'track it: add [sites."other.dev"] to the config'
    assert json.loads(f["data"]) == {"property": PROP, "count": 2}

    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    assert [
        x["where"]
        for x in json.loads(out)["findings"]
        if x["code"] == "google-host-untracked"
    ] == ["other.dev"]


def test_sync_prints_the_untracked_host_and_the_property_not_read_keeps_it(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_traffic = {"https://a.dev/a": (2, 10), "https://other.dev/p": (1, 2)}

    _, out, _ = run_cli(monkeypatch, capsys, "sync")
    assert (
        'Not tracked\n  other.dev has 1 URL with Google impressions in the last 28 days; to track it add [sites."other.dev"] to the config'
        in out
    )

    today(1)
    w.g_traffic = None  # the traffic of the property cannot be read now
    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["untracked"] == [
        {"host": "other.dev", "property": PROP, "urls": 1}
    ]

    assert [
        r["place"]
        for r in db(
            tmp_path,
            "SELECT place FROM finding WHERE snapshot_id=2 AND code='google-host-untracked'",
        )
    ] == ["other.dev"]

    today(2)
    w.g_traffic = {
        "https://a.dev/a": (2, 10)
    }  # read, and nothing is left outside the tracked hosts
    assert sync_json(monkeypatch, capsys)[1]["untracked"] == []


def test_a_tracked_host_is_not_reported(cfg, monkeypatch, capsys, tmp_path, today):
    conf(cfg, tmp_path)
    w = World(monkeypatch, hosts=("a.dev", "other.dev"))
    w.g_traffic = {"https://a.dev/a": (2, 10), "https://other.dev/p": (1, 2)}
    assert sync_json(monkeypatch, capsys)[1]["untracked"] == []
    assert db(tmp_path, "SELECT * FROM finding WHERE code='google-host-untracked'") == []


def test_the_answers_name_urls_they_link_to_and_only_some_are_kept(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/a": with_links(
            "https://a.dev/a",
            refs=[
                "https://a.dev/linked",
                "https://a.dev/b",  # a page
                "https://github.com/x/y",  # not a tracked host
                "https://a.dev/s.xml",  # a sitemap
                "https://a.dev/c#top",  # a fragment
                "ftp://a.dev/f",
            ],
            canonical="https://a.dev/canon?x=1",
        )
    }

    sync_json(monkeypatch, capsys)
    assert {u: r["source"] for u, r in known(tmp_path).items()} == {
        "https://a.dev/linked": "link",
        "https://a.dev/canon?x=1": "link",
    }


def test_a_known_url_keeps_the_best_source_it_was_seen_from(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    w = World(monkeypatch)
    w.g_traffic = {"https://a.dev/a": (2, 10), "https://a.dev/linked": (0, 6)}
    w.answers = {
        "https://a.dev/a": with_links("https://a.dev/a", refs=["https://a.dev/linked"])
    }

    sync_json(monkeypatch, capsys)
    row = known(tmp_path)["https://a.dev/linked"]
    assert (row["source"], row["impressions"], row["first_seen"]) == (
        "search",
        6,
        str(D0),
    )


# ---------------------------------------------------------------- inspecting them, within the shared budget
def test_the_known_urls_get_half_of_the_calls_left_after_the_pages_most_impressions_first(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 10\n")
    w = World(monkeypatch)
    outside(w, [5, 9, 1, 7, 3])  # o1 9, o3 7, o0 5, o4 3, o2 1

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 0 and doc["errors"] == []  # what is left over is no failure
    assert w.inspected == [
        *(f"https://a.dev{p}" for p in ("/", "/a", "/b")),
        "https://a.dev/o1",
        "https://a.dev/o3",
        "https://a.dev/o0",
    ]  # 10 - 3 = 7 calls left, half of it

    g = doc["sites"][0]["google"]
    assert g["other"] == {
        "inspected": 3,
        "failed": 0,
        "left": 2,
        "stopped": "inspect_budget",
    }

    assert doc["skipped"] == [
        {
            "host": "a.dev",
            "what": "2 Google inspections of other URLs",
            "why": "inspect_budget",
        }
    ]
    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 6}]

    got = known(tmp_path)
    assert {u[-2:]: r["checked"] for u, r in got.items()} == {
        "o0": str(D0),
        "o1": str(D0),
        "o2": None,
        "o3": str(D0),
        "o4": None,
    }

    assert db(
        tmp_path, "SELECT count(*) AS n FROM inspection WHERE url LIKE '%/o%'"
    ) == [{"n": 3}]


def test_the_next_day_the_urls_never_checked_come_first_then_the_oldest(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 10\n")
    w = World(monkeypatch)
    outside(w, [5, 9, 1, 7, 3])
    sync_json(monkeypatch, capsys)

    today(1)
    w.forget()
    sync_json(monkeypatch, capsys)
    assert (
        w.inspected[3:]
        == [  # the two never checked (the most impressions first), then the most of the rest
            "https://a.dev/o4",
            "https://a.dev/o2",
            "https://a.dev/o1",
        ]
    )


def test_fresh_does_not_lift_the_limit_of_the_known_urls(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 10\n")
    w = World(monkeypatch)
    outside(w, [5, 9, 1, 7, 3])
    sync_json(monkeypatch, capsys)  # 3 pages and 3 other URLs: 6 calls

    w.forget()
    sync_json(
        monkeypatch, capsys, "--fresh"
    )  # the pages again, within the 4 calls the ledger has left: 9 in all, 1 left

    assert w.inspected == [f"https://a.dev{p}" for p in ("/", "/a", "/b")]
    assert db(tmp_path, "SELECT calls FROM inspect_calls") == [{"calls": 9}]


def test_a_url_that_failed_goes_last_and_a_url_that_became_a_page_is_not_asked_for(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path, "inspect_budget = 7\n")
    w = World(monkeypatch)
    outside(w, [9, 5, 1])  # o0 fails
    w.answers = {"https://a.dev/o0": GErr(400, b"no")}

    store.note_urls(  # a page the traffic named before it was in a sitemap
        conn := store.open_db(tmp_path / "data"),
        PROP,
        [("https://a.dev/a", "a.dev", "import", None)],
        str(D0),
    )
    conn.commit()
    conn.close()

    code, doc, _ = sync_json(monkeypatch, capsys)
    assert code == 3 and doc["sites"][0]["google"]["other"]["failed"] == 1
    assert doc["errors"] and "1 of 5 failed" in doc["errors"][0]
    assert w.inspected.count("https://a.dev/a") == 1
    assert w.inspected[3:] == [
        "https://a.dev/o0",
        "https://a.dev/o1",
    ]  # 7 - 3 = 4 left, half

    today(1)
    w.forget()
    w.answers = {}
    sync_json(monkeypatch, capsys)
    assert w.inspected[3:] == [
        "https://a.dev/o2",
        "https://a.dev/o1",
    ]  # never checked, then o1; o0 failed
    assert known(tmp_path)["https://a.dev/o0"]["checked"] is None


def test_a_known_url_that_differs_from_a_page_by_a_slash_is_no_url_outside_the_sitemap(
    cfg, monkeypatch, capsys, tmp_path, today
):
    conf(cfg, tmp_path)
    conn = store.open_db(tmp_path / "data")
    store.note_urls(  # an import named the page with a slash, and its answer is older than a day
        conn,
        PROP,
        [
            ("https://a.dev/a/", "a.dev", "import", None),
            ("https://a.dev/z", "a.dev", "import", None),
        ],
        str(D0),
    )

    for u in ("https://a.dev/a/", "https://a.dev/z"):
        store.save_answer(
            conn,
            u,
            str(D0),
            PROP,
            indexed(u, "Crawled - currently not indexed", "NEUTRAL"),
        )
        store.url_checked(conn, PROP, u, str(D0))

    conn.commit()
    conn.close()

    w = World(monkeypatch)
    w.answers = {
        "https://a.dev/z": indexed(
            "https://a.dev/z", "Crawled - currently not indexed", "NEUTRAL"
        )
    }

    today(1)
    sync_json(monkeypatch, capsys, "--fresh")
    assert (
        "https://a.dev/a/" not in w.inspected
    )  # it is the page /a, which was asked about

    places = {
        r["place"]
        for r in db(
            tmp_path, "SELECT place FROM finding WHERE code='google-urls-not-indexed'"
        )
    }
    assert places == {"a.dev/z"}  # only the URL that is no page


def test_inspect_known_counts_every_call_and_stops_at_the_quota(
    cfg, tmp_path, monkeypatch, today
):
    cfg("")
    config.TODAY = D0
    conn = store.open_db(tmp_path / "data")
    urls = [f"https://a.dev/o{n}" for n in range(4)]
    store.note_urls(conn, PROP, [(u, "a.dev", "search", 1) for u in urls], str(D0))

    quota = GErr(403, b'{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
    calls = fake_gsc(
        monkeypatch,
        [
            indexed(urls[0])["inspectionResult"] and indexed(urls[0]),
            GErr(400, b"x"),
            quota,
        ],
    )

    got = gather.inspect_known(conn, PROP, urls, 3)
    assert calls == urls[:3]
    assert (got["inspected"], got["failed"], got["stopped"]) == (
        {urls[0]},
        {urls[1]},
        "quota spent",
    )

    assert set(got["answers"]) == {urls[0]}
    assert (
        store.inspect_calls(conn, str(D0), PROP) == 2
    )  # the call the quota refused is no call

    rows = {k["url"]: k for k in store.known_urls(conn, PROP)}
    assert (
        rows[urls[0]]["checked"],
        rows[urls[1]]["checked"],
        rows[urls[1]]["tried"],
    ) == (
        str(D0),
        None,
        str(D0),
    )

    assert store.answers(conn, [(urls[0], str(D0)), (urls[1], str(D0))]).keys() == {
        urls[0]
    }

    again = gather.inspect_known(conn, PROP, urls[3:], 0)
    assert (again["inspected"], again["stopped"]) == (set(), "inspect_budget")
    conn.close()


def test_inspect_known_says_the_budget_stopped_it_only_when_urls_are_left(
    cfg, tmp_path, monkeypatch, today
):
    cfg("")
    config.TODAY = D0
    conn = store.open_db(tmp_path / "data")
    urls = [f"https://a.dev/o{n}" for n in range(3)]
    store.note_urls(conn, PROP, [(u, "a.dev", "search", 1) for u in urls], str(D0))
    fake_gsc(monkeypatch, [indexed(urls[0]), indexed(urls[1]), indexed(urls[2])])

    exact = gather.inspect_known(conn, PROP, urls[:2], 2)  # as many urls as calls
    assert (exact["stopped"], len(exact["inspected"])) == (None, 2)

    short = gather.inspect_known(conn, PROP, urls, 2)
    assert (short["stopped"], len(short["inspected"])) == ("inspect_budget", 2)
    assert gather.inspect_known(conn, PROP, [], 0)["stopped"] is None
    conn.close()
