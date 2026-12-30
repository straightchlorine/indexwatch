"""The only commands that write outside the tool's own files (`submit`, `bing submit`, `list sync`), and writes.log."""

import datetime
import json
import os
import re
import time
from pathlib import Path

from rich.markup import escape

from indexwatch import (
    bing_api,
    config,
    engines,
    google_api,
    output,
    store,
    url_list,
    urltools,
    web,
)

NAMED = "named with --sitemap"  # the reason to submit a sitemap that is fresh


def send(name, method, body):
    """Send one Bing submission and log it. Returns "submitted" or what went wrong."""
    code, resp = bing_api.bing(
        method, body, tries=1
    )  # no retry on a POST: after a read timeout it may have gone through and spent quota
    res = (
        "submitted"
        if code == 200
        else f"HTTP {code} {' '.join(output.redact(resp).split())[:80]}"
    )
    what = body["feedUrl"] if "feedUrl" in body else f"{len(body['urlList'])} urls"

    output.progress(
        f"{method} {body['siteUrl']} {what}: {res}"
    )  # logged now, so a later crash still leaves the record
    log_write(name, f"bing {method} {body['siteUrl']} {what}", res)

    return res


def named_sitemap(arg):
    """The sitemap `arg` names, with or without its scheme, among those the sites declare. Exits 2 when none is it."""
    declared = dict.fromkeys(
        sm for site in engines.all_sites() for sm in web.sitemaps_of(site)
    )
    for sm in declared:
        if urltools.bare(sm) == urltools.bare(arg.strip()):
            return sm

    output.die(
        f"{arg or 'an empty name'} is not a sitemap of your sites. They declare:\n  "
        + ("\n  ".join(declared) or "none")
        + "".join(f"\nfailed: {x}" for x in output.FAILS)
    )


def plan_bing_submit(a, urls, reserve, only=None):
    """Work out (and with --apply do) the Bing sitemap submissions, and with `urls` the URL submissions, which
    leave `reserve` of the day's quota unused. With `only`, no other sitemap is submitted."""
    sites = bing_api.bing_sites()
    name = output.command_name(a)

    d = {
        "apply": a.apply,
        "stale_days": a.stale_days,
        "reserve": reserve,
        "sitemaps": [],
        "urls": [],
    }

    stop = bing_api.LookupStop()
    with output.live_progress(
        "checking sitemaps"
    ):  # the URL lookups update the same line
        for site in sites:
            d["sitemaps"] += plan_sitemaps(a, name, site, only)
            if urls:
                d["urls"].append(plan_urls(a, name, site, reserve, stop))

    d["throttled"] = any(u["throttled"] for u in d["urls"])
    return d


def plan_sitemaps(a, name, site, only=None):
    """The rows for the sitemaps of a site that Bing should read again; with --apply each is submitted.
    With `only`, the row of that sitemap, fresh or not."""
    sitemaps = web.sitemaps_of(site)
    if only:
        sitemaps = [sm for sm in sitemaps if sm == only]
        if not sitemaps:
            return []

    rows, feeds_ok = bing_api.bing_ok("GetFeeds", siteUrl=site)
    if not feeds_ok:
        return [
            {
                "site": site,
                "sitemap": "-",
                "reason": "could not read Bing's sitemaps: sitemap submissions skipped",
                "result": None,
            }
        ]

    feeds = {f["Url"]: f for f in rows}

    planned = []
    for sm in sitemaps:
        if why := sitemap_reason(a, feeds.get(sm)) or (NAMED if only else None):
            result = (
                send(name, "SubmitFeed", {"siteUrl": site, "feedUrl": sm})
                if a.apply
                else None
            )
            planned.append(
                {"site": site, "sitemap": sm, "reason": why, "result": result}
            )

    return planned


def sitemap_reason(a, feed):
    """Why Bing should read the sitemap again, or None. feed = Bing's row for it, None when Bing has none."""
    if feed is None:
        return "not submitted to Bing yet"
    if feed["Status"] != "Success":
        return f"status {feed['Status']}"
    if a.force:
        return "--force"

    n = bing_api.bing_days_ago(feed["LastCrawled"])
    if n is None:
        return "never crawled"

    return f"last crawled {n} days ago" if n > a.stale_days else None


