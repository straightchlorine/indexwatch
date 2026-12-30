"""Findings as groups: the key, counts and trend, root causes, and the text of `issues` and `changes`."""

import json

import pytest
from helpers import T1, T2, T3, changes, conf, put_snapshot, run_cli

from indexwatch import output, snapshots, store

pytestmark = pytest.mark.usefixtures("engines_connected")
CRAWLED = "Crawled - currently not indexed"
LINKS = "Google lists only a sample of the pages that link here: if no page of the site links here, link to it from the home page or the navigation"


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
        nf(
            "blog.example.dev/02-eda/"
        ),  # another shape of path: it joins the biggest group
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
        (
            "blog.example.dev",
            "google-not-indexed",
            CRAWLED,
            "/en/{slug}/ and /02-eda/",
        ): 4,
        ("blog.example.dev", "google-not-indexed", CRAWLED, "/en/05-x/"): 1,
        ("blog.example.dev", "google-not-indexed", "Soft 404", "/en/06-y/"): 1,
        ("blog.example.dev", "google-indexed-problem", CRAWLED, "/en/07-z/"): 1,
        ("blog.example.dev", "title-length", "", "/en/a"): 1,
        ("", "bing-not-connected", "", ""): 1,
    }

    assert [g["id"] for g in groups] == [f"g{n}" for n in range(1, 10)]
    assert [g["site"] for g in groups][-1] == ""  # the findings of no site come last

    three = by(groups, pattern="/en/{slug}/ and /02-eda/")
    assert (three["kind"], three["severity"], three["source"], three["action"]) == (
        "pages",
        "warning",
        "Google",
        LINKS,
    )
    assert [e["where"] for e in three["examples"]] == [
        "blog.example.dev/02-eda/",
        "blog.example.dev/en/02-eda/",
        "blog.example.dev/en/03-regression-laptime/",
    ]
    assert not any("members" in g for g in groups)


def test_a_group_of_one_page_joins_the_group_of_the_same_site_state_and_fix():
    f = [nf(f"a.dev/p{n}/") for n in range(3)] + [nf("a.dev/"), nf("a.dev/blog/post/")]
    f += [nf("b.dev/")]  # another site: nothing to join
    f += [nf("a.dev/other/x", action="another fix")]  # another fix
    f += [nf("a.dev/z/", finding="Soft 404")]  # another state

    groups = output.group_findings(f)
    g = by(groups, site="a.dev", reason=CRAWLED, action=LINKS)

    assert (g["pattern"], g["count"], g["places"]) == (
        "/{slug}/ and / and /blog/post/",
        5,
        5,
    )
    assert [e["where"] for e in g["examples"]] == [
        "a.dev/",
        "a.dev/blog/post/",
        "a.dev/p0/",
    ]

    assert by(groups, site="b.dev")["count"] == 1
    assert by(groups, site="a.dev", action="another fix")["pattern"] == "/other/x"
    assert by(groups, site="a.dev", reason="Soft 404")["pattern"] == "/z/"
    assert len(groups) == 4


def test_two_pages_that_alone_have_no_group_to_join_stay_apart():
    groups = output.group_findings([nf("a.dev/"), nf("a.dev/blog/post/")])
    assert sorted(g["pattern"] for g in groups) == ["/", "/blog/post/"]


def test_the_folded_group_trends_as_the_sum_of_its_pages(cfg):
    then = [nf(f"a.dev/p{n}/") for n in range(3)] + [nf("a.dev/")]
    now = [nf(f"a.dev/p{n}/") for n in range(4)] + [nf("a.dev/"), nf("a.dev/b/c/")]

    (g,) = output.group_findings(now, then)

    assert g["pattern"] == "/{slug}/ and / and /b/c/"
    assert (g["count"], g["previous"], g["change"]) == (6, 4, 2)


def test_a_folded_group_is_said_with_both_patterns(cfg, monkeypatch, capsys, tmp_path):
    conf(cfg, tmp_path)
    f = [nf(f"a.dev/p{n}/", detail="d") for n in range(5)] + [nf("a.dev/", detail="d")]
    snap(tmp_path, T3, {"a.dev": f})

    code, out, _ = run_cli(monkeypatch, capsys, "issues")

    assert f"WARN  {CRAWLED}: 6 pages like /{{slug}}/ and /" in out
    assert out.count(CRAWLED) == 1


def test_the_site_of_a_place():
    assert output.site_of("a.dev/x") == "a.dev"
    assert output.site_of("a.dev: ?size=") == "a.dev"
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
    ex = [{"where": "wiki.example.dev/t/a?size=8000", "detail": "d", "link": None}]
    f = [
        nf(
            "wiki.example.dev/t/{slug}?size={n}",
            code="google-urls-not-indexed",
            count=14,
            examples=ex,
        ),
        nf("wiki.example.dev/t/x", code="google-urls-not-indexed"),
    ]

    groups = output.group_findings(f)
    g = by(groups, pattern="/t/{slug}?size={n}")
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


