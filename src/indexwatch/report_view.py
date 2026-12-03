"""The Search Console reports as the history holds them, read for `issues`, `status` and `import --refresh`: the reasons of the newest overview, how the URLs of a drill-down answered since its import, and the lines of a chart."""

import datetime
import re
import urllib.parse

from indexwatch import diagnosis, google_api, store, urltools


def latest_rows(conn, prop):
    """The reason rows of the newest overview of the property, [] when it has none."""
    found = store.reports(conn, prop, "overview")
    return store.report_rows(conn, found[0]["id"]) if found else []


def answered_since(conn, report):
    """{url: (state, outcome)} for the URLs of a drill-down that were inspected since its import and whose answer
    is stored. The state is the coverage state of the answer; the outcome is "fixed" (indexed now), "still" (the
    reason of the report) or "changed" (another state). Only the newest inspection of a URL counts."""
    known = {k["url"]: k["checked"] for k in store.known_urls(conn, report["property"])}
    since = report["imported"][:10]
    seen = {
        u["url"]: known[u["url"]]
        for u in store.report_urls(conn, report["id"])
        if (known.get(u["url"]) or "") >= since
    }

    got = {}
    for url, answer in store.answers(conn, list(seen.items())).items():
        idx = answer.get("indexStatusResult") or {}
        state = diagnosis.state_label(idx.get("coverageState"))

        got[url] = (
            state,
            "fixed"
            if idx.get("verdict") == "PASS" or state in diagnosis.INDEXED
            else "still"
            if state == report["reason"]
            else "changed",
        )

    return got


def since_import(conn, report, rows):
    """{property, reason, urls, inspected, fixed, changed, still, left, validation} of a drill-down: how its URLs
    answered since its import. Fixed is indexed now, still is the same reason, changed is another state; left
    are the URLs not inspected since the import."""
    got = answered_since(conn, report)
    urls = len(store.report_urls(conn, report["id"]))
    return {
        "property": report["property"],
        "reason": report["reason"],
        "urls": urls,
        "inspected": len(got),
        **{
            k: sum(o == k for _, o in got.values())
            for k in ("fixed", "changed", "still")
        },
        "left": urls - len(got),
        "validation": rows[0]["validation"] if rows else None,
    }


def chart_lines(chart):
    """What a chart last says, a line for each column after the date that has a value: {name, value, day (the
    newest with a value), earlier (the value 28 days before that day, None when the chart has none)}."""
    lines = []
    for i, name in enumerate(chart["columns"][1:], 1):
        have = [r for r in chart["rows"] if len(r) > i and r[i] is not None]
        if not have:
            continue

        day = max(r[0] for r in have)
        try:
            back = (
                datetime.date.fromisoformat(day) - datetime.timedelta(days=28)
            ).isoformat()
        except ValueError:
            back = None

        lines.append(
            {
                "name": name,
                "value": next(r[i] for r in have if r[0] == day),
                "day": day,
                "earlier": next((r[i] for r in have if r[0] == back), None),
            }
        )

    return lines


def overview_totals(conn):
    """For each property with an overview: {property, exported, through, not_indexed, indexed}, the numbers the
    chart ends with (None when it has none)."""
    newest = {}
    for r in store.reports(conn, kind="overview"):
        newest.setdefault(r["property"], r)

    return [
        {
            "property": prop,
            "exported": r["exported"],
            "through": r["through"],
            **{
                k: next(
                    (
                        c["value"]
                        for c in chart_lines(r["chart"])
                        if c["name"].lower() == name
                    ),
                    None,
                )
                for k, name in (("not_indexed", "not indexed"), ("indexed", "indexed"))
            },
        }
        for prop, r in newest.items()
    ]


def severity_of(reason, pages, validation):
    """The severity of a reason of a Search Console report: "info" when it has no page or Google has validated the
    fix (Passed), else what the table of states says for a URL outside the sitemap, since a report covers every URL
    Google knows and a noindex there is usually deliberate. A reason that failed validation is at least a warning. Search Console files every row of its overview as critical, so that
    says nothing."""
    if not pages or validation == "Passed":
        return "info"

    found = (diagnosis.GOOGLE_STATES.get(reason) or diagnosis.UNKNOWN_STATE)[1] or "info"
    return "warning" if validation == "Failed" and found == "info" else found


def query_params(urls):
    """{query parameter: how many of the URLs carry it}, the most carried first."""
    seen = {}
    for u in urls:
        for name in urltools.query_names(u):
            seen[name] = seen.get(name, 0) + 1
    return dict(sorted(seen.items(), key=lambda x: (-x[1], x[0])))


