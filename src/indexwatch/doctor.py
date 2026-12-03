"""doctor: what is set up, what is missing, and the next step."""

import json
import sqlite3
import urllib.parse
from pathlib import Path

from rich.markup import escape

from indexwatch import bing_api, config, google_api, output, store, urltools, web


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
            done = [s for s in store.snapshots(conn) if s["finished"]]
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
        )  # die() would print what the line below says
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
        bases.setdefault(
            urllib.parse.urlsplit(url).netloc.lower(), urltools.origin(url) + "/"
        )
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
            host = urllib.parse.urlsplit(url).netloc.lower()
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


def next_step(doc):
    b, g, sites = doc["bing"], doc["google"], doc["sites"]
    if b["state"] == "missing" and g["state"] == "missing":
        return (
            "run indexwatch connect bing (a few minutes), or indexwatch connect google"
        )
    if "network" in (b["state"], g["state"]):
        return "run indexwatch doctor again when the network is back"
    if b["state"] == "rejected" and b["source"] == "environment":
        return "unset BING_API_KEY, or put a working key in it"
    if b["state"] == "rejected":
        return "run indexwatch connect bing --replace"
    if b["state"] == "problem":
        return f"fix the Bing check: {b['problem']}"
    if g["state"] == "problem":
        return f"fix the Google credentials: {g['problem']}"
    if b["state"] == "ok" and not b["verified"]:
        return f'add your site in Bing Webmaster Tools ({config.BING_URL}); "Import from Google Search Console" is the quick way'
    if g["state"] == "ok" and not g["properties"]:
        return f"add {g['email'] or who(g)} as a user of the property in Search Console (Settings, Users and permissions)"
    for s in sites:
        if s["bing"] is False:
            return f"add {s['host']} in Bing Webmaster Tools ({config.BING_URL})"
        if g["state"] == "ok" and s["property"] is None:
            return f"add {s['host']} as a property in Search Console, with {g['email'] or who(g)} as a user"
    for u in doc["untracked"]:
        return f'track {u["host"]}, which has Google impressions: add [sites."{u["host"]}"] to the config'
    for s in sites:
        if not s["sitemap"]:
            return f"publish a sitemap for {s['host']} and list it in its robots.txt"
    if doc["data"]["snapshots"] == 0:
        return "run indexwatch sync"
    return "run indexwatch sync every day or two"


def line(status, name, text):
    color = {"ok": "good", "missing": "unsure"}.get(status, "bad")
    output.out.print(f"[{color}]{status:<8}[/] {name:<8} {escape(text)}", soft_wrap=True)


def show_doctor(doc):
    cfg = config.CFG["path"]
    line(
        "ok",
        "config",
        f"{cfg}" if cfg.exists() else "none, the defaults are used (that is fine)",
    )
    show_data(doc["data"])
    show_bing(doc["bing"])
    show_google(doc["google"])
    show_sites(doc)
    show_untracked(doc)
    output.out.print(f"\nnext: {escape(doc['next'])}")


def show_data(d):
    if d["problem"]:
        line("problem", "data", f"{d['dir']}: {d['problem']}")
    elif d["snapshots"]:
        line(
            "ok",
            "data",
            f"{d['dir']}: {d['snapshots']} snapshot{'s' if d['snapshots'] != 1 else ''}, the last one finished {store.minute(d['last'])} UTC",
        )
    else:
        line("missing", "data", f"{d['dir']}: no snapshot yet. Run: indexwatch sync")


def show_bing(b):
    if b["state"] == "ok":
        q = b["quota"]
        line(
            "ok",
            "bing",
            f"key accepted, {len(b['verified'])} verified sites, {len(b['unverified'])} not verified"
            + (
                f"; URL submissions left today for {urltools.bare(q['site']).rstrip('/')}: {q['daily']}"
                if q
                else ""
            )
            + f"; key from {'the BING_API_KEY variable' if b['source'] == 'environment' else 'the env file'}",
        )
    elif b["state"] == "missing":
        line("missing", "bing", "no key. Run: indexwatch connect bing")
    elif b["state"] == "rejected" and b["source"] == "environment":
        line(
            "problem",
            "bing",
            f"the key from the BING_API_KEY variable is not accepted (HTTP {b['status']}). "
            "That variable is used before the stored key: unset it or put a working key in it",
        )
    elif b["state"] == "rejected":
        line(
            "problem",
            "bing",
            f"the key in the env file is not accepted (HTTP {b['status']}). Run: indexwatch connect bing --replace",
        )
    elif b["state"] == "problem":
        line("problem", "bing", b["problem"])
    else:
        line("problem", "bing", "could not reach Bing; try again later")


def show_google(g):
    if g["state"] == "missing":
        line("missing", "google", "no credentials. Run: indexwatch connect google")
    elif g["state"] == "problem":
        line("problem", "google", g["problem"])
    elif g["state"] == "network":
        line("problem", "google", "could not reach Google; try again later")
    else:
        show_google_account(g)
        if g["override"]:
            line(
                "ok", "google", f"config 'property' forces one property: {g['override']}"
            )
        if g["properties"] or g["kind"] == "token":
            show_google_write(g)


def show_google_account(g):
    """The credentials in use and the properties they see."""
    kinds = {
        "environment": "service account key from GOOGLE_APPLICATION_CREDENTIALS",
        "file": "service account key in the credentials file",
        "token": "browser login (google-token.json)",
    }
    account = f", {g['email']}" if g["email"] else ""
    if g["properties"]:
        line("ok", "google", f"{kinds[g['kind']]}{account}")
        line("ok", "google", f"sees {len(g['properties'])} properties:")
        for p in g["properties"]:
            output.out.print(f"{'':18}{escape(p['site'])} ({p['level']})")
    else:
        line(
            "missing",
            "google",
            f"{kinds[g['kind']]}{account}: works, but sees no property. "
            + (
                f"Log in with the Google account that owns the property: {config.GOOGLE_LOGIN}"
                if g["kind"] == "token"
                else "Add that address as a user of the property in Search Console"
            ),
        )


def show_google_write(g):
    if g["write"]:
        line("ok", "google", "writing (indexwatch submit --apply) is possible")
    else:
        why = (
            "the stored login can only read. Use: indexwatch connect google --oauth FILE --write"
            if g["kind"] == "token"
            else "no property gives this account Full permission"
        )
        line("missing", "google", f"writing is not possible: {why}")


def show_sites(doc):
    if not doc["sites"]:
        output.out.print("\nno sites yet")
        return
    output.out.print(f"\nsites ({len(doc['sites'])}):")
    for s in doc["sites"]:
        bits = [
            "Bing: " + ("-" if s["bing"] is None else "yes" if s["bing"] else "no"),
            "Search Console: "
            + ("-" if doc["google"]["state"] != "ok" else s["property"] or "none"),
            "sitemap: " + ("found" if s["sitemap"] else "not found"),
            "tracked: " + ("yes" if s["tracked"] else "no"),
        ]
        output.out.print(f"  {escape(s['host'])}  " + "  ".join(escape(x) for x in bits))


def show_untracked(doc):
    for u in doc["untracked"]:
        n = u["urls"]
        line(
            "missing",
            "google",
            f"{u['host']} has {n} URL{'s' if n != 1 else ''} with Google impressions in the last 28 days; "
            f'to track it add [sites."{u["host"]}"] to the config',
        )
    for text in doc["untracked_problems"]:
        line("problem", "google", f"search data not read: {text}")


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
