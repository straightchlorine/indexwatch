"""init: write the config file, and take the credentials and the sites from the environment."""

import contextlib
import json
import os
import tomllib
from pathlib import Path

from rich.markup import escape

from indexwatch import config, connect, engines, output, urltools

HEADER = """\
# Config written by `indexwatch init`.
# Every key is optional; the README lists them.
"""


def elsewhere():
    """True when the config is not in the default config folder."""
    return config.CFG["path"].parent.resolve() != config.default_dir().resolve()


def bing_plan(raw):
    """(the Bing entry of the document, the key to store or None). A key in BING_API_KEY is checked with Bing; it is
    stored only when the env file holds no key, and a stored key is never replaced."""
    path = config.CFG["env_file"]
    stored = config.stored_bing_key(path)
    env = os.environ.get("BING_API_KEY", "")
    entry = {"state": "missing", "path": None, "differs": False}

    if env:
        output.KEY = env
        connect.checked_bing_key(env)
        if not stored:
            return {**entry, "state": "stored", "path": str(path)}, env

        return {
            **entry,
            "state": "kept",
            "path": str(path),
            "differs": stored != env,
        }, None

    if stored:
        return {**entry, "state": "kept", "path": str(path)}, None

    default = config.default_dir() / ".env"
    if elsewhere() and "env_file" not in raw and config.stored_bing_key(default):
        return {**entry, "state": "pointed", "path": str(default)}, None

    return entry, None


def check_google_key(src):
    """The bytes of the service account key at src once Google accepts it; anything else ends the command with
    nothing stored."""
    connect.check_libraries()
    _, creds = connect.load_service_account(src)
    state, detail = connect.google_verdict(creds)
    if state == "setup":
        output.die(
            "Google says the Search Console API is not enabled in this project.\n"
            "Enable it (APIs & Services, Library, Google Search Console API), wait a minute, then run indexwatch init again. Nothing was stored."
        )

    if state == "network":
        output.die(
            f"could not reach Google ({detail}), so the key in GOOGLE_APPLICATION_CREDENTIALS could not be checked. Nothing was stored. Try again later.",
            3,
        )

    if state == "rejected":
        output.die(
            f"Google did not accept the key in GOOGLE_APPLICATION_CREDENTIALS: {detail}\nNothing was stored."
        )

    return src.read_bytes()


def google_plan(raw):
    """(the Google entry of the document, the key file's bytes to store or None). The login token has no config key,
    so it is only named when the default folder has one."""
    path = config.CFG["credentials"]
    env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    entry = {"state": "missing", "path": None, "differs": False, "token": None}

    token = config.default_dir() / "google-token.json"
    if elsewhere() and token.is_file() and not config.token_path().is_file():
        entry["token"] = str(token)

    if env:
        key = check_google_key(Path(env).expanduser())
        if not path.is_file():
            return {**entry, "state": "stored", "path": str(path)}, key

        try:
            differs = path.read_bytes() != key
        except OSError:
            differs = True

        return {**entry, "state": "kept", "path": str(path), "differs": differs}, None

    if path.is_file():
        return {**entry, "state": "kept", "path": str(path)}, None

    default = config.default_dir() / "credentials.json"
    if elsewhere() and "credentials" not in raw and default.is_file():
        return {**entry, "state": "pointed", "path": str(default)}, None

    return entry, None


def settings(a, raw, bing, google):
    """({top-level key: value} to add, [keys left as they are]). A key the config has is never changed."""
    wanted = {}
    if a.data_dir:
        wanted["data_dir"] = os.path.abspath(os.path.expanduser(a.data_dir))

    if a.url_list:
        wanted["url_list"] = os.path.abspath(os.path.expanduser(a.url_list))

    keys, left = {}, []
    for key, value in wanted.items():
        if key not in raw:
            keys[key] = value
        elif str(Path(raw[key]).expanduser()) != value:
            left.append(key)

    if bing["state"] == "pointed":
        keys["env_file"] = bing["path"]

    if google["state"] == "pointed":
        keys["credentials"] = google["path"]

    return keys, left


def new_hosts(a):
    """The hosts to add: the arguments, then the hosts the connected engines know, that the config does not have."""
    found, _ = engines.discover()
    named = [urltools.clean_host(h) for h in a.hosts]
    every = dict.fromkeys(named + [s["host"] for s in found])
    return [h for h in every if h not in config.CFG["sites"]]


def first_table(lines):
    """The index of the first table header; len(lines) when the file has none. A line that starts with [ inside an
    array or a string is no header: only before a real header does the text parse."""
    for i, line in enumerate(lines):
        if line.lstrip().startswith("["):
            try:
                tomllib.loads("".join(lines[:i]))
            except tomllib.TOMLDecodeError:
                continue

            return i

    return len(lines)


def table(host):
    return f"[sites.{json.dumps(host)}]\n"


def key_lines(keys):
    return "".join(f"{k} = {json.dumps(v)}\n" for k, v in keys.items())


def updated_text(old, keys, hosts):
    """The old text with the new keys before its first table and the new tables at its end; no line of it changes."""
    lines = old.splitlines(keepends=True)
    if keys:
        at = first_table(lines)
        if at == len(lines):
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"

            lines.append(key_lines(keys))
        else:
            while at > 0 and lines[at - 1].lstrip().startswith("#"):
                at -= 1  # the comment above a table belongs to it

            lines.insert(at, key_lines(keys) + "\n")

    text = "".join(lines)
    if hosts:
        if text and not text.endswith("\n"):
            text += "\n"

        if text.strip() and not text.endswith("\n\n"):
            text += "\n"

        text += "\n".join(table(h) for h in hosts)

    return text


