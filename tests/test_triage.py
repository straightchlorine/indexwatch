import contextlib
import json
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest
from helpers import (
    FIX,
    HTMLH,
    T2,
    T3,
    conf,
    fake_net,
    good_page,
    no_network,
    put_snapshot,
    run_cli,
    serve,
    urlset,
    world,
)

from indexwatch import diagnosis, store, triage

pytestmark = pytest.mark.usefixtures("engines_connected")


def fnd(code, where, source="Page", **kw):
    return {
        "code": code,
        "where": where,
        "severity": "warning",
        "source": source,
        "finding": "x",
        **kw,
    }


def grp(code, *wheres, source="Page", reason="", site="a.test", detail=None):
    members = [{"where": w, "detail": detail} for w in wheres]
    return {
        "site": site,
        "code": code,
        "severity": "warning",
        "source": source,
        "reason": reason,
        "pattern": "/",
        "count": len(wheres),
        "examples": members[:3],
        "members": members,
        "action": "do it",
    }


def live(*findings, host="a.test", **kw):
    """The live document of one site, complete unless `kw` says otherwise."""
    site = {
        "site": f"https://{host}",
        "reachable": True,
        "complete": True,
        "pages_read": set(),
        "findings": list(findings),
        **kw,
    }
    return {"sites": [site]}


def status(*hosts, bing_unknown=(), days=0):
    finished = datetime.now(UTC) - timedelta(days=days)
    return {
        "snapshot": {"id": 1, "finished": finished.strftime(store.STAMP)},
        "through": {"google": "2026-01-01"},
        "sites": [
            {
                "host": h,
                "pages": 3,
                "google_indexed": 1,
                "google_looked_up": 3,
                "bing_known": 2,
                "bing_looked_up": 3,
            }
            for h in hosts
        ],
        "bing_unknown": [{"url": u} for u in bing_unknown],
    }


def rows_of(d, host="a.test"):
    (site,) = [s for s in d["sites"] if s["host"] == host]
    return {r["code"]: r for r in site["rows"]}


def labelled(groups, checked, findings=(), host="a.test"):
    issues = {"findings": list(findings), "groups": groups}
    return rows_of(triage.triage_doc(status(host), issues, {}, checked), host)


def test_each_group_is_labelled_against_the_live_check():
    findings = [
        fnd(
            "google-not-indexed",
            "a.test/c",
            "Google",
            finding="URL is unknown to Google",
        )
    ]
    groups = [
        grp("h1-count", "a.test/", "a.test/b"),
        grp("shell", "a.test/"),
        grp("google-not-indexed", "a.test/c", source="Google"),
    ]

    d = triage.triage_doc(
        status("a.test", bing_unknown=["https://a.test/c"], days=19),
        {"findings": findings, "groups": groups},
        {},
        live(fnd("h1-count", "a.test/"), fnd("og-missing", "a.test/")),
    )

    assert {k: (r["state"], r["decision"]) for k, r in rows_of(d).items()} == {
        "h1-count": ("LIVE 1, FIXED 1", "FIX-REPO"),
        "shell": ("FIXED", "IGNORE"),
        "google-not-indexed": ("ENGINE", "BY-HAND"),
        "og-missing": ("NEW", "FIX-REPO"),
        "bing-unknown": ("ENGINE", "WAIT"),
    }

    assert d["snapshot"]["age_days"] == 19
    assert "OLD: run `indexwatch sync`" in triage.triage_lines(d)[1]
    assert d["labels"] == {"LIVE": 1, "FIXED": 1, "NEW": 1, "ENGINE": 2, "SNAPSHOT": 0}
    assert d["to_do"] == 3  # h1-count, og-missing, google-not-indexed


def test_only_what_an_incomplete_check_has_read_is_called_fixed():
    groups = [
        grp("h1-count", "a.test/a", "a.test/b", "a.test/c"),
        grp("title-duplicate", "a.test: Same title"),
        grp("api-status", "a.test/c"),
        grp("shell", "a.test/c"),
    ]
    rows = labelled(
        groups,
        live(
            fnd("h1-count", "a.test/a"),
            complete=False,
            pages_read={"a.test/a", "a.test/c"},
        ),
    )

    assert rows["h1-count"]["state"] == "LIVE 1, SNAPSHOT 1, FIXED 1"
    assert (
        rows["title-duplicate"]["state"] == "SNAPSHOT"
    )  # it may involve the page not read
    assert rows["title-duplicate"]["decision"] == "FIX-REPO"
    assert (
        rows["api-status"]["state"] == "SNAPSHOT"
    )  # found by a host check, not on the page
    assert rows["shell"]["state"] == "FIXED"