def plan_urls(a, name, site, reserve, stop):
    """The URL submission for a site: the sitemap URLs Bing should look at again, as many as the quota leaves room for.
    `stop` is the run's LookupStop: once it has stopped, the site's URLs are counted as not checked."""
    q = bing_api.bing_quota(site)
    if q is None:
        return {
            "site": site,
            "quota": None,
            "candidates": [],
            "room": 0,
            "result": None,
            "skipped": "quota unavailable: URL submissions skipped",
            "throttled": False,
        }

    quota = q["DailyQuota"]
    cands, unchecked, looked_up = url_candidates(a, site, stop)
    if unchecked:
        output.FAILS.append(
            f"Bing GetUrlInfo: {len(unchecked)} URLs of {urltools.bare(site)} not checked ({unchecked[0]})"
        )

    room = max(0, quota - reserve)
    res = (
        send(
            name,
            "SubmitUrlBatch",
            {"siteUrl": site, "urlList": [c["url"] for c in cands[:room]]},
        )
        if a.apply and cands[:room]
        else None
    )

    return {
        "site": site,
        "quota": quota,
        "candidates": cands,
        "room": room,
        "result": res,
        "looked_up": looked_up,
        "unchecked": len(unchecked),
        "unchecked_why": unchecked[0] if unchecked else None,
        "throttled": "throttled" in unchecked,
    }


def url_candidates(a, site, stop):
    """([{url, reason}] of the sitemap URLs to submit, why each URL that Bing could not be asked about was not
    checked, how many URLs Bing answered about). Once `stop` (the run's LookupStop) has stopped, every URL after
    it, here and in the sites after this one, is not checked."""
    urls = [u for sm in web.sitemaps_of(site) for u in web.sitemap_urls(sm)]
    cands, unchecked, host = [], [], urltools.bare(site)
    start = time.monotonic()
    for n, (loc, lm) in enumerate(urls, 1):
        if stop.why:
            unchecked.append(stop.why)
            continue

        if n % 10 == 1:
            output.progress(
                f"Bing: looking up URLs of {host} {n}/{len(urls)}{output.pace(start, n - 1, len(urls))}"
            )

        cols, why = bing_api.bing_lookup_values(*bing_api.url_info(site, loc))
        stop.record(why)
        if cols is None:
            unchecked.append(why)
        elif reason := url_reason(cols, lm, a.stale_days):
            cands.append({"url": loc, "reason": reason})

    return cands, unchecked, len(urls) - len(unchecked)


def url_reason(cols, lastmod, stale_days):
    """Why Bing should look at the page again, or None. cols = what Bing knows of it, lastmod = its sitemap date."""
    if not cols["b_known"]:
        return "unknown to Bing"
    if cols["b_crawled"] is None:
        return "never crawled"

    crawled = datetime.date.fromisoformat(cols["b_crawled"])
    if (when := web.lastmod_date(lastmod)) and crawled < when:
        return f"changed {lastmod[:10]}, crawled {crawled}"
    if (config.TODAY - crawled).days > stale_days:
        return f"last crawled {crawled}"

    return None


def banner(apply, stale_days):
    """The first line of a submit command: whether it writes, and when a sitemap counts as stale."""
    if apply:
        return f"[apply]APPLY[/]: sitemaps count as stale after {stale_days} days."

    return f"[dry]DRY RUN[/]: nothing is submitted; add --apply to submit. Sitemaps count as stale after {stale_days} days."


def site_place(url, site):
    """A sitemap or page URL without the scheme, and without the host too when it is on `site`."""
    # short_place decodes the raw place; escaping comes last, once, so a decoded "[" stays text in the markup
    return escape(
        output.short_place(urltools.bare(url), urltools.bare(site).rstrip("/"))
    )


def show_bing_submit(d):
    """The text of `bing submit`."""
    output.out.print(banner(d["apply"], d["stale_days"]))

    if not d["sitemaps"] and not d["urls"]:
        output.out.print("\n[good]Every sitemap is fresh. Nothing to submit.[/]")
        return

    if d["sitemaps"]:
        output.out.print()
        show_results(d["sitemaps"], ("site", "sitemap", "reason", "result"))
    else:
        output.out.print("\n[good]Every sitemap is fresh.[/]")

    for u in d["urls"]:
        show_url_plan(d, u)

    if d.get("throttled"):
        output.out.print(
            "\n[unsure]Bing throttled the URL lookups, so some URLs were not checked.[/] "
            "Run the command again later: it looks up the URLs again and plans from what Bing says then."
        )