def new_text(keys, hosts):
    parts = [HEADER, *([key_lines(keys)] if keys else []), *map(table, hosts)]
    return "\n".join(parts)


def write_checked(path, text, old):
    """Write the config and load it again. A file that does not load is put back as it was (no file, for a new one) and
    the command ends with exit 2."""
    real = path.resolve()
    made = not real.parent.exists()
    mode = real.stat().st_mode & 0o777 if old is not None else 0o600

    config.write_private(path, text.encode())
    real.chmod(mode)

    try:
        config.load_config()
    except output.Die:
        if old is None:
            real.unlink(missing_ok=True)
            if made:
                with contextlib.suppress(OSError):
                    real.parent.rmdir()
        else:
            config.write_private(path, old)
            real.chmod(mode)

        output.err.print(
            "The config file was left as it was.", markup=False, highlight=False
        )
        raise


def next_step(bing, google):
    """sync when an engine is connected, else doctor, which says what is missing."""
    connected = any(x["state"] != "missing" for x in (bing, google))
    return "indexwatch sync" if connected else "indexwatch doctor"


def row(a, label, state="", style="good", detail=""):
    connect.say(a, output.row(label, state, style, detail), markup=True)


def engine_rows(a, name, x, env, replace):
    """The row of one engine: its key stored, kept, pointed at, or not connected."""
    where = f"[muted]{escape(str(x['path']))}[/]"
    if x["state"] == "stored":
        row(
            a,
            name,
            "connected",
            detail=f"the key in {env} works, stored in {where} (only you can read it)",
        )
    elif x["state"] == "kept" and x["differs"]:
        row(
            a,
            name,
            "key kept",
            "unsure",
            f"{env} has a different key; the one in {where} is kept",
        )
        row(a, "", detail=f"to replace it: {output.cmd(replace)}")
    elif x["state"] == "kept":
        row(a, name, "connected", detail=f"the key in {where} is kept")
    elif x["state"] == "pointed":
        row(
            a,
            name,
            "connected",
            detail=f"the config points at the key in {where} (not copied)",
        )
    else:
        row(
            a,
            name,
            "not connected",
            "unsure",
            f"run: {output.cmd(f'indexwatch connect {name.lower()}')}",
        )


def render(a, d):
    c = d["credentials"]
    path = f"[muted]{escape(d['config'])}[/]"
    if d["created"]:
        row(a, "Config", "created", detail=path)
    elif d["keys_added"] or d["sites_added"]:
        row(a, "Config", "updated", detail=path)
    else:
        row(a, "Config", "unchanged", "muted", f"{path}, already complete")

    if d["keys_added"]:
        row(a, "", detail=f"settings added: {escape(', '.join(d['keys_added']))}")

    if d["keys_left"]:
        row(
            a,
            "",
            detail=f"[muted]settings the config already has, left as they are: {escape(', '.join(d['keys_left']))}[/]",
        )

    connect.say(a)
    engine_rows(
        a, "Bing", c["bing"], "BING_API_KEY", "indexwatch connect bing --replace"
    )
    engine_rows(
        a,
        "Google",
        c["google"],
        "GOOGLE_APPLICATION_CREDENTIALS",
        "indexwatch connect google --key-file PATH",
    )

    if c["google"]["token"]:
        row(
            a,
            "",
            detail=f"[muted]a Google login is stored in {escape(str(c['google']['token']))}; this config does not use it[/]",
        )
        row(
            a,
            "",
            detail=f"to log in here: {output.cmd('indexwatch connect google --oauth CLIENT_SECRETS')}",
        )

    if d["sites_added"]:
        # one host per line, under the detail column: a comma list of a dozen hosts wraps across the label column
        first, *rest = d["sites_added"]
        row(a, "Sites", f"{len(d['sites_added'])} added", detail=escape(first))
        for host in rest:
            row(a, "", detail=escape(host))
    elif not config.CFG["sites"]:
        row(
            a,
            "Sites",
            "none yet",
            "unsure",
            f"name them: {output.cmd('indexwatch init example.com')}, or connect an engine and run init again",
        )


def cmd_init(a):
    path = config.CFG["path"]
    old = path.read_bytes() if path.exists() else None
    raw = tomllib.loads(old.decode("utf-8")) if old is not None else {}

    bing, bing_key = bing_plan(raw)
    google, google_key = google_plan(raw)
    keys, left = settings(a, raw, bing, google)

    if bing["state"] == "pointed":
        config.CFG["env_file"] = Path(bing["path"])

    if google["state"] == "pointed":
        config.CFG["credentials"] = Path(google["path"])

    hosts = new_hosts(a)
    text = (
        new_text(keys, hosts)
        if old is None
        else updated_text(old.decode("utf-8"), keys, hosts)
    )

    if old is None or text.encode() != old:
        write_checked(path, text, old)

    if bing_key:
        connect.put_env_key(config.CFG["env_file"], bing_key)

    if google_key:
        config.write_private(config.CFG["credentials"], google_key)

    doc = {
        "config": str(path),
        "created": old is None,
        "keys_added": list(keys),
        "keys_left": left,
        "credentials": {"bing": bing, "google": google},
        "sites_added": hosts,
        "next": next_step(bing, google),
    }
    return output.finish(a, doc, lambda d: render(a, d))