def test_a_page_newly_hit_by_a_known_problem_is_a_new_row():
    d = triage.triage_doc(
        status("a.test"),
        {"findings": [], "groups": [grp("h1-count", "a.test/a")]},
        {},
        live(fnd("h1-count", "a.test/a"), fnd("h1-count", "a.test/b")),
    )

    rows = d["sites"][0]["rows"]
    assert [(r["state"], r["count"], r["example"]) for r in rows] == [
        ("LIVE", 1, "a.test/a"),
        ("NEW", 1, "a.test/b"),
    ]


def test_a_finding_about_the_whole_site_is_live_or_fixed():
    group = grp("og-image-missing", "a.test")

    assert labelled([group], live(fnd("og-image-missing", "a.test")))[
        "og-image-missing"
    ]["state"] == ("LIVE")
    assert labelled([group], live())["og-image-missing"]["state"] == "FIXED"


def test_a_host_with_a_port_is_matched_with_its_port():
    host = "localhost:8000"
    rows = labelled(
        [grp("shell", f"{host}/a", site=host)],
        live(fnd("shell", f"{host}/a"), host=host),
        host=host,
    )
    assert rows["shell"]["state"] == "LIVE"


def test_each_site_has_its_own_rows_and_the_changes_are_listed():
    changes = {
        "counts": {"google_lost": 1, "bing_lost": 0, "total": 1},
        "sites": [{"host": "b.test", "google_lost": [{"url": "https://b.test/x"}]}],
    }
    d = triage.triage_doc(
        status("a.test", "b.test"),
        {
            "findings": [],
            "groups": [
                grp("shell", "a.test/a"),
                grp("h1-count", "b.test/b", site="b.test"),
            ],
        },
        changes,
        live(fnd("shell", "a.test/a")),
    )

    assert {s["host"]: (s["checked"], len(s["rows"])) for s in d["sites"]} == {
        "a.test": (True, 1),
        "b.test": (False, 1),
    }
    assert rows_of(d, "b.test")["h1-count"]["state"] == "SNAPSHOT"
    assert d["changes"] == {
        "counts": {"google_lost": 1},
        "lost": [{"host": "b.test", "kind": "google_lost", "url": "https://b.test/x"}],
    }

    text = "\n".join(triage.triage_lines(d))
    assert "a.test  pages 3, Google indexed 1/3, Bing known 2/3\n" in text
    assert "Bing known 2/3  (no live check)" in text
    assert "  b.test: google_lost https://b.test/x" in text


HOME = """<head><link rel="alternate" href="/feed"></head>
<a href="/about/">About</a> <a href=/unquoted>x</a> <a href="docs/caf%C3%A9">x</a>
<a href="/list?page=2">x</a> <a href="https://other.test/api">x</a> <a href="http://[">x</a>"""


@pytest.mark.parametrize(
    "path, said",
    [
        ("/about", "the claim is WRONG: the home page links it"),
        ("/unquoted/", "the claim is WRONG: the home page links it"),
        ("/docs/café", "the claim is WRONG: the home page links it"),
        ("/list?page=2", "the claim is WRONG: the home page links it"),
        ("/list", "the home page's HTML does not link it"),
        ("/api", "the home page's HTML does not link it"),  # a link to another site
        (
            "/feed",
            "the home page's HTML does not link it",
        ),  # a <link>, no link of the page
    ],
)
def test_a_single_referrer_claim_is_checked_against_the_home_page(
    monkeypatch, path, said
):
    fake_net(
        monkeypatch, {"https://a.test/": (200, "https://www.a.test/", {}, HOME)}
    )  # its relative links are on www
    detail = f"{diagnosis.GOOGLE_NAMES} /b as linking here"
    group = grp("google-not-indexed", f"a.test{path}", source="Google", detail=detail)

    assert labelled([group], live())["google-not-indexed"]["links"] == said


def test_the_links_of_the_home_page_follow_its_base(monkeypatch):
    page = '<head><base href="/en/"></head><a href="about">x</a>'
    fake_net(monkeypatch, {"https://a.test/": (200, {}, page)})

    links = triage.home_links("https://a.test", {})

    assert links == {"/en/about"}