def show_url_plan(d, u):
    """The URL submission planned for one site: a header line, what is left out, and each URL with its reason."""
    host = output.short(u["site"]).rstrip("/")
    if u.get("skipped"):
        output.out.print(f"\n{host}: [unsure]{escape(u['skipped'])}[/]")
        return

    left = u["unchecked"]
    note = bing_api.stop_note("throttled" if u["throttled"] else u["unchecked_why"])
    if left and not u["looked_up"]:
        output.out.print(
            f"\n{host}: [unsure]not checked: {escape(note)} ({plural_urls(left)} left)[/]"
        )
        return

    sending = min(len(u["candidates"]), u["room"])
    result = fmt_result(u["result"]) if u["result"] is not None else ""
    output.out.print(
        f"\n{host}: {len(u['candidates'])} URL candidates, quota left {u['quota']} (reserve {d['reserve']}), "
        f"submitting {sending}" + (f" {result}" if result else "")
    )

    if left:
        output.out.print(f"  [unsure]{left} more URLs not checked: {escape(note)}[/]")
    if len(u["candidates"]) > u["room"]:
        output.out.print(
            f"  [unsure]only {u['room']} can be submitted: the daily quota {u['quota']} minus the reserve {d['reserve']}[/]"
        )

    for i, c in enumerate(u["candidates"]):
        mark = "" if i < u["room"] else "[unsure]SKIPPED (quota)[/] "
        output.out.print(
            f"  {mark}{site_place(c['url'], u['site'])}  [muted]({escape(c['reason'])})[/]"
        )


def plural_urls(n):
    return output.plural(n, "URL")


def fmt_result(res):
    return (
        "[muted]-[/]"
        if res is None
        else "[good]submitted[/]"
        if res == "submitted"
        else f"[bad]{escape(res)}[/]"
    )


def force_reason(text):
    """A reason as a table cell. The reason "--force" shows as a bold red "forced"."""
    return "[force]forced[/]" if text == "--force" else escape(text)


LANG_SITEMAP = re.compile(r"/([a-z]{2}(?:-[A-Za-z]{2})?)/(?=[^/\[]*sitemap[^/\[]*\.xml)")


def sitemap_cell(markup):
    """A sitemap cell with the language folder of a per-language sitemap in bold, such as the en in /en/sitemap.xml."""
    return LANG_SITEMAP.sub(r"/[strong]\1[/]/", markup)


def show_results(rows, cols):
    """Table of planned submissions; cols are data keys."""
    t = output.table(*cols)
    for r in rows:
        t.add_row(
            *(
                sitemap_cell(site_place(r[c], r["site"]))
                if c == "sitemap" and "site" in r
                else sitemap_cell(output.short(r[c]))
                if c == "sitemap"
                else output.short(r[c])
                if c == "site"
                else fmt_result(r[c])
                if c == "result"
                else force_reason(r[c])
                if c == "reason"
                else escape(r[c])
                for c in cols
            )
        )

    output.out.print(t)


def failed(rows):
    return any(r["result"] not in (None, "submitted") for r in rows)


def cmd_bing_submit(a):
    d = plan_bing_submit(a, a.urls, a.reserve)
    return output.finish(
        a,
        d,
        show_bing_submit,
        1 if failed(d["sitemaps"] + d["urls"]) else 0,
    )


def google_sites(props, sites):
    """[(site, its sitemaps, its Search Console property or None)]. The property is the one of the scheme of the
    pages, which their sitemaps show: a Bing site may be http:// while the sitemap and the pages are https://."""
    rows = []
    for site in sites:
        sitemaps = web.sitemaps_of(site)
        rows.append(
            (
                site,
                sitemaps,
                google_api.property_of(urltools.page_base(site, sitemaps), props),
            )
        )

    return rows


def google_sitemap_reason(a, m):
    """Why Google should read the sitemap again, or None. m = Search Console's row for it, None when it has none."""
    n = (
        (config.TODAY - datetime.date.fromisoformat(m["lastDownloaded"][:10])).days
        if m and m.get("lastDownloaded")
        else None
    )

    if m is None:
        return "not in Search Console"
    if m.get("isPending"):
        return "pending"
    if a.force:
        return "--force"

    return f"last read {n} days ago" if n is not None and n > a.stale_days else None


