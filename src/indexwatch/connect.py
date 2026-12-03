"""connect bing, connect google and doctor: store the credentials, check what is set up."""

import contextlib
import getpass
import io
import json
import os
import sqlite3
import sys
import urllib.parse
from pathlib import Path

from rich.markup import escape

from indexwatch import cli, store

BING_URL = "https://www.bing.com/webmasters"
READ = "https://www.googleapis.com/auth/webmasters.readonly"
WRITE = "https://www.googleapis.com/auth/webmasters"
LEVELS = {
    "siteOwner": "owner",
    "siteFullUser": "full",
    "siteRestrictedUser": "restricted",
    "siteUnverifiedUser": "unverified",
}
CAN_WRITE = ("owner", "full")

BING_STEPS = f"""\
To get a Bing Webmaster API key (a few minutes):
  1. Sign in at {BING_URL}
  2. Open Settings, then API Access.
  3. Generate the key and copy it.
"""

GOOGLE_STEPS = """\
To connect Google with a service account (15 to 25 minutes, once):
  1. Create a project at https://console.cloud.google.com/ (or pick one you have).
  2. In that project enable "Google Search Console API":
     APIs & Services, Library, search for it, Enable.
  3. Create a service account: IAM & Admin, Service accounts, Create service account.
     Open it, go to Keys, Add key, Create new key, JSON. A .json file downloads.
  4. In Search Console (https://search.google.com/search-console) open the property,
     then Settings, Users and permissions, Add user. Paste the service account's
     e-mail address (it ends in .iam.gserviceaccount.com).
     Restricted is enough for reading. Full is needed for `indexwatch submit`.
     Do this for each property you want to see.
"""

OAUTH_NOTE = """\
Note: if your OAuth client is in "Testing" status with external users, Google
ends this login after 7 days and you must run this command again. A service
account does not have that limit (indexwatch connect google).
"""


def say(a, text=""):
    """Guidance goes to stdout, or to stderr with --json so that stdout holds the one document."""
    (cli.err if getattr(a, "json", False) else cli.out).print(
        text, markup=False, highlight=False, soft_wrap=True
    )