def test_the_home_page_is_not_read_without_a_live_check(monkeypatch):
    no_network(monkeypatch)
    detail = f"{diagnosis.GOOGLE_NAMES} /b as linking here"
    group = grp("google-not-indexed", "a.test/about", source="Google", detail=detail)

    rows = labelled([group], None)

    assert rows["google-not-indexed"]["links"] == "home page not fetched: UNVERIFIED"


def test_a_home_page_that_does_not_answer_leaves_the_claim_unverified(monkeypatch):
    fake_net(monkeypatch, {"https://a.test/": (503, {}, HOME)})
    detail = f"{diagnosis.GOOGLE_NAMES} /b as linking here"
    group = grp("google-not-indexed", "a.test/about", source="Google", detail=detail)

    rows = labelled([group], live())

    assert rows["google-not-indexed"]["links"] == "home page not fetched: UNVERIFIED"


def test_a_claim_that_holds_for_part_of_a_group_names_its_pages(monkeypatch):
    fake_net(monkeypatch, {"https://a.test/": (200, {}, HOME)})
    detail = f"{diagnosis.GOOGLE_NAMES} /b as linking here"
    group = grp("google-not-indexed", "a.test/about", "a.test/x", source="Google")
    group["members"][1]["detail"] = detail
    group["members"].append({"where": "a.test/unquoted", "detail": detail})

    assert labelled([group], live())["google-not-indexed"]["links"] == (
        "the home page's HTML does not link it (1 of 3: /x); "
        "the claim is WRONG: the home page links it (1 of 3: /unquoted)"
    )


@pytest.mark.parametrize(
    "code, reason, text, want",
    [
        ("google-urls-not-indexed", "Crawled - currently not indexed", "", "WAIT"),
        (
            "google-urls-not-indexed",
            "Alternate page with proper canonical tag",
            "",
            "IGNORE",
        ),
        ("google-urls-not-indexed", "Excluded by 'noindex' tag", "", "ASK-OWNER"),
        ("google-indexing-forbidden", "", "the page says noindex", "ASK-OWNER"),
        ("noindex-meta", "", "x", "ASK-OWNER"),
        ("api-header-missing", "", "no X-Robots-Tag: noindex", "FIX-REPO"),
        ("page-status", "", "sitemap URL returns HTTP 403", "FIX-REPO"),
        ("twitter-missing", "", "no twitter:card", "FIX-REPO"),
        ("search-console-report", "Soft 404", "", "JUDGE"),
    ],
)
def test_default_decisions(code, reason, text, want):
    assert triage.decide(code, reason, text) == want


def test_the_reason_of_a_group_decides_its_row():
    group = grp(
        "google-urls-not-indexed",
        "a.test/a",
        source="Google",
        reason="Crawled - currently not indexed",
    )
    assert labelled([group], None)["google-urls-not-indexed"]["decision"] == "WAIT"


@pytest.fixture
def snapshot(cfg, tmp_path):
    """Two sites: a.dev with a problem on each of two pages, in a Search Console property, and b.dev with one."""
    conf(cfg, tmp_path)
    prop = {"property": "sc-domain:a.dev"}
    put_snapshot(
        tmp_path,
        T3,
        {"a.dev": {"/x": {"g_indexed": 1}, "/y": {}}, "b.dev": {"/": {}}},
        {
            "a.dev": [
                ("title-length", "warning", "a.dev/x"),
                ("h1-count", "warning", "a.dev/y"),
            ],
            "b.dev": [("shell", "error", "b.dev/")],
        },
        {"a.dev": {"pages": 2, "not_connected": [], "google": prop}},
    )
    return tmp_path


def triaged(monkeypatch, capsys, *argv):
    code, out, _ = run_cli(monkeypatch, capsys, "triage", "--json", *argv)
    return code, json.loads(out)


def test_no_live_reads_no_site(snapshot, monkeypatch, capsys):
    no_network(monkeypatch)

    code, d = triaged(monkeypatch, capsys, "--no-live")

    assert code == 1 and d["live"] is False
    assert rows_of(d, "a.dev")["title-length"]["state"] == "SNAPSHOT"
    assert rows_of(d, "b.dev")["shell"]["decision"] == "FIX-REPO"


