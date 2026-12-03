"""The config file, the run date, and the Bing and Google credentials."""

import contextlib
import datetime
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from indexwatch import output, store, urltools

TODAY = datetime.date.today()  # commands that start a run reset it with today()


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


CONFIG_RULES = {  # key -> (test for a valid value, what to write instead)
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
    """The [sites] tables with lower-case host keys; exits 2 naming the key that is wrong."""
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


def default_dir():
    """The config folder when $INDEXWATCH_CONFIG is not set."""
    return (
        Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
        / "indexwatch"
    )


def config_path():
    """The config file: $INDEXWATCH_CONFIG, else config.toml in the default folder."""
    return Path(
        os.environ.get("INDEXWATCH_CONFIG") or default_dir() / "config.toml"
    ).expanduser()


def load_config():
    env = os.environ
    path = config_path()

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
    """The key on a BING_API_KEY=key line of an env file, where export is allowed; None for any other line."""
    m = ENV_KEY_LINE.match(line)
    if not m:
        return None

    val = m.group(1).strip()
    if val[:1] in ('"', "'") and val.count(val[0]) >= 2:
        return val[1:].split(val[0], 1)[0]  # inside quotes, a # is part of the key

    return re.split(r"\s+#", val)[0].strip().strip("\"'")


def env_lines(path):
    """The lines of the env file, or [] when it is missing; exits 2 when it is not UTF-8 text."""
    # An OSError is left for the caller to handle.
    path = Path(path)
    try:
        return path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    except UnicodeError:
        output.die(
            f"{path} is not valid UTF-8 text. Fix or delete the file, or set BING_API_KEY in your shell instead."
        )


def stored_bing_key(path):
    """The key in an env file, else ""; exits 2 when the file is not UTF-8 text."""
    key = ""
    try:
        for line in env_lines(path):
            val = env_key_value(line)
            if val is not None:  # the last matching line wins
                key = val
    except OSError:  # an unreadable env file holds no usable key
        return ""

    return key


def find_bing_key():
    """The Bing key from the environment, else the env file, else ""; exits 2 when the env file is not UTF-8 text."""
    return os.environ.get("BING_API_KEY", "") or stored_bing_key(CFG["env_file"])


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
    """(kind, path) of the first Google credentials found, or None.
    The order is the GOOGLE_APPLICATION_CREDENTIALS variable, the service account file, then the stored user token."""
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
    """The problem with GOOGLE_APPLICATION_CREDENTIALS when it is set to something that is not a readable file, else None."""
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
    """The message for a credentials file that is neither a service account key nor a stored login."""
    return f"{path} cannot be read as a service account key or login."


def bing_source():
    """Where the Bing key comes from: "environment", "file" (the env file) or None."""
    return (
        "environment"
        if os.environ.get("BING_API_KEY")
        else "file"
        if find_bing_key()
        else None
    )


def google_connected():
    """True when Google credentials are available (see google_source) and the Google libraries import.
    An unreadable GOOGLE_APPLICATION_CREDENTIALS counts as connected too, so that the command stops with a clear
    error about it instead of silently using another identity."""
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
    """Take the lock that lets one sync or import run at a time, and exit 2 if another run holds it.
    Closing the returned connection releases the lock."""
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
    """Open the history read-only, without creating anything."""
    return in_data_dir(store.open_ro)


def need_google():
    """Exit 2 when Google is not connected."""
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
    """Today's date."""
    return datetime.date.today()


def write_private(path, data):
    """Atomically write bytes to path with mode 0600, creating new directories with mode 0700.
    A symlink is written through, so the file it points to is replaced."""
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