def write_private(path, data):
    """Write bytes to path. A new directory (and any new parent) gets mode 0700; the file is created with mode 0600 and
    replaces the old one atomically."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    try:
        store.private_dir(path.parent)
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        cli.die(f"cannot write {path}: {e.strerror}")


def ask(a, prompt, secret=False):
    """One line from the person. The prompt goes to stderr with --json."""
    try:
        if secret:
            return getpass.getpass(prompt).strip()
        say(a, prompt)
        return input().strip()
    except EOFError:
        cli.die("no answer given. Run the command again.")


# ---------------------------------------------------------------- connect bing
def bing_state(key=None):
    """(state, rows): "ok" with the site rows, "rejected" with the HTTP status, "network" with the status."""
    st, d = cli.bing("GetUserSites", tries=2, base=1.0, key=key)
    if st == 200 and isinstance(d, list):
        return "ok", d
    if st == 0 or st == 429 or st >= 500:
        return "network", st
    return "rejected", st


def put_env_key(path, key):
    """BING_API_KEY=key in the env file; its other lines stay."""
    try:
        old = (
            Path(path).read_text(encoding="utf-8-sig").splitlines()
            if Path(path).exists()
            else []
        )
    except (OSError, UnicodeError) as e:
        cli.die(f"cannot read {path}: {type(e).__name__}")
    keep = [
        x
        for x in old
        if not x.strip().removeprefix("export ").lstrip().startswith("BING_API_KEY=")
    ]
    write_private(path, ("\n".join([*keep, f"BING_API_KEY={key}"]) + "\n").encode())


def split_sites(rows):
    """(verified, unverified) site URLs of a GetUserSites answer."""
    ok = [r["Url"] for r in rows if r.get("IsVerified") is not False]
    return ok, [r["Url"] for r in rows if r.get("IsVerified") is False]


def cmd_connect_bing(a):
    old = cli.find_bing_key()
    if old and not a.replace:
        state, rows = bing_state(old)
        if state == "network":
            cli.die(
                "could not reach Bing, so the key in use could not be checked. Try again later.",
                3,
            )
        if state == "ok":
            ok, bad = split_sites(rows)
            # a key that only lives in the shell is gone in the next terminal: say where it is
            source = (
                "the BING_API_KEY variable of this shell; nothing is stored"
                if os.environ.get("BING_API_KEY")
                else "the stored key"
            )
            doc = {"already": True, "verified": ok, "unverified": bad, "source": source}
            return cli.finish(
                a,
                doc,
                lambda d: say(
                    a,
                    f"Bing is already connected: the key works and sees {len(ok)} verified sites.\nIt comes from {source}.\nTo store a different key: indexwatch connect bing --replace\nTo see everything: indexwatch doctor",
                ),
            )
        say(a, "The Bing key now in use is not accepted. Enter a new one.\n")
    if os.environ.get("BING_API_KEY"):
        say(
            a,
            "BING_API_KEY is set in your environment, and indexwatch uses that variable, not the stored key.\n"
            "The key you store now only takes effect once you unset the variable.\n",
        )
    if a.key_stdin:
        key = sys.stdin.read().strip()
    else:
        say(a, BING_STEPS)
        key = ask(a, "Paste the key here (it is not shown): ", secret=True)
    if not key:
        cli.die("no key given. Nothing was stored.")
    state, rows = bing_state(key)
    if state == "network":
        cli.die(
            "could not reach Bing, so the key could not be checked. Nothing was stored. Try again later.",
            3,
        )
    if state == "rejected":
        cli.die(
            f"Bing did not accept the key (HTTP {rows}). Nothing was stored.\nCopy the whole key from API Access, then run: indexwatch connect bing"
        )
    path = cli.CFG["env_file"]
    put_env_key(path, key)
    ok, bad = split_sites(rows)
    doc = {"already": False, "stored": str(path), "verified": ok, "unverified": bad}

    def render(d):
        say(
            a,
            f"Bing accepted the key. It is saved in {path} (only you can read it).\n"
            if not os.environ.get("BING_API_KEY")
            else f"Bing accepted the key and it is saved in {path} (only you can read it), but it is not in use yet.\n",
        )
        say(a, f"Verified sites ({len(ok)}):" + "".join(f"\n  {u}" for u in ok))
        if bad:
            say(
                a,
                f"\nNot verified yet ({len(bad)}), left out until Bing verifies them:"
                + "".join(f"\n  {u}" for u in bad),
            )
        say(
            a,
            f'\nA site missing? Add it in Bing Webmaster Tools ({BING_URL}). "Import from Google Search Console" there is the quick way.',
        )
        if os.environ.get("BING_API_KEY"):
            say(
                a,
                "BING_API_KEY is set in your environment and is used before this file. Unset it (unset BING_API_KEY) or put this key in it.",
            )
        say(a, "\nNext: indexwatch doctor")

    return cli.finish(a, doc, render)


# ---------------------------------------------------------------- connect google
def check_libraries():
    try:
        import google.auth  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
    except ImportError:
        cli.die(
            "the Google libraries are not installed. Run: pip install --upgrade indexwatch"
        )


def client(creds):
    import socket

    from googleapiclient.discovery import build

    socket.setdefaulttimeout(cli.CFG["timeout"])
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def user_credentials(path, write):
    """The stored OAuth user token as credentials, refreshed (and written back) when it has expired.
    With write, a token that can only read ends the command with exit 2."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(path))
    if write and WRITE not in (creds.scopes or []):
        cli.die(
            "the stored Google login can only read, and this command writes.\n"
            "Log in again with: indexwatch connect google --oauth CLIENT_SECRETS --write"
        )
    if creds.expired or not creds.token:
        try:
            creds.refresh(Request())
        except Exception as e:
            if type(e).__name__ != "RefreshError":
                raise
            cli.die(
                "the stored Google login has expired or was withdrawn.\n"
                "Log in again with: indexwatch connect google --oauth CLIENT_SECRETS\n"
                "(A client in Testing status with external users expires after 7 days.)"
            )
        write_private(path, creds.to_json().encode())
    return creds


