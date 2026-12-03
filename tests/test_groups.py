"""Findings as groups: the key, counts and trend, root causes, and the text of `issues` and `changes`."""

import json

import pytest
from helpers import T1, T2, T3, changes, conf, put_snapshot, run_cli

from indexwatch import output, store

pytestmark = pytest.mark.usefixtures("engines_connected")
CRAWLED = "Crawled - currently not indexed"
LINKS = (
    "link to it from other pages of the site, such as the home page and the navigation"
)


def nf(
    where,
    code="google-not-indexed",
    sev="warning",
    finding=CRAWLED,
    action=LINKS,
    **extra,
):
    return output.fnd(code, sev, "Google", where, finding, action, **extra)


def snap(tmp_path, finished, findings, hosts=("a.dev",), data=None):
    """A finished snapshot with these findings, {host: [finding]}."""
    n = put_snapshot(tmp_path, finished, {h: {} for h in hosts}, data=data)
    conn = store.open_db(tmp_path / "data")
    for host, fs in findings.items():
        store.replace_findings(conn, n, host, fs)
    conn.commit()
    conn.close()
    return n


def by(groups, **want):
    (g,) = [g for g in groups if all(g[k] == v for k, v in want.items())]
    return g


# ---------------------------------------------------------------- the key
def test_a_group_is_a_site_a_code_a_reason_an_action_and_a_url_pattern():
    f = [
        nf("blog.example.dev/en/02-eda/"),
        nf("blog.example.dev/en/03-regression-laptime/"),
        nf("blog.example.dev/en/04-classification-podium/"),
        nf("blog.example.dev/02-eda/"),  # another shape of path
        nf("blog.example.dev/en/05-x/", action="another fix"),  # another action
        nf("blog.example.dev/en/06-y/", finding="Soft 404"),  # another reason
        nf("blog.example.dev/en/07-z/", sev="error", code="google-indexed-problem"),
        nf("docs.portal.example.dev/about/"),
        nf("docs.portal.example.dev/architecture/"),
        nf("example.dev/blog/x"),
        nf("example.dev/work/y"),
        output.fnd(
            "title-length", "warning", "Page", "blog.example.dev/en/a", "t", "act"
        ),
        output.fnd("bing-not-connected", "info", "Bing", "-", "t", "act"),
    ]
    groups = output.group_findings(f)
    got = {(g["site"], g["code"], g["reason"], g["pattern"]): g["count"] for g in groups}
    assert got == {
        ("docs.portal.example.dev", "google-not-indexed", CRAWLED, "/{slug}/"): 2,
        ("example.dev", "google-not-indexed", CRAWLED, "/blog/x"): 1,
        ("example.dev", "google-not-indexed", CRAWLED, "/work/y"): 1,  # not one pattern
        ("blog.example.dev", "google-not-indexed", CRAWLED, "/en/{slug}/"): 3,
        ("blog.example.dev", "google-not-indexed", CRAWLED, "/02-eda/"): 1,
        ("blog.example.dev", "google-not-indexed", CRAWLED, "/en/05-x/"): 1,
        ("blog.example.dev", "google-not-indexed", "Soft 404", "/en/06-y/"): 1,
        ("blog.example.dev", "google-indexed-problem", CRAWLED, "/en/07-z/"): 1,
        ("blog.example.dev", "title-length", "", "/en/a"): 1,
        ("", "bing-not-connected", "", ""): 1,
    }
    assert [g["id"] for g in groups] == [f"g{n}" for n in range(1, 11)]
    assert [g["site"] for g in groups][-1] == ""  # the findings of no site come last
    three = by(groups, pattern="/en/{slug}/")
    assert (three["kind"], three["severity"], three["source"], three["action"]) == (
        "pages",
        "warning",
        "Google",
        LINKS,
    )
    assert [e["where"] for e in three["examples"]] == [
        "blog.example.dev/en/02-eda/",
        "blog.example.dev/en/03-regression-laptime/",
        "blog.example.dev/en/04-classification-podium/",
    ]
    assert not any("members" in g for g in groups)


def test_the_site_of_a_place():
    assert output.site_of("a.dev/x") == "a.dev"
    assert output.site_of("a.dev: ?budget=") == "a.dev"
    assert output.site_of("a.dev: Title / with a slash") == "a.dev"
    assert output.site_of("a.dev") == "a.dev"
    assert output.site_of("-") == ""


