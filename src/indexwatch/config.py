"""How a run is set up: the config file, the run's date, where the Bing key and the Google credentials are, and whether each engine is connected."""

import contextlib
import datetime
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from indexwatch import output, store, urltools

TODAY = datetime.date.today()  # sync sets it from today() at its start


TOP_KEYS = {
    "property",
    "url_list",
    "env_file",
    "credentials",
    "data_dir",
    "max_age_days",
    "inspect_budget",
    "timeout",
    "min_words",
    "user_agent",
    "import_dirs",
    "sites",
}
SITE_KEYS = {"sitemaps", "pages", "api", "notes"}


CFG: dict[str, Any] = {}  # filled by load_config()


def is_count(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


COUNT = (is_count, "a whole number, 0 or more")


def is_text(v):
    return isinstance(v, str) and bool(v.strip())


def is_http(v):
    return isinstance(v, str) and urltools.is_url(v)


CONFIG_RULES = {  # key -> (does the value fit, what to write instead)
    "property": (is_text, "a Search Console property, like sc-domain:example.com"),
    **dict.fromkeys(
        ("url_list", "env_file", "credentials", "data_dir"),
        (is_text, "a path in quotes"),
    ),
    "max_age_days": COUNT,
    "inspect_budget": COUNT,
    "timeout": (
        lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0,
        "a number of seconds above 0",
    ),
    "min_words": COUNT,
    "user_agent": (
        lambda v: is_text(v) and output.printable(v) == v,
        "text on one line, without control characters",
    ),
    "import_dirs": (
        lambda v: isinstance(v, list) and all(is_text(x) for x in v),
        'a list of folders in quotes, like ["~/Downloads"]',
    ),
}
SITE_RULES = {
    "sitemaps": (
        lambda v: isinstance(v, list) and all(is_http(u) for u in v),
        'a list of http(s) URLs, like ["https://example.com/sitemap.xml"]',
    ),
    "pages": COUNT,
    "api": (is_http, "an http(s) URL"),
    "notes": (lambda v: isinstance(v, str), "text"),
}


def config_sites(path, sites):
    """The [sites] tables with host keys in lower case. Exits 2 naming the key that is wrong."""
    if not isinstance(sites, dict):
        output.die(f'{path}: sites must be a table, like [sites."example.com"]')

    checked = {}
    for host, s in sites.items():
        key = urltools.clean_host(host)
        if not key or re.search(r"[\s/@?#]", key):
            output.die(
                f'{path}: bad site "{host}": use the bare host, like [sites."example.com"]'
            )
        if key in checked:
            output.die(
                f'{path}: [sites."{host}"] is listed twice (host names ignore case)'
            )
        if not isinstance(s, dict) or set(s) - SITE_KEYS:
            output.die(
                f'{path}: bad [sites."{host}"]: unknown key(s) {", ".join(sorted(set(s) - SITE_KEYS)) if isinstance(s, dict) else "(not a table)"}'
            )

        for k, (ok, expected) in SITE_RULES.items():
            if k in s and not ok(s[k]):
                output.die(f'{path}: [sites."{host}"] {k} must be {expected}')
        checked[key] = s

    return checked


def load_config():
    env = os.environ
    path = Path(
        env.get("INDEXWATCH_CONFIG")
        or Path(env.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
        / "indexwatch"
        / "config.toml"
    ).expanduser()

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (tomllib.TOMLDecodeError, OSError) as e:
        output.die(f"cannot read config {path}: {e}")

    if set(raw) - TOP_KEYS:
        output.die(f"{path}: unknown key(s): {', '.join(sorted(set(raw) - TOP_KEYS))}")
    for key, (ok, expected) in CONFIG_RULES.items():
        if key in raw and not ok(raw[key]):
            output.die(f"{path}: {key} must be {expected}")

    sites = config_sites(path, raw.get("sites", {}))

    def p(key, default):
        return Path(raw.get(key, default)).expanduser()

    CFG.clear()
    CFG.update(
        path=path,
        property=raw.get("property"),
        url_list=p("url_list", path.parent / "url-list.txt"),
        env_file=p("env_file", path.parent / ".env"),
        credentials=p("credentials", path.parent / "credentials.json"),
        data_dir=p(
            "data_dir",
            Path(env.get("XDG_DATA_HOME") or "~/.local/share").expanduser()
            / "indexwatch",
        ),
        max_age_days=raw.get("max_age_days", 1),
        inspect_budget=raw.get("inspect_budget", 1800),
        timeout=raw.get("timeout", 30),
        min_words=raw.get("min_words", 50),
        user_agent=raw.get("user_agent"),
        import_dirs=[
            Path(x).expanduser()
            for x in raw.get("import_dirs", ["~/Downloads", str(path.parent)])
        ],
        sites=sites,
    )


ENV_KEY_LINE = re.compile(r"\s*(?:export\s+)?BING_API_KEY\s*=\s*(.*)")


def env_key_value(line):
    """The key on an env file line (BING_API_KEY=key, with export and spaces allowed); None for any other line."""
    m = ENV_KEY_LINE.match(line)
    if not m:
        return None

    val = m.group(1).strip()
    if val[:1] in ('"', "'") and val.count(val[0]) >= 2:
        return val[1:].split(val[0], 1)[0]  # quoted: a # inside is part of it

    return re.split(r"\s+#", val)[0].strip().strip("\"'")


def env_lines(path):
    """The lines of the env file, [] when there is none. An OSError is the caller's to handle; text that is not UTF-8
    ends the command with exit 2 and names the file."""
    path = Path(path)
    try:
        return path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    except UnicodeError:
        output.die(
            f"{path} is not valid UTF-8 text. Fix or delete the file, or set BING_API_KEY in your shell instead."
        )


def find_bing_key():
    """The Bing key from the environment, else the env file; "" when there is none. An env file that is not UTF-8 text
    ends the command with exit 2, so every command that asks whether Bing is connected can stop there."""
    key = os.environ.get("BING_API_KEY", "")
    if key:
        return key

    try:
        for line in env_lines(CFG["env_file"]):
            val = env_key_value(line)
            if val is not None:  # the last line wins
                key = val
    except OSError:  # an unreadable env file is no key
        return ""

    return key


def bing_connected():
    """Bing counts as connected when a key is available."""
    return bool(find_bing_key())


BING_URL = "https://www.bing.com/webmasters"
GOOGLE_LOGIN = "indexwatch connect google --oauth FILE"


def bing_how():
    return (
        "Run: indexwatch connect bing\n"
        f"To script it instead: set BING_API_KEY, or put it in {CFG['env_file']}"
    )


def google_how():
    return (
        "Run: indexwatch connect google\n"
        "To script it instead: set GOOGLE_APPLICATION_CREDENTIALS to a service account key, "
        f"or put the key at {CFG['credentials']}"
    )


def one_line(text):
    return text.replace("\n", ". ")


def token_path():
    return CFG["path"].parent / "google-token.json"


def google_source():
    """(kind, path) of the Google credentials in use, in this order: the GOOGLE_APPLICATION_CREDENTIALS
    variable, the service account file, the stored user token. None when there are none."""
    env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    for kind, p in (
        ("environment", env),
        ("file", CFG["credentials"]),
        ("token", token_path()),
    ):
        path = Path(p).expanduser() if p else None
        try:
            if path and path.is_file():
                return kind, path
        except OSError:
            pass

    return None


def google_env_problem():
    """What is wrong with GOOGLE_APPLICATION_CREDENTIALS when it is set and is not a readable file, else None."""
    env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not env:
        return None

    path = Path(env).expanduser()
    try:
        if path.is_file() and os.access(path, os.R_OK):
            return None
    except OSError:
        pass

    return f"GOOGLE_APPLICATION_CREDENTIALS is set to {path}, which is not a readable file. Fix the path or unset the variable."


def unreadable_key(path):
    """The sentence for a credentials file that is neither a service account key nor a stored login."""
    return f"{path} cannot be read as a service account key or login."


def bing_source():
    """Where the Bing key in use comes from: "environment" (BING_API_KEY), "file" (the env file) or None."""
    return (
        "environment"
        if os.environ.get("BING_API_KEY")
        else "file"
        if find_bing_key()
        else None
    )


def google_connected():
    """Google counts as connected when credentials are available (see google_source) and the Google libraries import."""
    try:
        if google_source() is None and not google_env_problem():
            return False
        import google.oauth2.service_account  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
    except (ImportError, OSError):
        return False

    return True


def in_data_dir(store_fn, *args):
    """Call a store function on the data folder; a StoreError ends the command with exit 2."""
    try:
        return store_fn(CFG["data_dir"], *args)
    except store.StoreError as e:
        output.die(output.msg(e, 300))


def lock_sync():
    """Take the one-at-a-time lock of sync and import (close the returned connection to release it); die when
    another has it."""
    lock = in_data_dir(store.lock_sync)
    if lock is None:
        output.die(
            "another sync or import is running.\nWait for it to finish, then run the command again. "
            "Look at what a sync has done so far with: indexwatch status"
        )

    return lock


def open_store():
    return in_data_dir(store.open_db)


def open_store_ro():
    """The history for a command that only reads: nothing is created, a missing database is "no snapshot yet"."""
    return in_data_dir(store.open_ro)


def need_google():
    """Exit 2 with a clear message when Google is not connected."""
    if not google_connected():
        output.die(f"Google is not connected.\n{google_how()}")


def bing_key():
    key = find_bing_key()
    if not key:
        output.die(f"Bing is not connected.\n{bing_how()}")
    output.KEY = key
    return key


def utc_now():
    return datetime.datetime.now(datetime.UTC).strftime(store.STAMP)


def today():
    """The date of this run; sync reads it once, at its start."""
    return datetime.date.today()


def write_private(path, data):
    """Write bytes to path. A new directory (and any new parent) gets mode 0700; the file is created with mode 0600 and
    replaces the old one atomically. A symlink is written through: the file it points to is replaced."""
    path = Path(path).resolve()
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
        output.die(f"cannot write {path}: {e.strerror}")