def verify_google(a, creds, email=None):
    """List the properties the credentials can see and tell the person what that means."""
    try:
        entries = cli.gsc_entries(client(creds))
    except Exception as e:
        status = getattr(getattr(e, "resp", None), "status", None)
        text = f"{e} {getattr(e, 'content', b'')!r}"
        if status == 403 and (
            "has not been used" in text
            or "accessNotConfigured" in text
            or "SERVICE_DISABLED" in text
        ):
            cli.die(
                "Google says the Search Console API is not enabled in this project.\nEnable it (step 2), wait a minute, then run this command again. The credentials are stored."
            )
        if cli.transient(e):
            cli.die(
                f"could not reach Google ({cli.msg(e, 100)}). The credentials are stored.\nRun indexwatch doctor when the network is back.",
                3,
            )
        cli.die(f"Google did not accept the credentials: {cli.msg(e, 150)}")
    props = [
        {
            "site": e["siteUrl"],
            "level": LEVELS.get(e.get("permissionLevel"), e.get("permissionLevel")),
        }
        for e in entries
    ]
    seen = [p for p in props if p["level"] != "unverified"]

    def render(d):
        if not seen:
            say(
                a,
                "The credentials work, but they cannot see any Search Console property yet.",
            )
            if email:
                say(
                    a,
                    f"Add this e-mail address as a user of the property (Settings, Users and permissions, Add user):\n    {email}\nRestricted is enough for reading. Full is needed for `indexwatch submit`.",
                )
            say(a, "\nThen run: indexwatch doctor")
            return
        say(
            a,
            f"Google accepted the credentials. They see {len(seen)} properties:"
            + "".join(f"\n  {p['site']}  ({p['level']})" for p in seen),
        )
        if not any(p["level"] in CAN_WRITE for p in seen):
            say(
                a,
                "\nReading works. Full permission would be needed for `indexwatch submit`.",
            )
        say(a, "\nNext: indexwatch doctor")

    return props, render


def oauth_login(a):
    if a.key_file:
        cli.die("use either --key-file or --oauth, not both.")
    secrets = Path(a.oauth).expanduser()
    if not secrets.is_file():
        cli.die(
            f"{secrets} not found. Download the OAuth client file (type Desktop app) from the Google Cloud console."
        )
    from google_auth_oauthlib.flow import InstalledAppFlow

    say(
        a,
        "A browser window opens. Sign in with the Google account that owns the Search Console\nproperties and allow access. If no window opens, open the address shown below.\n",
    )
    flow = InstalledAppFlow.from_client_secrets_file(
        str(secrets), [WRITE if a.write else READ]
    )
    authorization_url = flow.authorization_url

    def show_url(**kwargs):
        url, state = authorization_url(**kwargs)
        say(a, f"Address: {url}\n")
        return url, state

    flow.authorization_url = (
        show_url  # the library would print it on stdout, before the JSON
    )
    creds = flow.run_local_server(port=0, authorization_prompt_message="")
    path = cli.token_path()
    write_private(path, creds.to_json().encode())
    props, render = verify_google(a, creds)
    doc = {
        "kind": "oauth",
        "stored": str(path),
        "write": bool(a.write),
        "properties": props,
    }

    def show(d):
        say(
            a,
            f"Login saved in {path} (only you can read it). Access: {'read and write' if a.write else 'read only'}.\n",
        )
        render(d)
        say(a, "\n" + OAUTH_NOTE)
        src = cli.google_source()
        if src and src[0] != "token":
            say(
                a,
                f"Note: the service account key in {src[1]} is used before this login. Remove it to use the login.",
            )

    return cli.finish(a, doc, show)