def send_google(svc, prop, sitemap):
    """Submit one sitemap to Search Console and log it. Returns "submitted" or what went wrong."""
    try:
        google_api.ex(svc.sitemaps().submit(siteUrl=prop, feedpath=sitemap))
        res = "submitted"
    except Exception as e:
        res = output.msg(e, 80)

    output.progress(f"Google submit {sitemap}: {res}")
    log_write("submit", f"google {prop} {sitemap}", res)
    return res


def plan_google_submit(a, svc, known, sites, only=None):
    """(the rows for the Google sitemaps to read again, the sites with no Search Console property); with --apply
    each row is submitted. known = {property: {sitemap: its Search Console row}}, sites = google_sites().
    With `only`, the row of that sitemap, fresh or not."""
    rows, no_property = [], []
    # each result is shown in the table afterwards and recorded in writes.log; meanwhile it passes on the status line
    with output.live_progress("Google: checking sitemaps"):
        for site, sitemaps, prop in sites:
            if only:
                sitemaps = [sm for sm in sitemaps if sm == only]
                if not sitemaps:
                    continue

            if prop is None:
                no_property.append(urltools.bare(site).rstrip("/"))
                continue

            for sm in sitemaps:
                why = google_sitemap_reason(a, known[prop].get(sm))
                if why := why or (NAMED if only else None):
                    res = send_google(svc, prop, sm) if a.apply else None
                    rows.append({"sitemap": sm, "reason": why, "result": res})

    return rows, no_property


def show_submit(d, a):
    """The text of `submit`; a = its arguments."""
    output.out.print(banner(a.apply, a.stale_days))

    for name in d["not_connected"]:
        how = config.bing_how() if name == "Bing" else config.google_how()
        output.out.print(
            f"\n[unsure]{name} is not connected: skipped.[/]\n[muted]{escape(how)}[/]"
        )

    shown = [
        (name, rows)
        for name, rows in (
            ("bing", d["bing"]["sitemaps"] if d["bing"] else None),
            ("google", d["google"]),
        )
        if rows is not None
    ]
    if shown and not d["sitemap"] and not any(rows for _, rows in shown):
        output.out.print("\n[good]Every sitemap is fresh. Nothing to submit.[/]")
    else:
        for name, rows in shown:
            show_engine(d, name, rows)

    for host in d["no_property"]:
        output.out.print(f"\n[unsure]{escape(host)}[/]: not in Search Console, skipped")


def show_engine(d, name, rows):
    """One engine's section of `submit`: its header, then its table, or that it has nothing to submit."""
    nothing = (
        "[unsure]The sitemap is on no site of this engine: not submitted.[/]"
        if d["sitemap"]
        else "[good]Every sitemap is fresh.[/]"
    )
    if name == "bing":
        output.out.print("\n[bing]BING[/]")
        if rows:
            show_results(rows, ("site", "sitemap", "reason", "result"))
        else:
            output.out.print(nothing)
        return

    note = (
        " [muted](writing needs Full permission for the service account in Search Console)[/]"
        if d["apply"]
        else ""
    )
    output.out.print(f"\n[google]GOOGLE[/]{note}")

    if rows:
        show_results(rows, ("sitemap", "reason", "result"))
    else:
        output.out.print(nothing)


def chosen_engines(a):
    """(run Bing, run Google, the engines left out because they are not connected); it exits 2 when a wanted engine is not connected."""
    bing_on, google_on = config.bing_connected(), config.google_connected()
    if a.bing_only and not bing_on:
        config.bing_key()  # exit 2 with the message
    if a.google_only and not google_on:
        config.need_google()

    if not bing_on and not google_on:
        output.die(
            "neither engine is connected. Connect one or both:\n"
            "  indexwatch connect bing\n  indexwatch connect google\n"
            "To see what is set up: indexwatch doctor"
        )

    do_bing, do_google = bing_on and not a.google_only, google_on and not a.bing_only
    not_connected = [
        n
        for n, on, left_out in (
            ("Bing", bing_on, a.google_only),
            ("Google", google_on, a.bing_only),
        )
        if not on and not left_out
    ]

    return do_bing, do_google, not_connected


