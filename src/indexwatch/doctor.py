"""doctor: what is set up, what is missing, and the next step."""

import json
import sqlite3
from pathlib import Path

from rich.markup import escape
from rich.text import Text

from indexwatch import (
    bing_api,
    config,
    engines,
    google_api,
    output,
    store,
    urltools,
    web,
)


def history(doc):
    """The data directory and the history, read without creating anything."""
    folder = Path(config.CFG["data_dir"])
    doc["data"] = d = {
        "dir": str(folder),
        "snapshots": 0,
        "last": None,
        "problem": None,
        "tracked": [],
    }

    try:
        conn = store.open_ro(folder)
        try:
            done = store.finished_snapshots(conn)
            d["snapshots"], d["last"] = (
                len(done),
                max((s["finished"] for s in done), default=None),
            )
            d["tracked"] = store.tracked(conn)
        finally:
            conn.close()
    except store.StoreError as e:
        d["problem"] = output.redact(str(e))
    except sqlite3.Error as e:
        d["problem"] = f"cannot read history.db: {type(e).__name__}"


def check_bing(doc):
    doc["bing"] = b = {
        "state": "missing",
        "source": None,
        "verified": [],
        "unverified": [],
        "quota": None,
    }

    try:
        b["source"] = output.quietly(config.bing_source)
    except output.Die as e:  # an env file that is not UTF-8 text
        b.update(state="problem", problem=e.text)
        return

    if b["source"] is None:
        return

    b["state"], rows = bing_api.bing_state()
    if b["state"] == "ok":
        b["verified"], b["unverified"] = bing_api.split_sites(rows)
        if b["verified"] and (q := bing_api.bing_quota(b["verified"][0])):
            b["quota"] = {
                "site": b["verified"][0],
                "daily": q["DailyQuota"],
                "monthly": q["MonthlyQuota"],
            }
    else:
        b["status"] = rows


def check_google(doc):
    doc["google"] = g = {
        "state": "missing",
        "kind": None,
        "path": None,
        "email": None,
        "libraries": None,
        "properties": [],
        "write": None,
        "override": config.CFG["property"],
        "problem": None,
    }

    if problem := config.google_env_problem():
        g.update(state="problem", kind="environment", problem=problem)
        return

    src = config.google_source()
    if src is None:
        return

    g["kind"], g["path"] = src[0], str(src[1])
    try:
        import google.auth  # noqa: F401
        import googleapiclient.discovery  # noqa: F401

        g["libraries"] = True
    except ImportError:
        g.update(
            libraries=False,
            state="problem",
            problem="the Google libraries are not installed (pip install --upgrade indexwatch)",
        )
        return

    try:
        info = json.loads(src[1].read_text(encoding="utf-8"))
        g["email"] = info.get("client_email")
        if src[0] != "token" and info.get("type") != "service_account":
            raise ValueError
        if src[0] == "token":
            g["write"] = google_api.WRITE in (info.get("scopes") or [])
    except (OSError, UnicodeError, ValueError, AttributeError):
        g.update(
            state="problem",
            problem=config.unreadable_key(src[1]),
        )
        return

    try:
        svc = output.quietly(
            google_api.gsc
        )  # quiet, because die() would print the same message as the line below
    except output.Die as e:
        g.update(state="problem", problem=e.text.split("\n")[0])
        return

    try:
        entries = google_api.gsc_entries(svc)
    except Exception as e:
        if web.transient(e):
            output.FAILS.append(f"Google sites.list: {output.msg(e)}")
            g.update(state="network")
        else:
            g.update(
                state="problem",
                problem=f"Google refused the credentials: {output.msg(e, 100)}",
            )

        return

    g["state"] = "ok"
    g["properties"] = google_api.property_levels(entries)
    if src[0] != "token":
        g["write"] = any(p["level"] in google_api.CAN_WRITE for p in g["properties"])


def sitemap_locs(base):
    """The addresses listed by the first declared sitemap (else /sitemap.xml) that answers 2xx with a sitemap
    document; None when no sitemap does."""
    for sm in web.sitemaps_of(base) or [urltools.origin(base) + "/sitemap.xml"]:
        st, _, _, text = web.fetch_full(sm)
        if 200 <= st < 300 and web.SITEMAP_ROOT.search(text):
            try:
                rows = web.parse_sitemap(text) or web.parse_sitemap(text, "sitemap")
            except ValueError:
                rows = []

            return [loc for loc, _ in rows]

    return None


