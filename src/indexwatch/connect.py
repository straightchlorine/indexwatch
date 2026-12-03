"""connect bing and connect google: store the credentials and check that the engine accepts them."""

import getpass
import json
import os
import sys
from pathlib import Path

from indexwatch import bing_api, config, google_api, output, web

BING_STEPS = f"""\
To get a Bing Webmaster API key (a few minutes):
  1. Sign in at {config.BING_URL}
  2. Open Settings, then API Access.
  3. Generate the key and copy it.
"""

GOOGLE_STEPS = f"""\
To connect Google with a service account (15 to 25 minutes, once):
  1. Create a project at https://console.cloud.google.com/ (or pick one you have).
  2. In that project enable "Google Search Console API":
     APIs & Services, Library, search for it, Enable.
  3. Create a service account: IAM & Admin, Service accounts, Create service account.
     Open it, go to Keys, Add key, Create new key, JSON. A .json file downloads.
     If your organization blocks key creation (the policy
     iam.disableServiceAccountKeyCreation), log in with your own Google account
     instead: {config.GOOGLE_LOGIN}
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
    (output.err if getattr(a, "json", False) else output.out).print(
        text, markup=False, highlight=False, soft_wrap=True
    )


def ask(a, prompt, instead, secret=False):
    """One line from the person. The prompt goes to stderr with --json. `instead` is the option that gives the answer
    without a prompt, for a run with no terminal."""
    try:
        if secret:
            if not sys.stdin.isatty():
                output.die(
                    f"stdin is not a terminal, so there is nobody to ask. Use {instead}."
                )

            return getpass.getpass(prompt).strip()

        say(a, prompt)
        return input().strip()
    except EOFError:
        output.die(f"no answer given. Use {instead} to give it without a prompt.")


# ---------------------------------------------------------------- connect bing
def put_env_key(path, key):
    """BING_API_KEY=key in the env file; its other lines stay."""
    try:
        old = config.env_lines(path)
    except OSError as e:
        output.die(f"cannot read {path}: {type(e).__name__}")

    keep = [x for x in old if config.env_key_value(x) is None]
    config.write_private(
        path, ("\n".join([*keep, f"BING_API_KEY={key}"]) + "\n").encode()
    )


def already_connected(a, old):
    """The key in use (`old`) is checked: when it works, say so and return the exit code. None when it is not
    accepted, after saying so; a Bing that cannot be reached ends the command."""
    state, rows = bing_api.bing_state(old)
    if state == "network":
        output.die(
            "could not reach Bing, so the key in use could not be checked. Try again later.",
            3,
        )

    if state == "ok":
        ok, bad = bing_api.split_sites(rows)
        # a key that only lives in the shell is gone in the next terminal: say where it is
        source = (
            "the BING_API_KEY variable of this shell; nothing is stored"
            if os.environ.get("BING_API_KEY")
            else "the stored key"
        )
        doc = {"already": True, "verified": ok, "unverified": bad, "source": source}
        return output.finish(
            a,
            doc,
            lambda d: say(
                a,
                f"Bing is already connected: the key works and sees {len(ok)} verified sites.\nIt comes from {source}.\nTo store a different key: indexwatch connect bing --replace\nTo see everything: indexwatch doctor",
            ),
        )

    say(a, "The Bing key now in use is not accepted. Enter a new one.\n")


def checked_bing_key(key):
    """The site rows Bing answers with for this key. A key Bing does not accept ends the command with exit 2, a Bing
    that cannot be reached with exit 3, both with nothing stored."""
    state, rows = bing_api.bing_state(key)
    if state == "network":
        output.die(
            "could not reach Bing, so the key could not be checked. Nothing was stored. Try again later.",
            3,
        )
    if state == "rejected":
        output.die(
            f"Bing did not accept the key (HTTP {rows}). Nothing was stored.\nCopy the whole key from API Access, then run: indexwatch connect bing"
        )

    return rows


def new_bing_key(a):
    """(the key the person gives, the site rows Bing answers with); a key Bing does not accept ends the command."""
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
        key = ask(
            a, "Paste the key here (it is not shown): ", "--key-stdin", secret=True
        )

    if not key:
        output.die("no key given. Nothing was stored.")

    return key, checked_bing_key(key)


def show_bing_stored(a, path, ok, bad):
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
        f'\nA site missing? Add it in Bing Webmaster Tools ({config.BING_URL}). "Import from Google Search Console" there is the quick way.',
    )
    if os.environ.get("BING_API_KEY"):
        say(
            a,
            "BING_API_KEY is set in your environment and is used before this file. Unset it (unset BING_API_KEY) or put this key in it.",
        )

    say(a, "\nNext: indexwatch doctor")


def cmd_connect_bing(a):
    old = config.find_bing_key()
    if old and not a.replace:
        done = already_connected(a, old)
        if done is not None:
            return done

    key, rows = new_bing_key(a)
    path = config.CFG["env_file"]
    put_env_key(path, key)
    ok, bad = bing_api.split_sites(rows)
    doc = {"already": False, "stored": str(path), "verified": ok, "unverified": bad}
    return output.finish(a, doc, lambda d: show_bing_stored(a, path, ok, bad))


# ---------------------------------------------------------------- connect google
def check_libraries():
    try:
        import google.auth  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
    except ImportError:
        output.die(
            "the Google libraries are not installed. Run: pip install --upgrade indexwatch"
        )


def google_verdict(creds):
    """What Google says to these credentials: ("ok", the property entries), ("setup", None) when only the project's
    setup stands in the way, ("network", the error) or ("rejected", the error)."""
    try:
        return "ok", google_api.gsc_entries(google_api.client(creds))
    except Exception as e:
        status = getattr(getattr(e, "resp", None), "status", None)
        text = f"{e} {getattr(e, 'content', b'')!r}"
        if status == 403 and (
            "has not been used" in text
            or "accessNotConfigured" in text
            or "SERVICE_DISABLED" in text
        ):
            return "setup", None

        if web.transient(e):
            return "network", output.msg(e, 100)

        return "rejected", output.msg(e, 150)


def verify_google(a, creds, save, email=None):
    """List the properties the credentials can see and tell the person what that means. save() writes the credentials.
    It runs when they are good, and when only the project's setup or the network stands in the way; Google rejecting
    them leaves what is stored as it was."""
    state, found = google_verdict(creds)
    if state == "setup":
        save()
        output.die(
            "Google says the Search Console API is not enabled in this project.\nEnable it (APIs & Services, Library, Google Search Console API), wait a minute, then run this command again. The credentials are stored."
        )

    if state == "network":
        save()
        output.die(
            f"could not reach Google ({found}). The credentials are stored.\nRun indexwatch doctor when the network is back.",
            3,
        )

    if state == "rejected":
        in_use = config.google_source()
        output.die(
            f"Google did not accept the credentials: {found}\nNothing was stored."
            + (f" The credentials in use are still {in_use[1]}." if in_use else "")
        )

    entries = found
    save()
    props = google_api.property_levels(entries)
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
            else:
                say(
                    a,
                    f"Log in with the Google account that owns the property: {config.GOOGLE_LOGIN}",
                )

            say(a, "\nThen run: indexwatch doctor")
            return

        say(
            a,
            f"Google accepted the credentials. They see {len(seen)} properties:"
            + "".join(f"\n  {p['site']}  ({p['level']})" for p in seen),
        )
        if not any(p["level"] in google_api.CAN_WRITE for p in seen):
            say(
                a,
                "\nReading works. Full permission would be needed for `indexwatch submit`.",
            )

        say(a, "\nNext: indexwatch doctor")

    return props, render


def note_other_credentials(a, stored, what):
    """Say when the credentials just stored are not the ones indexwatch uses: a broken GOOGLE_APPLICATION_CREDENTIALS
    stops every command, a working one or the other kind of stored credentials is used first."""
    if problem := config.google_env_problem():
        say(a, f"Note: {problem}\nindexwatch cannot use {what} until that is fixed.")
    elif (src := config.google_source()) and src[1] != Path(stored):
        if src[0] == "environment":
            say(
                a,
                f"Note: GOOGLE_APPLICATION_CREDENTIALS is set to {src[1]} and is used before {what}. Unset it to use {what}.",
            )
        else:
            say(
                a,
                f"Note: the service account key in {src[1]} is used before {what}. Remove it to use {what}.",
            )


def oauth_login(a):
    if a.key_file:
        output.die("use either --key-file or --oauth, not both.")

    secrets = Path(a.oauth).expanduser()
    if not secrets.is_file():
        output.die(
            f"{secrets} not found. Download the OAuth client file (type Desktop app) from the Google Cloud console."
        )

    from google_auth_oauthlib.flow import InstalledAppFlow

    say(
        a,
        "A browser window opens. Sign in with the Google account that owns the Search Console\nproperties and allow access. If no window opens, open the address shown below.\n",
    )
    flow = InstalledAppFlow.from_client_secrets_file(
        str(secrets), [google_api.WRITE if a.write else google_api.READ]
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

    path = config.token_path()
    props, render = verify_google(
        a, creds, lambda: config.write_private(path, creds.to_json().encode())
    )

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
        note_other_credentials(a, path, "this login")

    return output.finish(a, doc, show)


def read_key_file(path):
    """The parsed service account key at path; ends the command with exit 2 when it is something else."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        output.die(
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
        output.die(
            f"{path} is an OAuth client file, not a service account key.\nFor a browser login use: indexwatch connect google --oauth {path}"
        )

    output.die(
        f"{path} is not a service account key. It must be the JSON key of a service account\n(its Keys page: Add key, Create new key, JSON)."
    )