def cmd_submit(a):
    """Resubmit sitemaps to Bing and Google (dry run unless --apply)."""
    d = {
        "apply": a.apply,
        "sitemap": None,
        "bing": None,
        "google": None,
        "no_property": [],
        "not_connected": [],
    }

    do_bing, do_google, d["not_connected"] = chosen_engines(a)
    if a.sitemap is not None:
        d["sitemap"] = named_sitemap(a.sitemap)

    if do_google:  # a config problem must fail before the first write, so Google is set up before Bing submits anything
        svc = google_api.gsc(write=a.apply)
        sites = google_sites(google_api.gsc_props(svc), engines.all_sites())
        known = {
            p: {m["path"]: m for m in google_api.gsc_sitemaps(svc, p)}
            for p in {prop for _, _, prop in sites} - {None}
        }

    if do_bing:
        d["bing"] = plan_bing_submit(a, False, 5, d["sitemap"])
    if do_google:
        d["google"], d["no_property"] = plan_google_submit(
            a, svc, known, sites, d["sitemap"]
        )

    rows = (d["bing"] or {"sitemaps": []})["sitemaps"] + (d["google"] or [])
    bad = failed(rows) or (d["sitemap"] and not rows)
    return output.finish(a, d, lambda doc: show_submit(doc, a), 1 if bad else 0)


def sitemap_scan():
    """([every sitemap URL, in order, unique], [sitemaps that failed])."""
    urls, failed = [], []
    for site in engines.all_sites():
        for _sm, rows in web.site_sitemaps(site, failed):
            urls += [loc for loc, _ in rows or []]
    return list(dict.fromkeys(urls)), failed


def show_list_sync(d):
    output.out.print(
        "[apply]APPLY[/]"
        if d["apply"]
        else "[dry]DRY RUN[/] nothing is written; add --apply",
        f"- {escape(d['list'])}\n",
    )

    for u in d["add"]:
        output.out.print(f"[good]ADD   [/] {escape(u)}")
    for r in d["remove"]:
        output.out.print(
            f"[bad]REMOVE[/] {escape(r['line'])}  [muted]({r['reason']})[/]"
        )
    for u in d["stale"]:
        output.out.print(
            f"[unsure]STALE [/] {escape(u)}  [muted](not in any sitemap; kept)[/]"
        )

    output.out.print(
        f"\n{len(d['add'])} to add, {len(d['remove'])} to remove, {len(d['stale'])} stale (never removed)"
    )

    if d["written"]:
        output.out.print(
            f"[good]written[/], previous content in {escape(d['list'])}.bak"
        )

    for sm in d["failed_sitemaps"]:
        output.out.print(
            f"[bad]could not fetch sitemap[/] {escape(sm)}: the add list may be incomplete"
            + (", nothing written" if d["apply"] else "")
        )


def cmd_list_sync(a):
    path = Path(
        a.list or config.CFG["url_list"]
    ).resolve()  # a symlinked list is written through the link
    if not path.exists():
        output.die(
            f"No URL list at {url_list.with_tilde(path)}.\n"
            "  Create it with one URL per line, or point url_list in the config at it."
        )

    with output.status("reading sitemaps"):
        sitemap, failed = sitemap_scan()

    lines, newline, bom = url_list.read_list_lines(path)
    plan = url_list.plan_list(lines, sitemap)
    todo = bool(plan["add"] or plan["remove"])

    written = False
    if (
        a.apply and todo and not failed
    ):  # with a sitemap missing the add set may be incomplete: write nothing
        url_list.write_list(path, plan["lines"], newline, bom)
        written = True
        log_write(
            "list sync",
            str(path),
            f"written: {len(plan['add'])} added, {len(plan['remove'])} removed",
        )

    d = {
        "list": str(path),
        "apply": a.apply,
        "written": written,
        "failed_sitemaps": failed,
        "add": plan["add"],
        "remove": plan["remove"],
        "stale": plan["stale"],
    }

    return output.finish(
        a, d, show_list_sync, 3 if failed else 1 if todo and not a.apply else 0
    )


def log_write(command, target, result):
    """Append one line to writes.log in the data directory: what a command wrote outside the tool's own files."""
    line = json.dumps(
        {
            "time": config.utc_now(),
            "command": command,
            "target": target,
            "result": output.redact(result),
        }
    )

    try:
        folder = Path(config.CFG["data_dir"])
        store.private_dir(folder)
        fd = os.open(
            folder / "writes.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
        )
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        text = f"could not write writes.log: {output.msg(e)}"
        output.FAILS.append(text)
        output.note(text)