def drilldown_view(conn, drill):
    """(every URL of the newest drill-down of a reason as an example, with what Google answered since the import;
    its `refresh` counts; how many of its URLs carry each query parameter). drill: the reports of the reason, newest first."""
    top, *older = drill
    got = answered_since(conn, top)
    urls = [u["url"] for u in store.report_urls(conn, top["id"])]

    examples = [
        {
            "where": u,
            "detail": f"{got[u][1]}: {got[u][0]}"
            if u in got
            else "not inspected since the import",
            "link": None,
        }
        for u in urls
    ]

    refresh = {
        k: v
        for k, v in since_import(conn, top, store.report_rows(conn, top["id"])).items()
        if k not in ("property", "reason", "validation")
    } | {"previous": len(store.report_urls(conn, older[0]["id"])) if older else None}

    return examples, refresh, query_params(urls)


def report_group(conn, reason, chain, drill, rows):
    """The group of kind "report" of one reason: `chain` are the reports that list it (the overviews, newest
    first, else the drill-downs), `drill` the drill-downs of the reason (or None), rows {report id: its rows}. Its
    `examples` are all the URLs of the drill-down."""
    row = next(x for x in rows[chain[0]["id"]] if x["reason"] == reason)
    prior = chain[1] if len(chain) > 1 else None
    past = (
        None
        if prior is None
        else next((x["pages"] for x in rows[prior["id"]] if x["reason"] == reason), 0)
    )

    pages = row["pages"] or 0
    examples, refresh, params = drilldown_view(conn, drill) if drill else ([], None, {})
    prop = chain[0]["property"]

    return {
        "kind": "report",
        "site": prop,
        "property": prop,
        "code": "search-console-report",
        "severity": severity_of(reason, pages, row["validation"]),
        "source": row["source"] or "Google",
        "reason": reason,
        "pattern": "",
        "count": pages,
        "places": pages,
        "previous": past,
        "change": None if past is None else pages - past,
        "since": prior and {"import": prior["imported"][:10]},
        "examples": examples,
        "action": diagnosis.GOOGLE_STATES.get(reason, ("",) * 5)[4],
        "link": google_api.REPORT_URL.format(urllib.parse.quote(prop, safe="")),
        "under": None,
        "absorbs": 0,
        "validation": row["validation"],
        "critical": bool(row["critical"]),
        "refresh": refresh,
        "params": params,
        "explained_by": None,
    }


def report_groups(conn, props=None, members=False):
    """The Search Console reports as groups of kind "report": one for each reason of the newest overview of a
    property (and of a drill-down no overview has), with its validation, its pages, its severity (see
    severity_of), `critical` and the change since the previous overview; with a drill-down of the reason its
    `refresh` counts (since_import and the URLs of the drill-down before), how many of its URLs carry each query parameter,
    the first three URLs as examples, all of them with members=True, each with what Google answered since the
    import. `props` limits the properties. The caller sets the ids."""
    found = [r for r in store.reports(conn) if props is None or r["property"] in props]
    rows = {r["id"]: store.report_rows(conn, r["id"]) for r in found}

    groups = []
    for prop in dict.fromkeys(r["property"] for r in found):
        mine = [r for r in found if r["property"] == prop]
        overviews = [r for r in mine if r["kind"] == "overview"]

        drills = {}
        for r in mine:
            if r["kind"] == "drilldown":
                drills.setdefault(r["reason"], []).append(r)

        chains = (
            {x["reason"]: overviews for x in rows[overviews[0]["id"]]}
            if overviews
            else {}
        )
        chains.update({k: v for k, v in drills.items() if k not in chains})

        for reason, chain in chains.items():
            g = report_group(conn, reason, chain, drills.get(reason), rows)
            if members:
                g["members"] = g["examples"]
            g["examples"] = g["examples"][:3]
            groups.append(g)

    return sorted(groups, key=lambda g: (g["property"], not g["critical"], -g["count"]))


def link_query_roots(groups, reports):
    """Set `explained_by` ({id, param}) on each report group whose drill-down URLs carry a query parameter that a
    google-query-duplicates group of the same property explains (`groups`: the groups of the findings)."""
    roots = {}
    for g in groups:
        where = g["examples"][0]["where"] if g["examples"] else ""
        if g["code"] == "google-query-duplicates" and (
            m := re.search(r"\?([^=?&\s]+)=$", where)
        ):
            roots.setdefault((g["property"], m[1]), g["id"])

    for r in reports:
        for param in r["params"]:  # the most carried first
            if (r["property"], param) in roots:
                r["explained_by"] = {"id": roots[(r["property"], param)], "param": param}
                break