def load_service_account(src):
    """(the parsed key at src, its credentials with the read scope); a file that is no usable key ends the command
    with exit 2."""
    data = read_key_file(src)
    from google.oauth2 import service_account

    try:
        creds = service_account.Credentials.from_service_account_info(
            data, scopes=[google_api.READ]
        )
    except Exception as e:
        output.die(
            f"{src} cannot be loaded as a service account key ({type(e).__name__}). Nothing was stored.\n"
            "Download a new key from the service account's Keys page."
        )

    return data, creds


def cmd_connect_google(a):
    if a.write and not a.oauth:
        output.die(
            "--write only goes with --oauth. A service account gets its rights from Search Console."
        )

    check_libraries()
    if a.oauth:
        return oauth_login(a)
    if a.key_file:
        given = a.key_file
    else:
        say(a, GOOGLE_STEPS)
        given = ask(a, "Path of the downloaded key file: ", "--key-file PATH")

    src = Path(given.strip("\"' ")).expanduser()
    data, creds = load_service_account(src)
    path = config.CFG["credentials"]
    email = data["client_email"]
    props, render = verify_google(
        a, creds, lambda: config.write_private(path, src.read_bytes()), email
    )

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
        note_other_credentials(a, path, "this file")

    return output.finish(a, doc, show)