def test_every_page_of_the_site_is_checked_live_with_its_link_preview(
    snapshot, monkeypatch, capsys
):
    t = world(["/x", "/y"])
    status, page, headers = t["https://a.dev/y"]
    t["https://a.dev/y"] = (status, page.replace(b"<h1>Hello</h1>", b""), headers)
    seen = serve(monkeypatch, t)

    _, d = triaged(monkeypatch, capsys, "--site", "a.dev")
    rows = rows_of(d, "a.dev")

    assert [s["host"] for s in d["sites"]] == ["a.dev"]
    assert not [u for u in seen if "b.dev" in u]
    assert (rows["title-length"]["state"], rows["title-length"]["decision"]) == (
        "FIXED",
        "IGNORE",
    )
    assert rows["h1-count"]["state"] == "LIVE"
    assert rows["twitter-missing"]["state"] == "NEW"


def test_only_sites_with_an_error_or_a_warning_are_checked_live(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    found = {
        "error.dev": [("shell", "error", "error.dev/")],
        "warning.dev": [("h1-count", "warning", "warning.dev/")],
        "info.dev": [("description-short", "info", "info.dev/")],
    }
    put_snapshot(tmp_path, T3, {host: {"/": {}} for host in found}, found)
    seen = serve(monkeypatch, {})

    _, d = triaged(monkeypatch, capsys)

    assert {s["host"] for s in d["sites"] if s["checked"]} == {
        "error.dev",
        "warning.dev",
    }
    assert not [u for u in seen if "info.dev" in u]


def test_a_page_that_answers_503_keeps_its_finding_and_the_others_are_judged(
    snapshot, monkeypatch, capsys
):
    serve(monkeypatch, {**world(["/x", "/y"]), "https://a.dev/y": (503, b"busy")})

    code, d = triaged(monkeypatch, capsys, "--site", "a.dev")

    assert code == 3
    assert rows_of(d, "a.dev")["title-length"]["state"] == "FIXED"
    assert rows_of(d, "a.dev")["h1-count"]["state"] == "SNAPSHOT"


def test_the_findings_stay_when_the_sitemap_is_gone_or_robots_txt_fails(
    snapshot, monkeypatch, capsys
):
    for robots in (b"User-agent: *", (503, b"busy")):
        t = {**world(["/"], sitemap=False), "https://a.dev/robots.txt": robots}
        serve(monkeypatch, t)

        _, d = triaged(monkeypatch, capsys, "--site", "a.dev")

        assert rows_of(d, "a.dev")["title-length"]["state"] == "SNAPSHOT"


def test_a_problem_on_every_page_of_a_big_site_is_one_live_row(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    paths = [f"/p{n:03}" for n in range(201)]  # one more than check reads by default
    found = [("h1-count", "warning", f"a.dev{x}") for x in paths]
    put_snapshot(tmp_path, T3, {"a.dev": dict.fromkeys(paths, {})}, {"a.dev": found})
    t = world(paths)
    for x in paths:
        status, page, headers = t[f"https://a.dev{x}"]
        t[f"https://a.dev{x}"] = (status, page.replace(b"<h1>", b"<p>"), headers)
    serve(monkeypatch, t)

    _, d = triaged(monkeypatch, capsys)

    rows = [r for r in d["sites"][0]["rows"] if r["code"] == "h1-count"]
    assert [(r["state"], r["count"]) for r in rows] == [("LIVE", 201)]


def test_a_site_on_http_is_checked_on_http(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    put_snapshot(
        tmp_path, T3, {"a.dev": {"/x": {}}}, {"a.dev": [("shell", "error", "a.dev/x")]}
    )
    with contextlib.closing(store.open_db(tmp_path / "data")) as conn:
        conn.execute("UPDATE page SET url = 'http://a.dev/x'")
        conn.commit()

    t = {
        "http://a.dev/robots.txt": b"Sitemap: http://a.dev/s.xml",
        "http://a.dev/s.xml": urlset("http://a.dev/x").encode(),
        "http://a.dev/x": (200, good_page("http://a.dev/x"), HTMLH),
    }
    seen = serve(monkeypatch, t)

    _, d = triaged(monkeypatch, capsys)

    assert rows_of(d, "a.dev")["shell"]["state"] == "FIXED"
    assert not [u for u in seen if u.startswith("https://a.dev/x")]


def test_pages_lost_since_the_previous_snapshot_are_listed(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    for when, indexed in ((T2, 1), (T3, 0)):
        page = {"g_indexed": indexed, "g_checked": when[:10], "g_state": "x"}
        put_snapshot(tmp_path, when, {"a.dev": {"/x": page}})

    _, d = triaged(monkeypatch, capsys, "--no-live")

    lost = {"host": "a.dev", "kind": "google_lost", "url": "https://a.dev/x"}
    assert lost in d["changes"]["lost"]


def test_the_links_note_is_printed_with_its_brackets(capsys):
    detail = f"{diagnosis.GOOGLE_NAMES} /b as linking here"
    group = grp("google-not-indexed", "a.test/about", source="Google", detail=detail)
    issues = {"findings": [], "groups": [group]}

    triage.show_triage(triage.triage_doc(status("a.test"), issues, {}, None))

    assert "[links: home page not fetched: UNVERIFIED]" in capsys.readouterr().out


def test_a_site_that_is_down_keeps_its_findings(snapshot, monkeypatch, capsys):
    serve(monkeypatch, {"https://b.dev/robots.txt": urllib.error.URLError("refused")})

    code, d = triaged(monkeypatch, capsys, "--site", "b.dev")
    row = rows_of(d, "b.dev")["shell"]

    assert code == 3
    assert (row["state"], row["decision"]) == ("SNAPSHOT", "FIX-REPO")


def test_site_keeps_the_search_console_reports_of_its_property(
    snapshot, monkeypatch, capsys
):
    argv = ["import", str(FIX / "gsc" / "export"), "--property", "sc-domain:a.dev"]
    assert run_cli(monkeypatch, capsys, *argv)[0] == 0

    _, d = triaged(monkeypatch, capsys, "--no-live", "--site", "a.dev")
    assert "search-console-report" in rows_of(d, "sc-domain:a.dev")
    assert "title-length" in rows_of(d, "a.dev")

    _, d = triaged(monkeypatch, capsys, "--no-live", "--site", "b.dev")
    assert [s["host"] for s in d["sites"]] == ["b.dev"]


def test_a_site_the_snapshot_does_not_have_is_a_usage_error(
    snapshot, monkeypatch, capsys
):
    code, _, err = run_cli(monkeypatch, capsys, "triage", "--site", "nope.dev")
    assert code == 2 and "nope.dev is not in snapshot" in err


def test_the_terminal_shows_each_row_with_its_example_and_action(
    snapshot, monkeypatch, capsys
):
    code, out, _ = run_cli(monkeypatch, capsys, "triage", "--no-live")

    assert code == 1
    assert "  SNAPSHOT  warning FIX-REPO  title-length x1" in out
    assert "      example a.dev/x (" in out
    assert "      tool says: act" in out
    assert "no live check (--no-live)" in out


def test_exit_0_when_no_row_needs_doing(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    found = {"a.dev": [("description-short", "info", "a.dev/x")]}
    put_snapshot(tmp_path, T2, {"a.dev": {"/x": {}}}, found)

    code, d = triaged(monkeypatch, capsys, "--no-live")

    assert code == 0 and d["to_do"] == 0


def test_output_file_prints_its_path_and_totals(snapshot, monkeypatch, capsys):
    path = snapshot / "triage.txt"

    _, out, _ = run_cli(monkeypatch, capsys, "triage", "--no-live", "-o", str(path))

    text = path.read_text()
    assert out.startswith(f"{path}: {len(text.splitlines())} lines; groups:")
    assert out.count("\n") == 1  # not wrapped, however long the path is
    assert "SNAPSHOT  warning FIX-REPO  title-length x1" in text


def test_an_output_file_that_cannot_be_used_fails_before_the_live_check(
    snapshot, monkeypatch, capsys
):
    no_network(monkeypatch)

    code, _, err = run_cli(
        monkeypatch, capsys, "triage", "-o", str(snapshot / "no" / "x")
    )
    assert code == 2 and "cannot write" in err

    path = snapshot / "triage.txt"
    code, _, err = run_cli(monkeypatch, capsys, "triage", "--json", "-o", str(path))
    assert code == 2 and "--json prints to stdout" in err and not path.exists()


def test_triage_without_a_snapshot_is_a_setup_error(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)

    code, _, err = run_cli(monkeypatch, capsys, "triage")

    assert code == 2 and "indexwatch sync" in err