def check_sites(doc):
    """One row per site the engines and the config know."""
    b, g, d = doc["bing"], doc["google"], doc["data"]

    bases = {}
    for url in (
        *b["verified"],
        *(google_api.google_hosts() if g["state"] == "ok" else ()),
        *(f"https://{h}/" for h in config.CFG["sites"]),
    ):
        bases.setdefault(urltools.host(url), urltools.origin(url) + "/")

    props = [p["site"] for p in g["properties"] if p["level"] != "unverified"]
    locs = {h: sitemap_locs(base) for h, base in sorted(bases.items())}
    # the scheme of the pages, as in sync: a Bing site may be http:// while the pages are https://
    pages = {h: urltools.page_base(base, locs[h] or []) for h, base in bases.items()}

    doc["sites"] = [
        {
            "host": h,
            "bing": bing_api.sites_of_pages(b["verified"], pages[h])[0] is not None
            if b["state"] == "ok"
            else None,
            "property": google_api.property_of(pages[h], props)
            if g["state"] == "ok"
            else None,
            "sitemap": locs[h] is not None,
            "tracked": not d["tracked"] or h in d["tracked"],
        }
        for h in sorted(bases)
    ]


def check_untracked(doc):
    """The hosts that have Google impressions in the last 28 days and are not tracked: doc["untracked"] =
    [{host, property, urls}], the URLs counted as Google wrote them, as sync counts them. Every verified property
    is read; a property that cannot be read is named in doc["untracked_problems"], and a network failure counts as
    one failure of the run."""
    doc["untracked"], doc["untracked_problems"] = [], []
    if doc["google"]["state"] != "ok":
        return

    config.TODAY = config.today()
    tracked = {s["host"] for s in doc["sites"] if s["tracked"]}
    for p in doc["google"]["properties"]:
        if p["level"] == "unverified":
            continue

        seen, hosts = {}, {}
        try:
            google_api.google_page_traffic(28, p["site"], seen=seen)
        except Exception as e:
            if web.transient(e):
                output.FAILS.append(f"Google searchanalytics.query: {output.msg(e)}")

            doc["untracked_problems"].append(f"{p['site']}: {output.msg(e, 100)}")
            continue

        for url in seen:
            host = urltools.host(url)
            if host not in tracked:
                hosts[host] = hosts.get(host, 0) + 1

        doc["untracked"] += [
            {"host": h, "property": p["site"], "urls": n}
            for h, n in sorted(hosts.items())
        ]


def who(g):
    """What the Google credentials in use are, for a sentence that names the account to add."""
    return (
        "the browser login's account" if g["kind"] == "token" else "the service account"
    )


def next_markup(doc):
    """The advice for the closing line as markup: the commands in bold, anything from outside escaped."""
    b, g, sites = doc["bing"], doc["google"], doc["sites"]
    bing, google = (
        output.cmd("indexwatch connect bing"),
        output.cmd("indexwatch connect google"),
    )
    if b["state"] == "missing" and g["state"] == "missing":
        return f"run {bing}, or {google}"
    if "network" in (b["state"], g["state"]):
        return f"run {output.cmd('indexwatch doctor')} again when the network is back"

    if b["state"] == "rejected" and b["source"] == "environment":
        return "unset BING_API_KEY, or put a working key in it"
    if b["state"] == "rejected":
        return f"run {output.cmd('indexwatch connect bing --replace')}"
    if b["state"] == "problem":
        return f"fix the Bing check: {output.safe(b['problem'])}"

    if g["state"] == "problem":
        return f"fix the Google credentials: {output.safe(g['problem'])}"
    if b["state"] == "ok" and not b["verified"]:
        return f'add your site in Bing Webmaster Tools ({escape(config.BING_URL)}); "Import from Google Search Console" is the quick way'
    if g["state"] == "ok" and not g["properties"]:
        return f"add {output.safe(g['email'] or who(g))} as a user of the property in Search Console (Settings, Users and permissions)"

    for s in sites:
        if s["bing"] is False:
            return f"add {output.safe(s['host'])} in Bing Webmaster Tools ({escape(config.BING_URL)})"
        if g["state"] == "ok" and s["property"] is None:
            return f"add {output.safe(s['host'])} as a property in Search Console, with {output.safe(g['email'] or who(g))} as a user"

    for u in doc["untracked"]:
        entry = f'[sites."{u["host"]}"]'
        return f"track {output.safe(u['host'])}, which has Google impressions: add {output.safe(entry)} to the config"

    for s in sites:
        if not s["sitemap"]:
            return f"publish a sitemap for {output.safe(s['host'])} and list it in its robots.txt"

    sync = output.cmd("indexwatch sync")
    if doc["data"]["snapshots"] == 0:
        return f"run {sync}"

    return f"run {sync} every day or two"