def test_previous_counts_the_urls_of_a_group_finding_of_the_earlier_snapshot():
    ex = [{"where": "wiki.example.dev/t/a?size=8000", "detail": "d", "link": None}]

    def group(n):
        return nf(
            "wiki.example.dev/t/{slug}?size={n}",
            code="google-urls-not-indexed",
            count=n,
            examples=ex,
        )

    (g,) = output.group_findings([group(10)], [group(14)])
    assert (g["count"], g["previous"], g["change"]) == (10, 14, -4)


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
    i = next(n for n, x in enumerate(lines) if x.startswith("a.dev ---"))
    assert lines[i + 1] == f"WARN  {CRAWLED}: 5 pages like /en/{{slug}}"
    assert lines[i + 2 : i + 5] == [f"  /en/p{n}  detail {n}" for n in range(3)]
    assert lines[i + 5 : i + 9] == [
        "  and 2 more",
        f"  fix: {LINKS}",
        "",
        "Search Console: https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev",
    ]
    assert (
        lines[-1]
        == "1 group from 5 findings: 0 errors, 5 warnings, 0 notes (more with --all)"
    )

    code, out, _ = run_cli(monkeypatch, capsys, "issues", "--all")
    assert [x for x in out.splitlines() if x.startswith("  /en/")] == [
        f"  /en/p{n}  detail {n}" for n in range(5)
    ]
    assert "more with --all" not in out and "Next:" not in out


LONG = (
    "PL version /03-regression-laptime/ is indexed; pair declared in the sitemap; "
    "Google names only /en/05-error-analysis/ as linking here"
)


def wrapped_issues(cfg, monkeypatch, capsys, tmp_path, width):
    """The text of `issues` at this width for one long detail and a Search Console link."""
    conf(cfg, tmp_path)
    snap(
        tmp_path,
        T3,
        {"a.dev": [nf("a.dev/en/03-regression-laptime/", detail=LONG)]},
        data={"a.dev": {"pages": 1, "google": {"property": "sc-domain:example.dev"}}},
    )

    monkeypatch.setattr(output.out, "width", width)
    code, out, _ = run_cli(monkeypatch, capsys, "issues")
    return out.splitlines()


def test_a_wrapped_detail_continues_under_its_item_not_at_its_indent(
    cfg, monkeypatch, capsys, tmp_path
):
    lines = wrapped_issues(cfg, monkeypatch, capsys, tmp_path, 60)
    i = next(n for n, x in enumerate(lines) if x.startswith("  /en/03-"))
    rest = []
    for x in lines[i + 1 :]:
        if x.startswith("  fix:"):
            break
        rest.append(x)

    assert len(rest) >= 2  # it did wrap
    assert all(x.startswith("    ") and not x.startswith("     ") for x in rest)
    assert " ".join(x.strip() for x in [lines[i], *rest]).endswith(
        "Google names only /en/05-error-analysis/ as linking here"
    )


@pytest.mark.parametrize("width", [60, 100, 150])
def test_no_line_of_issues_ends_in_spaces(cfg, monkeypatch, capsys, tmp_path, width):
    lines = wrapped_issues(cfg, monkeypatch, capsys, tmp_path, width)

    assert [x for x in lines if x != x.rstrip()] == []
    assert all(len(x) <= width for x in lines if "search-console" not in x)


def test_a_search_console_link_is_never_broken_across_lines(
    cfg, monkeypatch, capsys, tmp_path
):
    lines = wrapped_issues(cfg, monkeypatch, capsys, tmp_path, 60)
    link = "https://search.google.com/search-console/index?resource_id=sc-domain%3Aexample.dev"

    assert f"Search Console: {link}" in lines  # whole, on one line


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
    assert "a sitemap the site lists is not in Search Console" in out
    assert "explains 2 more findings" in out and CRAWLED not in out
    assert "1 group from 3 findings: 1 error, 2 warnings, 0 notes" in out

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
    assert (
        "WARN  /same  Soft 404" in out.splitlines()
    )  # a group that did not change says nothing
    assert "nothing changed" not in out
    assert "WARN  /new  Not found (404)  (new since snapshot 1)" in out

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
        "places",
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

    assert "\nother.dev (not tracked) ---" in out
    assert 'fix: track it: add [sites."other.dev"] to the config' in out