def read_key_file(path):
    """The parsed service account key at path; ends the command with exit 2 when it is something else."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        cli.die(
            f"cannot read {path} as a JSON file. Use the .json file the service account's Keys page downloaded."
        )
    if (
        isinstance(data, dict)
        and data.get("type") == "service_account"
        and data.get("client_email")
        and data.get("private_key")
    ):
        return data
    if isinstance(data, dict) and ("installed" in data or "web" in data):
        cli.die(
            f"{path} is an OAuth client file, not a service account key.\nFor a browser login use: indexwatch connect google --oauth {path}"
        )
    cli.die(
        f"{path} is not a service account key. It must be the JSON key of a service account\n(step 3 above: Keys, Add key, Create new key, JSON)."
    )


def cmd_connect_google(a):
    if a.write and not a.oauth:
        cli.die(
            "--write only goes with --oauth. A service account gets its rights from Search Console."
        )
    check_libraries()
    if a.oauth:
        return oauth_login(a)
    if a.key_file:
        given = a.key_file
    else:
        say(a, GOOGLE_STEPS)
        given = ask(a, "Path of the downloaded key file: ")
    src = Path(given.strip("\"' ")).expanduser()
    data = read_key_file(src)
    path = cli.CFG["credentials"]
    from google.oauth2 import service_account

    try:
        creds = service_account.Credentials.from_service_account_info(
            data, scopes=[READ]
        )
    except Exception as e:
        cli.die(
            f"{src} cannot be loaded as a service account key ({type(e).__name__}). Nothing was stored.\n"
            "Download a new key from the service account's Keys page."
        )
    write_private(path, src.read_bytes())
    email = data["client_email"]
    props, render = verify_google(a, creds, email)
    doc = {
        "kind": "service_account",
        "stored": str(path),
        "email": email,
        "properties": props,
    }

    def show(d):
        say(
            a,
            f"The key is saved in {path} (only you can read it).\nService account: {email}\n",
        )
        render(d)
        env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if env and Path(env).expanduser() != Path(path):
            say(
                a,
                f"Note: GOOGLE_APPLICATION_CREDENTIALS is set to {env} and is used before this file.",
            )

    return cli.finish(a, doc, show)


# ---------------------------------------------------------------- doctor
def history(a, doc):
    """The data directory and the history, read without creating anything."""
    folder = Path(cli.CFG["data_dir"])
    doc["data"] = d = {
        "dir": str(folder),
        "snapshots": 0,
        "last": None,
        "problem": None,
        "tracked": [],
    }
    if not (folder / "history.db").exists():
        return
    try:
        conn = sqlite3.connect(f"file:{folder / 'history.db'}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            done = [s for s in store.snapshots(conn) if s["finished"]]
            d["snapshots"], d["last"] = (
                len(done),
                max((s["finished"] for s in done), default=None),
            )
            d["tracked"] = store.tracked(conn)
        finally:
            conn.close()
    except sqlite3.Error as e:
        d["problem"] = f"cannot read history.db: {type(e).__name__}"


def check_bing(doc):
    doc["bing"] = b = {
        "state": "missing",
        "source": cli.bing_source(),
        "verified": [],
        "unverified": [],
        "quota": None,
    }
    if not cli.find_bing_key():
        return
    b["state"], rows = bing_state()
    if b["state"] == "ok":
        b["verified"], b["unverified"] = split_sites(rows)
        if b["verified"] and (q := cli.bing_quota(b["verified"][0])):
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
        "override": cli.CFG["property"],
        "problem": None,
    }
    if problem := cli.google_env_problem():
        g.update(state="problem", kind="environment", problem=problem)
        return
    src = cli.google_source()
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
            g["write"] = WRITE in (info.get("scopes") or [])
    except (OSError, UnicodeError, ValueError, AttributeError):
        g.update(
            state="problem",
            problem=f"{src[1]} cannot be read as a service account key or login",
        )
        return
    try:
        with contextlib.redirect_stderr(
            io.StringIO()
        ):  # die() would print what the line below says
            svc = cli.gsc()
    except cli.Die as e:
        g.update(state="problem", problem=e.text.split("\n")[0])
        return
    try:
        entries = cli.gsc_entries(svc)
    except Exception as e:
        if cli.transient(e):
            cli.FAILS.append(f"Google sites.list: {cli.msg(e)}")
            g.update(state="network")
        else:
            g.update(
                state="problem",
                problem=f"Google refused the credentials: {cli.msg(e, 100)}",
            )
        return
    g["state"] = "ok"
    g["properties"] = [
        {
            "site": e["siteUrl"],
            "level": LEVELS.get(e.get("permissionLevel"), e.get("permissionLevel")),
        }
        for e in entries
    ]
    if src[0] != "token":
        g["write"] = any(p["level"] in CAN_WRITE for p in g["properties"])


def sitemap_found(base):
    if cli.sitemaps_of(base):
        return True
    return 200 <= cli.fetch_full(cli.origin(base) + "/sitemap.xml")[0] < 300


def check_sites(doc):
    """One row per site the engines and the config know."""
    b, g, d = doc["bing"], doc["google"], doc["data"]
    bases = {}
    for url in (
        *b["verified"],
        *(cli.google_hosts() if g["state"] == "ok" else ()),
        *(f"https://{h}/" for h in cli.CFG["sites"]),
    ):
        bases.setdefault(
            urllib.parse.urlsplit(url).netloc.lower(), cli.origin(url) + "/"
        )
    bhosts = {urllib.parse.urlsplit(u).netloc.lower() for u in b["verified"]}
    props = [p["site"] for p in g["properties"] if p["level"] != "unverified"]
    doc["sites"] = [
        {
            "host": h,
            "bing": h in bhosts if b["state"] == "ok" else None,
            "property": cli.property_of(base, props) if g["state"] == "ok" else None,
            "sitemap": sitemap_found(base),
            "tracked": not d["tracked"] or h in d["tracked"],
        }
        for h, base in sorted(bases.items())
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
        return f'add your site in Bing Webmaster Tools ({BING_URL}); "Import from Google Search Console" is the quick way'
    if g["state"] == "ok" and not g["properties"]:
        return f"add {g['email'] or who(g)} as a user of the property in Search Console (Settings, Users and permissions)"
    for s in sites:
        if s["bing"] is False:
            return f"add {s['host']} in Bing Webmaster Tools ({BING_URL})"
        if g["state"] == "ok" and s["property"] is None:
            return f"add {s['host']} as a property in Search Console, with {g['email'] or who(g)} as a user"
    for s in sites:
        if not s["sitemap"]:
            return f"publish a sitemap for {s['host']} and list it in its robots.txt"
    if doc["data"]["snapshots"] == 0:
        return "run indexwatch sync"
    return "run indexwatch sync every day or two"


def show_doctor(doc):
    def line(status, name, text):
        color = {"ok": "green", "missing": "yellow"}.get(status, "red")
        cli.out.print(
            f"[{color}]{status:<8}[/] {name:<8} {escape(text)}", soft_wrap=True
        )

    cfg = cli.CFG["path"]
    line(
        "ok",
        "config",
        f"{cfg}" if cfg.exists() else "none, the defaults are used (that is fine)",
    )
    d = doc["data"]
    if d["problem"]:
        line("problem", "data", f"{d['dir']}: {d['problem']}")
    elif d["snapshots"]:
        line(
            "ok",
            "data",
            f"{d['dir']}: {d['snapshots']} snapshot{'s' if d['snapshots'] != 1 else ''}, the last one finished {d['last'][:16].replace('T', ' ')} UTC",
        )
    else:
        line("missing", "data", f"{d['dir']}: no snapshot yet. Run: indexwatch sync")
    b = doc["bing"]
    if b["state"] == "ok":
        q = b["quota"]
        line(
            "ok",
            "bing",
            f"key accepted, {len(b['verified'])} verified sites, {len(b['unverified'])} not verified"
            + (
                f"; URL submissions left today for {cli.bare(q['site']).rstrip('/')}: {q['daily']}"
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
    g = doc["google"]
    kinds = {
        "environment": "service account key from GOOGLE_APPLICATION_CREDENTIALS",
        "file": "service account key in the credentials file",
        "token": "browser login (google-token.json)",
    }
    if g["state"] == "missing":
        line("missing", "google", "no credentials. Run: indexwatch connect google")
    elif g["state"] == "problem":
        line("problem", "google", g["problem"])
    elif g["state"] == "network":
        line("problem", "google", "could not reach Google; try again later")
    else:
        who = f", {g['email']}" if g["email"] else ""
        if g["properties"]:
            line("ok", "google", f"{kinds[g['kind']]}{who}")
            line("ok", "google", f"sees {len(g['properties'])} properties:")
            for p in g["properties"]:
                cli.out.print(f"{'':18}{escape(p['site'])} ({p['level']})")
        else:
            line(
                "missing",
                "google",
                f"{kinds[g['kind']]}{who}: works, but sees no property. "
                "Add that address as a user of the property in Search Console",
            )
        if g["override"]:
            line(
                "ok", "google", f"config 'property' forces one property: {g['override']}"
            )
        if g["properties"] or g["kind"] == "token":
            if g["write"]:
                line("ok", "google", "writing (indexwatch submit --apply) is possible")
            else:
                why = (
                    "the stored login can only read. Use: indexwatch connect google --oauth FILE --write"
                    if g["kind"] == "token"
                    else "no property gives this account Full permission"
                )
                line("missing", "google", f"writing is not possible: {why}")
    if doc["sites"]:
        cli.out.print(f"\nsites ({len(doc['sites'])}):")
        for s in doc["sites"]:
            bits = [
                "Bing: " + ("-" if s["bing"] is None else "yes" if s["bing"] else "no"),
                "Search Console: "
                + ("-" if doc["google"]["state"] != "ok" else s["property"] or "none"),
                "sitemap: " + ("found" if s["sitemap"] else "not found"),
                "tracked: " + ("yes" if s["tracked"] else "no"),
            ]
            cli.out.print(
                f"  {escape(s['host'])}  " + "  ".join(escape(x) for x in bits)
            )
    else:
        cli.out.print("\nno sites yet")
    cli.out.print(f"\nnext: {escape(doc['next'])}")


def cmd_doctor(a):
    doc = {"config": {"path": str(cli.CFG["path"]), "exists": cli.CFG["path"].exists()}}
    for name, check in (
        ("data", lambda: history(a, doc)),
        ("bing", lambda: check_bing(doc)),
        ("google", lambda: check_google(doc)),
    ):
        try:
            check()
        except Exception as e:  # one check going wrong must not stop the others
            net = cli.transient(e)
            if net:
                cli.FAILS.append(f"{name}: {cli.msg(e)}")
            text = f"the check failed: {cli.msg(e, 150)}"
            if name == "data":
                doc["data"]["problem"] = text
            else:
                doc[name].update(state="network" if net else "problem", problem=text)
    check_sites(doc)
    doc["next"] = next_step(doc)
    bad = (
        doc["bing"]["state"] == "rejected"
        or "problem" in (doc["bing"]["state"], doc["google"]["state"])
        or bool(doc["data"]["problem"])
    )
    return cli.finish(a, doc, show_doctor, 1 if bad else 0)