def next_step(doc):
    """The advice as plain text, for the JSON document."""
    return Text.from_markup(next_markup(doc)).plain


STYLES = {"ok": "good", "missing": "unsure", "problem": "bad"}


def line(label, state, status="ok", detail="", *more):
    """One aligned row of the summary, then each of `more` under its detail. Every text is markup."""
    output.out.print(output.row(label, state, STYLES[status], detail), soft_wrap=True)
    for m in more:
        output.out.print(output.row("", detail=m), soft_wrap=True)


def show_doctor(doc):
    cfg = config.CFG["path"]
    if cfg.exists():
        line("Config", "found", "ok", f"[muted]{escape(str(cfg))}[/]")
    else:
        line("Config", "none", "ok", "[muted]the defaults are used (that is fine)[/]")

    show_data(doc["data"])
    show_bing(doc["bing"])
    show_google(doc["google"])
    show_sites(doc)
    show_untracked(doc)
    output.out.print(output.next_line(next_markup(doc)), soft_wrap=True)


def show_data(d):
    where = f"[muted]{escape(d['dir'])}[/]"
    if d["problem"]:
        line("History", "problem", "problem", escape(d["problem"]), where)
    elif d["snapshots"]:
        line(
            "History",
            output.plural(d["snapshots"], "snapshot"),
            "ok",
            f"the last one finished {store.minute(d['last'])} UTC",
            where,
        )
    else:
        line("History", "none yet", "missing", f"run: {output.cmd('indexwatch sync')}")


def show_bing(b):
    if b["state"] == "ok":
        line(
            "Bing",
            "connected",
            "ok",
            output.plural(len(b["verified"]), "verified site")
            + (
                f", [unsure]{len(b['unverified'])} not verified[/]"
                if b["unverified"]
                else ""
            )
            # a key that only lives in the shell is gone in the next terminal: say so
            + (
                " [muted](key from BING_API_KEY)[/]"
                if b["source"] == "environment"
                else ""
            ),
        )
    elif b["state"] == "missing":
        line(
            "Bing",
            "not connected",
            "missing",
            f"run: {output.cmd('indexwatch connect bing')}",
        )
    elif b["state"] == "rejected" and b["source"] == "environment":
        line(
            "Bing",
            "problem",
            "problem",
            f"the key in BING_API_KEY is not accepted (HTTP {b['status']})",
            "that variable is used before the stored key: unset it or put a working key in it",
        )
    elif b["state"] == "rejected":
        line(
            "Bing",
            "problem",
            "problem",
            f"the stored key is not accepted (HTTP {b['status']})",
            f"run: {output.cmd('indexwatch connect bing --replace')}",
        )
    elif b["state"] == "problem":
        line("Bing", "problem", "problem", escape(b["problem"]))
    else:
        line("Bing", "unreachable", "problem", "could not reach Bing; try again later")


KINDS = {
    "environment": "service account from GOOGLE_APPLICATION_CREDENTIALS",
    "file": "service account",
    "token": "browser login",
}