def test_the_worst_severity_is_the_groups_and_examples_stop_at_three_unless_members_are_asked_for():
    f = [nf(f"a.dev/p{n}", sev="error" if n == 4 else "warning") for n in range(6)]
    (g,) = output.group_findings(f)
    assert g["severity"] == "error" and len(g["examples"]) == 3 and g["count"] == 6
    (g,) = output.group_findings(f, members=True)
    assert len(g["members"]) == 6 and g["members"][0]["where"] == "a.dev/p0"


def test_a_group_finding_counts_its_urls_and_keeps_its_pattern_and_examples():
    ex = [{"where": "wiki.example.dev/t/a?budget=8000", "detail": "d", "link": None}]
    f = [
        nf(
            "wiki.example.dev/t/{slug}?budget={n}",
            code="google-urls-not-indexed",
            count=14,
            examples=ex,
        ),
        nf("wiki.example.dev/t/x", code="google-urls-not-indexed"),
    ]
    groups = output.group_findings(f)
    g = by(groups, pattern="/t/{slug}?budget={n}")
    assert (g["kind"], g["count"], g["examples"]) == ("urls", 14, ex)
    assert by(groups, pattern="/t/x")["count"] == 1


# ---------------------------------------------------------------- the trend
def test_count_previous_and_change_against_the_earlier_snapshot():
    before = [nf(f"a.dev/en/p{n}") for n in range(3)] + [
        nf("a.dev/gone", finding="Soft 404")
    ]
    now = [nf(f"a.dev/en/p{n}") for n in range(5)] + [
        nf("a.dev/new", finding="Not found (404)")
    ]
    groups = output.group_findings(now, before)
    g = by(groups, pattern="/en/{slug}")
    assert (g["count"], g["previous"], g["change"]) == (5, 3, 2)
    n = by(groups, reason="Not found (404)")
    assert (n["previous"], n["change"]) == (0, 1)
    assert not [
        x for x in groups if x["reason"] == "Soft 404"
    ]  # what went away is for `changes`
    assert by(output.group_findings(now), pattern="/en/{slug}")["previous"] is None


def test_the_pattern_does_not_change_when_pages_come_and_go():
    before = [nf(f"a.dev/en/p{n}") for n in range(3)]
    (g,) = output.group_findings([nf("a.dev/en/p1")], before)
    assert g["pattern"] == "/en/{slug}" and (g["count"], g["previous"]) == (1, 3)
    (alone,) = output.group_findings([nf("a.dev/en/p1")])
    assert alone["pattern"] == "/en/p1"


def test_a_finding_that_becomes_explained_is_a_new_group():
    root = nf(
        "a.dev/s.xml", code="google-sitemap-unsubmitted", sev="error", action="submit"
    )
    page = nf("a.dev/a", under="google-sitemap-unsubmitted a.dev/s.xml")
    groups = output.group_findings([root, page], [nf("a.dev/a"), root])
    assert by(groups, code="google-not-indexed")["previous"] == 0
    assert by(groups, code="google-sitemap-unsubmitted")["previous"] == 1


# ---------------------------------------------------------------- root causes
def test_a_root_cause_comes_first_and_the_groups_it_explains_point_to_it():
    under = "google-sitemap-unsubmitted"
    f = [
        nf("shop.example.dev/", under=f"{under} shop.example.dev/sitemap.xml"),
        nf(
            "shop.example.dev/about/",
            under=f"{under} shop.example.dev/sitemap.xml",
        ),
        nf(
            "shop.example.dev/en/",
            under=f"{under} shop.example.dev/en/sitemap.xml",
        ),
        nf("shop.example.dev/x", sev="error", code="google-indexed-problem"),
        nf(
            "shop.example.dev/sitemap.xml",
            code=under,
            sev="warning",
            finding="r",
            action="submit",
        ),
        nf(
            "shop.example.dev/en/sitemap.xml",
            code=under,
            sev="warning",
            finding="r",
            action="submit",
        ),
    ]
    groups = output.group_findings(f)
    root = groups[0]
    assert (root["code"], root["count"], root["pattern"], root["under"]) == (
        under,
        2,
        "",
        None,
    )
    assert root["absorbs"] == 3
    explained = [g for g in groups if g["under"]]
    assert {g["under"] for g in explained} == {root["id"]}
    assert sum(g["count"] for g in explained) == 3
    assert [g["code"] for g in groups][
        1
    ] == "google-indexed-problem"  # the error comes before the warnings