def test_a_host_with_many_urls_is_one_host_not_a_thousand_findings(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    f = [
        nf(
            "other.dev",
            code="google-host-untracked",
            finding="1219 URLs of other.dev have Google impressions in the last 28 days, but the host is not tracked",
            action='track it: add [sites."other.dev"] to the config',
            property="sc-domain:a.dev",
            count=1219,
        )
    ]

    snap(tmp_path, T3, {"": f})
    _, out, _ = run_cli(monkeypatch, capsys, "issues")

    assert "a host with Google search data is not tracked" in out
    assert "1219 findings" not in out and "more" not in out

    (g,) = output.group_findings(f)
    assert (g["count"], g["places"]) == (
        1,
        1,
    )  # the 1219 URLs stay in the finding and its text


def test_a_group_counts_in_the_unit_of_its_code_and_says_when_a_page_has_several():
    sm = [
        nf(
            f"a.dev/s{n}.xml",
            code="google-sitemap-unsubmitted",
            sev="error",
            finding="x",
            action="submit",
        )
        for n in range(2)
    ]

    (g,) = output.group_findings(sm)
    assert output.count_text(g) == "2 sitemaps"
    (g,) = output.group_findings(sm[:1])
    assert output.count_text(g) == "1 sitemap"

    rich = [
        nf(
            "a.dev/blog/bad",
            code="google-rich-results",
            finding=f'Breadcrumbs: Missing field "{x}"',
            action="fix it",
            **({"detail": "2 items"} if x == "name" else {}),
        )
        for x in ("name", "item")
    ]

    (g,) = output.group_findings(rich, members=True)
    assert (g["count"], g["places"]) == (2, 1)
    assert output.count_text(g) == "2 findings on 1 page"
    assert [e["detail"] for e in g["examples"]] == [
        'Breadcrumbs: Missing field "name" (2 items)',
        'Breadcrumbs: Missing field "item"',
    ]  # the message stays when there is a detail too

    more = [nf(f"a.dev/p{n}", code="shell", finding="x") for n in range(3)]
    (g,) = output.group_findings(more)
    assert output.count_text(g) == "3 pages"


def test_two_findings_on_one_page_are_not_two_pages_in_the_issues_text(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    rich = [
        nf(
            "a.dev/blog/bad",
            code="google-rich-results",
            sev="error",
            finding=f'Breadcrumbs: Missing field "{x}"',
            action="fix it",
        )
        for x in ("name", "item")
    ]

    snap(tmp_path, T3, {"a.dev": rich})
    _, out, _ = run_cli(monkeypatch, capsys, "issues")

    assert "rich results problem: 2 findings on 1 page" in out and "2 pages" not in out
    assert out.count("/blog/bad") == 2
    assert 'Missing field "name"' in out and 'Missing field "item"' in out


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
    assert (
        "new finding   WARN title outside 50-60 characters  5 findings like /en/{slug}"
        in out
    )
    assert "a.dev/en/p0" not in out
    assert out.count("WARN not exactly one h1  /x") == 3  # three are listed one by one
    assert "WARN no lang on html  one" in out

    code, doc, _ = changes(monkeypatch, capsys)
    assert len(doc["sites"][0]["findings_appeared"]) == 9  # the JSON is unchanged


def test_issues_says_once_that_nothing_changed_and_gives_no_trend_per_group(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    f = {"a.dev": [nf("a.dev/x", finding="Soft 404")]}
    snap(tmp_path, T1, f)
    snap(tmp_path, T2, f)

    out = run_cli(monkeypatch, capsys, "issues")[1]

    assert out.splitlines()[0].endswith(", nothing changed since snapshot 1")
    assert "since snapshot" not in "\n".join(out.splitlines()[1:])


def test_an_info_group_gives_advice_not_a_fix_and_a_detail_that_repeats_the_title_is_left_out(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snap(
        tmp_path,
        T2,
        {
            "a.dev": [
                nf("a.dev/x", finding="Soft 404", action="open the page"),
                nf(
                    "a.dev/y",
                    code="lang-missing",
                    sev="info",
                    finding="x",
                    action="add lang",
                ),
            ]
        },
    )

    lines = run_cli(monkeypatch, capsys, "issues")[1].splitlines()

    assert "WARN  /x  Soft 404" in lines and "  fix: open the page" in lines
    assert "  add lang" in lines and "  fix: add lang" not in lines


def test_changes_shows_a_place_without_its_host_and_no_site_as_no_site(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snap(tmp_path, T1, {"a.dev": [], "": []})
    snap(
        tmp_path,
        T2,
        {
            "a.dev": [nf("a.dev"), nf("a.dev/x")],
            "": [output.fnd("bing-not-connected", "info", "Bing", "-", "t", "a")],
        },
    )

    out = run_cli(monkeypatch, capsys, "changes")[1]

    assert (
        "WARN " in out and "  (site)  (" in out and "  /x  (" in out
    )  # the place, then the finding text
    assert "\n(no site) ---" in out  # the no-site heading is a rule too, as in issues


def test_a_new_finding_is_as_loud_as_its_severity():
    info = {
        "code": "google-not-indexed",
        "severity": "info",
        "where": "a.dev/x",
        "finding": "t",
    }
    [(severity, text)] = snapshots.change_lines("findings_appeared", [info], "a.dev")
    assert snapshots.SEVERITY_STYLE[severity] == "muted" and "  /x  " in text


def test_a_one_finding_group_prints_as_one_line_without_a_repeated_title(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    snap(
        tmp_path,
        T3,
        {
            "a.dev": [
                nf(
                    "a.dev",
                    code="description-long",
                    finding="description is 184 characters (over 160)",
                    action="shorten it",
                )
            ]
        },
    )

    lines = run_cli(monkeypatch, capsys, "issues")[1].splitlines()
    i = next(n for n, x in enumerate(lines) if x.startswith("a.dev ---"))

    assert lines[i + 1] == "WARN  (site)  description is 184 characters (over 160)"
    assert lines[i + 2] == "  fix: shorten it"
    assert not any("description over 160 characters" in x for x in lines)


def test_two_groups_with_one_link_print_it_once_after_the_groups(
    cfg, monkeypatch, capsys, tmp_path
):
    conf(cfg, tmp_path)
    f = [nf(f"a.dev/en/p{n}") for n in range(2)] + [
        nf(f"a.dev/x{n}", finding="Soft 404") for n in range(2)
    ]
    snap(
        tmp_path,
        T3,
        {"a.dev": f},
        data={"a.dev": {"pages": 4, "google": {"property": "sc-domain:a.dev"}}},
    )

    out = run_cli(monkeypatch, capsys, "issues")[1]
    link = "https://search.google.com/search-console/index?resource_id=sc-domain%3Aa.dev"
    lines = out.splitlines()

    assert out.count(link) == 1
    assert lines.count(f"Search Console: {link}") == 1
    assert lines.index(f"Search Console: {link}") > max(
        n for n, x in enumerate(lines) if x.startswith("WARN")
    )


# ---------------------------------------------------------------- one-line groups and places
@pytest.mark.parametrize(
    "detail, label, want",
    [
        ("6 pages without og:image", "pages without og:image", True),
        ("returns 404", "return 404", True),
        ("slow to load", "pages without og:image", False),
        ("", "pages without og:image", False),
    ],
)
def test_a_detail_says_the_title_when_it_has_all_its_words(detail, label, want):
    assert output.says_title(detail, label) is want


def test_a_group_of_several_findings_is_not_one_line(capsys):
    fs = [nf(f"a.dev/p{n}", code="shell", finding="x") for n in range(2)]
    (g,) = output.group_findings(fs)
    g["examples"] = g["examples"][:1]
    g["examples"][0]["detail"] = g["reason"] or output.CODES[g["code"]]

    output.show_group(g)
    first = capsys.readouterr().out.splitlines()[0]

    assert "2 " in first and "/p0" not in first


def test_a_finding_about_the_site_is_site_and_the_home_page_is_a_slash():
    assert output.place_of("a.dev", "a.dev") == "(site)"
    assert output.place_of("a.dev/", "a.dev") == "/"
    assert output.place_of("a.dev/work", "a.dev") == "/work"


def test_a_place_shows_its_percent_escapes_decoded():
    assert output.place_of("a.dev/t/1984%E2%80%9385_NFL", "a.dev") == "/t/1984–85_NFL"
    assert output.short_place("a.dev/t/Avengers%3A_X", "a.dev") == "/t/Avengers:_X"
    assert output.place_of("a.dev/t/%1B%5B31m", "a.dev") == "/t/[31m"


def test_a_place_is_decoded_once():
    assert output.place_of("a.dev/p%2541", "a.dev") == "/p%41"
    assert output.short_place("a.dev/p%2541", "a.dev") == "/p%41"


def test_a_root_cause_place_drops_the_host_under_its_heading():
    title = "a.dev: WKE: Explorer"
    says = 'pages serve the same HTML: title "WKE: Explorer"'

    assert output.place_of(title, "a.dev", says) == "(site)"
    assert (
        output.place_of("a.dev: ?budget=", "a.dev", "2055 URLs carry ?budget=")
        == "?budget="
    )


def test_a_root_cause_group_is_printed_without_its_host(capsys):
    f = nf(
        "a.dev: ?budget=",
        code="google-query-duplicates",
        finding="2055 URLs Google knows carry ?size=",
    )
    (g,) = output.group_findings([f])

    output.show_group(g)
    out = capsys.readouterr().out

    assert "a.dev:" not in out and "?budget=" in out