def show_google(g):
    if g["state"] == "missing":
        line(
            "Google",
            "not connected",
            "missing",
            f"run: {output.cmd('indexwatch connect google')}",
        )
        return

    if g["state"] == "problem":
        line("Google", "problem", "problem", escape(g["problem"]))
        return
    if g["state"] == "network":
        line(
            "Google", "unreachable", "problem", "could not reach Google; try again later"
        )
        return

    account = KINDS[g["kind"]] + (
        f" [strong]{escape(g['email'])}[/]" if g["email"] else ""
    )

    more = []
    if g["properties"]:
        n = len(g["properties"])
        more.append(
            f"{n} {'property' if n == 1 else 'properties'}: "
            + ", ".join(
                f"{escape(p['site'])} [muted]({p['level']})[/]" for p in g["properties"]
            )
        )
    elif g["kind"] == "token":
        more.append(
            f"log in with the Google account that owns the property: {output.cmd(config.GOOGLE_LOGIN)}"
        )
    else:
        more.append("add that address as a user of the property in Search Console")

    if g["override"]:
        more.append(
            f"[muted]the config's property setting forces one property:[/] {escape(g['override'])}"
        )

    if g["properties"] or g["kind"] == "token":
        more.append(write_text(g))

    if g["properties"]:
        line("Google", "connected", "ok", account, *more)
    else:
        line(
            "Google",
            "no property",
            "missing",
            f"{account} works, but sees no property",
            *more,
        )


def write_text(g):
    if g["write"]:
        return f"can submit sitemaps [muted]({escape('indexwatch submit --apply')})[/]"

    why = (
        f"the stored login can only read. Use: {output.cmd('indexwatch connect google --oauth FILE --write')}"
        if g["kind"] == "token"
        else "no property gives this account Full permission"
    )
    return f"[unsure]cannot submit sitemaps[/]: {why}"


def yes_no(v):
    return "[muted]-[/]" if v is None else "[good]yes[/]" if v else "[bad]no[/]"


def show_sites(doc):
    sites = doc["sites"]
    if not sites:
        output.out.print()
        line(
            "Sites",
            "none yet",
            "missing",
            f"name them: {output.cmd('indexwatch init example.com')}",
        )
        return

    google_on = doc["google"]["state"] == "ok"
    several = (
        len({s["property"] for s in sites if s["property"]}) > 1
    )  # else yes or no says enough

    untracked = not all(s["tracked"] for s in sites)
    cols = ["site", "Bing", "Google", "sitemap"] + (["tracked"] if untracked else [])
    t = output.table(*cols, title=f"Sites ({len(sites)})")
    for s in sites:
        google = (
            "[muted]-[/]"
            if not google_on
            else "[bad]no property[/]"
            if s["property"] is None
            else escape(s["property"])
            if several
            else "[good]yes[/]"
        )

        t.add_row(
            escape(s["host"]),
            yes_no(s["bing"]),
            google,
            "[good]found[/]" if s["sitemap"] else "[bad]not found[/]",
            *([yes_no(s["tracked"])] if untracked else []),
        )

    output.out.print()
    output.out.print(t)


def show_untracked(doc):
    if not (doc["untracked"] or doc["untracked_problems"]):
        return

    output.out.print("\n[strong]Not tracked[/]")
    for u in doc["untracked"]:
        output.out.print(f"  {escape(engines.untracked_text(u))}", soft_wrap=True)

    for text in doc["untracked_problems"]:
        output.out.print(
            f"  [bad]search data not read:[/] {escape(text)}", soft_wrap=True
        )


def cmd_doctor(a):
    doc = {
        "config": {
            "path": str(config.CFG["path"]),
            "exists": config.CFG["path"].exists(),
        }
    }

    for name, check in (
        ("data", lambda: history(doc)),
        ("bing", lambda: check_bing(doc)),
        ("google", lambda: check_google(doc)),
    ):
        try:
            check()
        except Exception as e:  # one check going wrong must not stop the others
            net = web.transient(e)
            if net:
                output.FAILS.append(f"{name}: {output.msg(e)}")

            text = f"the check failed: {output.msg(e, 150)}"
            if name == "data":
                doc["data"]["problem"] = text
            else:
                doc[name].update(state="network" if net else "problem", problem=text)

    check_sites(doc)
    check_untracked(doc)
    doc["next"] = next_step(doc)

    bad = (
        doc["bing"]["state"] == "rejected"
        or "problem" in (doc["bing"]["state"], doc["google"]["state"])
        or bool(doc["data"]["problem"])
    )
    return output.finish(a, doc, show_doctor, 1 if bad else 0)