def test_findings_doc_adds_groups_and_leaves_findings_and_counts_alone():
    f = [nf("a.dev/a", sev="error"), nf("a.dev/b"), nf("a.dev/c", sev="info")]
    doc = output.findings_doc(f)
    assert list(doc) == ["findings", "counts", "groups"]
    assert doc["counts"] == {"error": 1, "warning": 1, "info": 1}
    assert [x["where"] for x in doc["findings"]] == ["a.dev/a", "a.dev/b", "a.dev/c"]
    assert all(
        list(x)[:6] == ["code", "severity", "source", "where", "finding", "action"]
        for x in doc["findings"]
    )
    assert json.dumps(doc)  # plain data


# ---------------------------------------------------------------- the text of issues
def test_issues_prints_a_group_with_three_examples_the_fix_and_the_link(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    f = [nf(f"a.dev/en/p{n}", detail=f"detail {n}") for n in range(5)]
    snap(
        tmp_path,
        T3,
        {"a.dev": f},
        data={"a.dev": {"pages": 5, "google": {"property": "sc-domain:a.dev"}}},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 0
    lines = out.splitlines()
    i = lines.index("a.dev")
    assert lines[i + 1] == f"WARN  {CRAWLED}: 5 pages like /en/{{slug}}"
    assert lines[i + 2 : i + 5] == [f"  /en/p{n}  detail {n}" for n in range(3)]
    assert lines[i + 5 : i + 8] == [
        "  and 2 more",
        f"  fix: {LINKS}",
        "  Search Console: https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev",
    ]
    assert (
        lines[-1]
        == "1 groups from 5 findings: 0 errors, 5 warnings, 0 notes; indexwatch issues --all shows every finding"
    )
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--all")
    assert [x for x in out.splitlines() if x.startswith("  /en/")] == [
        f"  /en/p{n}  detail {n}" for n in range(5)
    ]
    assert "shows every finding" not in out


def test_issues_hides_what_a_root_cause_explains_until_all(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    key = "google-sitemap-unsubmitted a.dev/s.xml"
    f = [
        nf(
            "a.dev/s.xml",
            code="google-sitemap-unsubmitted",
            sev="error",
            finding="sitemap is not in Search Console; Google does not know 2 of its 2 pages",
            action="indexwatch submit --apply",
        ),
        nf("a.dev/a", under=key),
        nf("a.dev/b", under=key),
    ]
    snap(tmp_path, T3, {"a.dev": f})
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert code == 1  # the error counts, whatever is explained
    assert "a sitemap the site lists is not in Search Console: 1 finding" in out
    assert "explains 2 more findings" in out and CRAWLED not in out
    assert "1 groups from 3 findings: 1 errors, 2 warnings, 0 notes" in out
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--all")
    lines = out.splitlines()
    i = next(n for n, x in enumerate(lines) if "explains 2 more findings" in x)
    assert lines[i + 2] == "  fix: indexwatch submit --apply"
    child = next(n for n, x in enumerate(lines) if x.startswith(f"  WARN  {CRAWLED}"))
    assert child > i and "2 pages like /{slug}" in lines[child]
    assert "2 groups from 3 findings" in out


def test_issues_shows_the_trend_against_the_snapshot_before(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snap(
        tmp_path,
        T1,
        {
            "a.dev": [nf(f"a.dev/en/p{n}") for n in range(3)]
            + [nf("a.dev/same", finding="Soft 404")]
        },
    )
    n2 = snap(
        tmp_path,
        T2,
        {
            "a.dev": [nf(f"a.dev/en/p{n}") for n in range(5)]
            + [
                nf("a.dev/same", finding="Soft 404"),
                nf("a.dev/new", finding="Not found (404)"),
            ]
        },
    )
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert f"{CRAWLED}: 5 pages like /en/{{slug}}  (+2 since snapshot 1)" in out
    assert "Soft 404: 1 page  (same since snapshot 1)" in out
    assert "Not found (404): 1 page  (new since snapshot 1)" in out
    _, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    doc = json.loads(out)
    assert doc["compared_with"] == n2 - 1
    g = by(doc["groups"], reason=CRAWLED)
    assert (g["count"], g["previous"], g["change"], g["since"]) == (
        5,
        3,
        2,
        {"snapshot": 1},
    )
    assert doc["imports"] == []


def test_issues_json_keeps_every_finding_and_adds_the_groups(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    key = "google-sitemap-unsubmitted a.dev/s.xml"
    f = [
        nf(
            "a.dev/s.xml",
            code="google-sitemap-unsubmitted",
            sev="error",
            finding="x",
            action="submit",
        ),
        nf("a.dev/a", under=key, link="https://search.google.com/x"),
        nf("a.dev/b", under=key),
    ]
    snap(
        tmp_path,
        T3,
        {"a.dev": f},
        data={"a.dev": {"pages": 2, "google": {"property": "sc-domain:a.dev"}}},
    )
    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--json")
    doc = json.loads(out)
    assert code == 1 and doc["exit"] == 1
    assert [x["where"] for x in doc["findings"]] == ["a.dev/s.xml", "a.dev/a", "a.dev/b"]
    assert doc["counts"] == {"error": 1, "warning": 2, "info": 0}
    assert doc["compared_with"] is None and all(
        g["since"] is None for g in doc["groups"]
    )
    root, child = doc["groups"]
    assert root["id"] == "g1" and child["under"] == "g1" and root["absorbs"] == 2
    assert root["property"] == "sc-domain:a.dev"
    assert (
        root["link"]
        == "https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev"
    )
    assert child["examples"][0] == {
        "where": "a.dev/a",
        "detail": CRAWLED,
        "link": "https://search.google.com/x",
    }
    assert "members" not in child
    assert {
        "id",
        "kind",
        "site",
        "property",
        "code",
        "severity",
        "source",
        "reason",
        "pattern",
        "count",
        "previous",
        "change",
        "since",
        "examples",
        "action",
        "link",
        "under",
        "absorbs",
    } == set(child)


def test_the_host_of_an_untracked_site_is_marked(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    f = [
        nf(
            "other.dev",
            code="google-host-untracked",
            finding="2 URLs of other.dev have Google impressions in the last 28 days, but the host is not tracked",
            action='track it: add [sites."other.dev"] to the config',
            property="sc-domain:a.dev",
            count=2,
        )
    ]
    snap(tmp_path, T3, {"": f})
    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert "\nother.dev (not tracked)\n" in out
    assert 'fix: track it: add [sites."other.dev"] to the config' in out


def test_remote_text_in_a_group_has_no_control_characters(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    f = [nf("a.dev/x\x1b[2J", detail="d\x1b[31m", finding="Soft 404\x07")]
    snap(tmp_path, T3, {"a.dev": f})
    _, out, _ = run_cli(monkeypatch, capsys, "issues")
    assert "\x1b" not in out and "\x07" not in out and "/x[2J" in out


# ---------------------------------------------------------------- changes
def test_changes_shows_many_findings_of_one_pattern_as_one_line(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    page = {"g_indexed": 1}
    pages = {"a.dev": {"/": page}}
    put_snapshot(tmp_path, T1, pages)
    put_snapshot(
        tmp_path,
        T2,
        pages,
        {
            "a.dev": [("title-length", "warning", f"a.dev/en/p{n}") for n in range(5)]
            + [("h1-count", "warning", f"a.dev/x{n}") for n in range(3)]
            + [("lang-missing", "warning", "a.dev: one")]
        },
    )
    code, out, _ = run_cli(monkeypatch, capsys, "changes")
    assert code == 1
    assert "new finding   warning title-length  5 findings like /en/{slug}" in out
    assert "a.dev/en/p0" not in out
    assert out.count("warning h1-count  a.dev/x") == 3  # three are listed one by one
    assert "warning lang-missing  a.dev: one" in out
    code, doc, _ = changes(monkeypatch, capsys)
    assert len(doc["sites"][0]["findings_appeared"]) == 9  # the JSON is unchanged
