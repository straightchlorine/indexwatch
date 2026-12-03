"""indexwatch - Bing Webmaster and Google Search Console tooling for your own sites."""

import argparse
import datetime
import html
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NoReturn

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich_argparse import RawDescriptionRichHelpFormatter

from indexwatch import __version__, store

BING = "https://ssl.bing.com/webmaster/api.svc/json/"
NOT_IN_BING = "host not in Bing Webmaster"
QUOTA_SPENT = "quota spent"
NEVER = "0001-01-01"  # Bing's DiscoveryDate for URLs it does not know
W3C = re.compile(
    r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2}))?$"
)
TODAY = datetime.date.today()  # sync sets it from today() at its start
PAGE_MAX = 5_000_000  # bytes read of one page
SITEMAP_MAX = 50_000_000  # bytes of a sitemap, also after gunzip
SITEMAP_CHILDREN = 200  # child sitemaps followed from one sitemap index
SITEMAP_DEPTH = 2  # levels of sitemap index followed
HTML_TYPES = ("text/html", "application/xhtml+xml")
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
    "sites",
}
SITE_KEYS = {"sitemaps", "pages", "api", "notes"}
TRAFFIC_DAYS = 28  # the traffic window sync reads, in days
BATCH = 25  # rows written between two commits in sync
CFG: dict[str, Any] = {}  # filled by load_config()
FAILS: list[
    str
] = []  # API or network failures that survived the retries; any entry makes the exit code 3
DEAD: dict[str, int] = {}  # host -> network-level failures in this run, see fetch_full
SKIPPED: dict[str, int] = {}  # host -> requests skipped because the host is dead
_KEY = ""  # the Bing key once loaded, so redact() can hide it

WIDTH = (
    None if sys.stdout.isatty() else 150
)  # pipes get a readable width, terminals their own
out = Console(highlight=False, width=WIDTH)
err = Console(
    stderr=True, highlight=False, soft_wrap=True
)  # log and failure lines never wrap, also when redirected

EPILOG = """\
a first session, in this order:
  indexwatch check example.com           check a site's pages and sitemap; no account or config needed
  indexwatch connect bing                store and check a Bing Webmaster key (a few minutes)
  indexwatch connect google              store and check Google Search Console access (15 to 25 minutes)
  indexwatch doctor                      what is set up, what is missing, and the next step
  indexwatch sync                        take a snapshot (resumable), then print what changed since the last one
  indexwatch changes                     what changed between the last two snapshots
  indexwatch changes --since 7           ... between the latest and one at least 7 days older (or a date)
  indexwatch status                      one screen from the latest snapshot (no arguments off a terminal prints it too)
  indexwatch ui                          browse the snapshots in the terminal (no arguments on a terminal opens it)
  indexwatch issues                      the findings stored with the latest snapshot, with a suggested action
  indexwatch sites                       the sites the engines and the config know, and which are tracked
  indexwatch submit                      dry run: stale or pending sitemaps, Bing and Google
  indexwatch submit --apply --force      resubmit every sitemap to both

advanced:
  indexwatch list sync                   dry run: sitemap URLs missing from the Bing list, lines to drop
  indexwatch bing status                 per-site Bing index, crawl, traffic, sitemaps
  indexwatch bing submit                 dry run: which sitemaps are stale
  indexwatch google perf                 Google clicks, impressions, top pages and queries
  indexwatch connect google --oauth FILE browser login with your own OAuth client, instead of a service account

only `submit --apply`, `bing submit --apply` and `list sync --apply` write anything outside the tool's own files; everything else reads.
add --json to any command: stdout then holds one JSON document (with "command" and "exit") and nothing else.

config: $INDEXWATCH_CONFIG, else $XDG_CONFIG_HOME/indexwatch/config.toml (default ~/.config/indexwatch/config.toml).
secrets: `connect` stores them next to the config (.env, credentials.json, google-token.json, mode 0600).
         For scripts: BING_API_KEY and GOOGLE_APPLICATION_CREDENTIALS in the environment win over the files.
writes: every write of submit --apply, bing submit --apply and list sync --apply is appended to writes.log in data_dir.
history: history.db in data_dir (default $XDG_DATA_HOME/indexwatch, i.e. ~/.local/share/indexwatch).
colors switch off by themselves when piped; set NO_COLOR=1 to force plain text.

exit codes:
  0  ran, nothing to act on
  1  ran and found problems: check or issues with an error, changes or sync where something got worse, a failed submission, list sync with changes to make
  2  usage or setup error: missing key, bad config, a key the engine rejects
  3  an API or the network failed, or a sync left lookups skipped (data incomplete); 3 takes precedence over 1,
     and the JSON document still carries the findings and problem counts
  130  interrupted (Ctrl-C)
"""


# ---------------------------------------------------------------- config, secrets, retry
class Die(SystemExit):
    """die() raises this: main() turns it into the exit code (and the JSON error document)."""

    def __init__(self, text, code):
        super().__init__(code)
        self.text = text


def die(msg, code=2):
    print(redact(msg), file=sys.stderr)
    raise Die(str(msg), code)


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
        die(f"cannot read config {path}: {e}")
    if set(raw) - TOP_KEYS:
        die(f"{path}: unknown key(s): {', '.join(sorted(set(raw) - TOP_KEYS))}")
    sites = raw.get("sites", {})
    for host, s in sites.items():
        if not isinstance(s, dict) or set(s) - SITE_KEYS:
            die(
                f'{path}: bad [sites."{host}"]: unknown key(s) {", ".join(sorted(set(s) - SITE_KEYS)) if isinstance(s, dict) else "(not a table)"}'
            )

    def p(key, default):
        return Path(raw.get(key, default)).expanduser()

    for key, default in (("max_age_days", 1), ("inspect_budget", 1800)):
        n = raw.get(key, default)
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            die(f"{path}: {key} must be a whole number, 0 or more")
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
        sites=sites,
    )


def find_bing_key():
    """The Bing key from the environment, else the env file; "" when there is none. Never ends the program."""
    key = os.environ.get("BING_API_KEY", "")
    try:
        if not key and CFG["env_file"].exists():
            for line in CFG["env_file"].read_text(encoding="utf-8-sig").splitlines():
                line = line.strip().removeprefix("export ").lstrip()
                if line.startswith("BING_API_KEY="):
                    val = line.split("=", 1)[1].strip()
                    if val[:1] in ('"', "'") and val.count(val[0]) >= 2:
                        key = val[1:].split(val[0], 1)[
                            0
                        ]  # quoted: a # inside is part of it
                    else:
                        key = re.split(r"\s+#", val)[0].strip().strip("\"'")
    except (OSError, UnicodeError):  # an unreadable env file is no key
        return ""
    return key


def bing_connected():
    """Bing counts as connected when a key is available."""
    return bool(find_bing_key())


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


def need_google():
    """Exit 2 with a clear message when Google is not connected."""
    if not google_connected():
        die(f"Google is not connected.\n{google_how()}")


def bing_key():
    global _KEY
    key = find_bing_key()
    if not key:
        die(f"Bing is not connected.\n{bing_how()}")
    _KEY = key
    return key


def redact(text):
    """Hide the Bing key, apikey= parameters and PEM private keys."""
    text = str(text)
    if _KEY:
        text = text.replace(_KEY, "***")
    text = re.sub(r"(?i)apikey=[^&\s'\"]+", "apikey=***", text)
    return re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "***",
        text,
        flags=re.S,
    )


def msg(e, n=200):
    """One redacted line for an exception."""
    return " ".join(redact(f"{type(e).__name__}: {e}").split())[:n]


def transient(e):
    """Worth another try: timeouts, connection errors, HTTP 429 and 5xx, Bing's throttle replies."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or e.code >= 500 or "Throttle" in getattr(e, "body", "")
    status = getattr(
        getattr(e, "resp", None), "status", None
    )  # googleapiclient.errors.HttpError
    if status:
        return status == 429 or status >= 500
    return isinstance(e, (OSError, http.client.HTTPException)) or type(e).__name__ in (
        "ServerNotFoundError",
        "TransportError",
    )


def retry(fn, tries=4, base=2.0, cap=60.0, retriable=transient):
    """Call fn(); on a retriable exception sleep base, 2*base, ... (up to cap) and try again, re-raising the last one."""
    for n in range(tries):
        try:
            return fn()
        except Exception as e:
            if n == tries - 1 or not retriable(e):
                raise
            time.sleep(min(base * 2**n, cap))


# ---------------------------------------------------------------- output helpers
def table(*cols, title=None, right=()):
    t = Table(
        box=box.ASCII2,
        header_style="bold cyan",
        title=title,
        title_style="bold",
        title_justify="left",
        pad_edge=False,
    )
    for c in cols:  # numbers never wrap; text (urls) folds instead of being cut off
        t.add_column(
            c,
            justify="right" if c in right else "left",
            no_wrap=c in right,
            overflow="fold",
        )
    return t


def frac(n, total, unknown=0):
    """n/total colored by how complete it is; '+k?' marks lookups not done yet."""
    color = (
        "green" if n == total and not unknown else "yellow" if n * 2 >= total else "red"
    )
    return f"[{color}]{n}/{total}[/]" + (f"[dim]+{unknown}?[/]" if unknown else "")


def age(days):
    return f"[{'green' if days <= 7 else 'yellow' if days <= 30 else 'red'}]{days}d[/]"


def bare(url):
    return re.sub(r"^https?://", "", url)


def short(url):
    return escape(bare(url))


def finish(a, doc, render, code=0):
    """Print the command's data as JSON, or render it; returns the exit code (3 when an API failed)."""
    errors = [redact(x) for x in dict.fromkeys(FAILS)]
    if errors:
        code = 3
    if getattr(a, "json", False):
        name = " ".join(x for x in (a.cmd, getattr(a, "sub", None)) if x)
        print(
            json.dumps(
                {"command": name, **doc, "errors": errors, "exit": code},
                indent=1,
                default=str,
            )
        )
    else:
        render(doc)
        for e in errors[:5]:
            err.print(f"[red]failed:[/] {escape(e)}")
        if len(errors) > 5:
            err.print(f"[red]... and {len(errors) - 5} more failures[/]")
    return code


# ---------------------------------------------------------------- shared helpers
def user_agent():
    """What page, robots and sitemap fetches send; the Bing API calls send their own."""
    return (
        CFG.get("user_agent")
        or f"Mozilla/5.0 (compatible; indexwatch/{__version__}; +https://pypi.org/project/indexwatch/)"
    )


def is_url(t):
    """What counts as a URL in the URL list, the sitemaps and the pages: http:// or https://."""
    return t[:8].lower().startswith(("http://", "https://"))


def origin(url):
    return "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))


def text_of(body, content_type):
    """Body as text: the charset of the Content-Type header, else UTF-8; bad bytes become U+FFFD."""
    m = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", content_type, re.I)
    try:
        return body.decode(m.group(1) if m else "utf-8", "replace")
    except LookupError:  # a charset Python does not know
        return body.decode("utf-8", "replace")


class WebRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects to http and https only; urllib would also follow ftp."""

    def redirect_request(self, req, fp, code, reason, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None  # the 3xx answer is returned as it is
        return super().redirect_request(req, fp, code, reason, headers, newurl)


def fetch_full(url, limit=PAGE_MAX):
    """(status, final_url, headers, text); headers have lower-case names, status 0 = network failure.
    At most `limit` bytes are read; a gzip body (by its first bytes, not by the URL) is decompressed, up to SITEMAP_MAX."""
    host = urllib.parse.urlsplit(url).netloc
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        FAILS.append(f"fetch {bare(url)}: only http and https URLs are fetched")
        return 0, url, {}, ""
    if (
        DEAD.get(host, 0) >= 3
    ):  # known limit: no per-host deadline, a host with 3 network-level failures (after the retries) is written off for the run
        old = f"{host}: {SKIPPED.get(host, 0)} requests skipped after repeated network failures"
        SKIPPED[host] = SKIPPED.get(host, 0) + 1
        if old in FAILS:
            FAILS.remove(old)
        FAILS.append(
            f"{host}: {SKIPPED[host]} requests skipped after repeated network failures"
        )
        return 0, url, {}, ""
    try:
        head = "{0.scheme}://{0.netloc}".format(
            urllib.parse.urlsplit(url)
        )  # the host is not percent-encoded
        enc = (
            head + urllib.parse.quote(url[len(head) :], safe="%:/?#[]@!$&'()*+,;=~")
            if url.startswith(head)
            else url
        )
        req = urllib.request.Request(enc, headers={"User-Agent": user_agent()})
    except ValueError as e:  # no scheme (UnicodeError is a ValueError too)
        FAILS.append(f"fetch {bare(url)}: {msg(e)}")
        return 0, url, {}, ""

    def once():
        try:
            with urllib.request.urlopen(req, timeout=CFG["timeout"]) as r:
                return (
                    r.status,
                    url if r.url == enc else r.url,
                    r.headers,
                    r.read(limit + 1),
                )
        except urllib.error.HTTPError as e:
            if transient(e):
                raise
            return e.code, url, e.headers, e.read(limit + 1)

    try:
        st, final, hd, body = retry(once, tries=2)
        heads = {}
        for (
            k,
            v,
        ) in hd.items():  # repeated headers (X-Robots-Tag) are joined, not overwritten
            heads[k.lower()] = f"{heads[k.lower()]}, {v}" if k.lower() in heads else v
        body = body[:limit]
        if body[:2] == b"\x1f\x8b":
            body = zlib.decompressobj(31).decompress(body, SITEMAP_MAX + 1)
            if len(body) > SITEMAP_MAX:
                raise ValueError("decompressed size is over 50 MB")
        return st, final, heads, text_of(body, heads.get("content-type", ""))
    except urllib.error.HTTPError as e:  # still 429/5xx after the retries
        FAILS.append(f"fetch {bare(url)}: {msg(e)}")
        return e.code, url, {}, ""
    except (OSError, http.client.HTTPException) as e:
        if transient(e):
            FAILS.append(f"fetch {bare(url)}: {msg(e)}")
            DEAD[host] = DEAD.get(host, 0) + 1
        return 0, url, {}, ""
    except (ValueError, zlib.error) as e:
        FAILS.append(f"fetch {bare(url)}: {msg(e)}")
        return 0, url, {}, ""


def fetch(url):
    """Body text of a 2xx answer, else an empty string."""
    st, _, _, text = fetch_full(url)
    return text if 200 <= st < 300 else ""


def read_list(path):
    if not Path(path).exists():
        die(f"URL list not found: {path}")
    toks = (
        line.split()[0]
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    )  # a line may carry a note after the URL
    return [t for t in toks if is_url(t)]  # comment lines are not URLs


def sitemaps_of(site):
    """Sitemap URLs a site declares in robots.txt (or in the config, which then wins). robots.txt is read at the origin root."""
    cfg = CFG["sites"].get(urllib.parse.urlsplit(site).netloc, {})
    if cfg.get("sitemaps"):
        return cfg["sitemaps"]
    url = origin(site) + "/robots.txt"
    st, _, _, text = fetch_full(url)
    if st and not (200 <= st < 300 or st in (404, 410, 429) or st >= 500):
        FAILS.append(
            f"fetch {bare(url)}: HTTP {st}"
        )  # 0, 429 and 5xx fetch_full recorded
    return re.findall(r"(?im)^sitemap:\s*(\S+)", text) if 200 <= st < 300 else []


def parse_sitemap(xml):
    """[(loc, lastmod)] from sitemap XML text; lastmod may be empty. Only http and https locs are kept."""
    return [
        (html.unescape(loc.strip()), html.unescape(lm.strip()))
        for loc, lm in re.findall(
            r"<url>\s*<loc>([^<]*)</loc>(?:\s*<lastmod>([^<]*)</lastmod>)?", xml
        )
        if is_url(html.unescape(loc.strip()))
    ]


def sitemap_fail(sm, st, why=None):
    """Record a sitemap that did not answer 200, once; a request skipped on a dead host is already counted in FAILS."""
    e = f"sitemap {sm}: {why or f'HTTP {st}'}"
    if e not in FAILS and not (st == 0 and urllib.parse.urlsplit(sm).netloc in SKIPPED):
        FAILS.append(e)


def sitemap_urls(sm, failed=None, optional=False, _depth=0, _left=None):
    """[(loc, lastmod)] of a sitemap. The one place that reads sitemaps: follows a sitemap index (SITEMAP_DEPTH levels,
    SITEMAP_CHILDREN children in all), reads gzip, drops non-http locs. A sitemap that fails, or has no URL and no child,
    is recorded in FAILS and appended to `failed`. optional = a guessed /sitemap.xml: 404 or 410 returns None, no record."""
    left = [SITEMAP_CHILDREN] if _left is None else _left
    st, _, _, text = fetch_full(sm, limit=SITEMAP_MAX)
    if optional and st in (404, 410):
        return None
    if st == 200 and _depth < SITEMAP_DEPTH:
        kids = [
            html.unescape(k.strip())
            for k in re.findall(r"<sitemap>\s*<loc>([^<]*)</loc>", text)
        ]
        kids = [k for k in dict.fromkeys(kids) if is_url(k)]
        if kids:
            rows, cut = [], max(0, len(kids) - left[0])
            for k in kids[: left[0]]:
                left[0] -= 1
                rows += sitemap_urls(k, failed, False, _depth + 1, left) or []
            if cut:  # not read: the run is incomplete, and so is whatever is compared with these URLs
                FAILS.append(
                    f"sitemap {sm}: {cut} of {len(kids)} child sitemaps not read (limit {SITEMAP_CHILDREN})"
                )
                if failed is not None:
                    failed.append(sm)
            return rows
    rows = parse_sitemap(text) if st == 200 else []
    if not rows:
        sitemap_fail(sm, st, "sitemap has no URLs" if st == 200 else None)
        if failed is not None:
            failed.append(sm)
    return rows


def site_sitemaps(site, failed=None):
    """[(sitemap url, rows)] for the sitemaps a site declares, else its /sitemap.xml; rows is None when the site has no sitemap at all."""
    declared = sitemaps_of(site)
    got = []
    for sm in declared or [origin(site) + "/sitemap.xml"]:
        kw = {} if failed is None else {"failed": failed}
        if not declared:
            kw["optional"] = True
        got.append((sm, sitemap_urls(sm, **kw)))
    return got


def lastmod_date(lm):
    """The date of a lastmod value; None when it is not a real date (2024-02-30)."""
    try:
        return datetime.date.fromisoformat(lm[:10])
    except ValueError:
        return None


def day(s):
    ms = int(re.search(r"\((-?\d+)", s).group(1))
    try:
        return datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC).date()
    except (OverflowError, OSError) as e:  # a value too large for a timestamp
        raise ValueError(f"date out of range: {s}") from e


def bing_date(d):
    """A Bing date as text; None for Bing's "never" date."""
    return None if str(d) == NEVER else str(d)


def norm(u):
    return u.rstrip("/")


# Every finding has a code: a kebab-case slug for the rule, never with numbers or site data. One rule, one code;
# two rules never share one. Later runs are matched by code + where, so a code must not change once released.
CODES = {
    # page rules (audit)
    "page-status": "a sitemap URL does not answer 200",
    "page-redirect": "a sitemap URL redirects",
    "shell": "little text in the raw HTML (JavaScript shell)",
    "noindex-header": "X-Robots-Tag noindex in the response",
    "noindex-meta": "meta robots or googlebot noindex",
    "title-missing": "no title",
    "title-length": "title outside 50-60 characters",
    "title-duplicate": "several pages share one title",
    "description-missing": "no meta description, or an empty one",
    "description-long": "description over 160 characters",
    "description-short": "description under 150 characters",
    "description-duplicate": "several pages share one description",
    "h1-count": "not exactly one h1",
    "canonical-missing": "no canonical link",
    "canonical-elsewhere": "canonical points to another URL",
    "canonical-shared": "several routes declare the same canonical",
    "lang-missing": "no lang on html",
    "viewport-missing": "no viewport meta",
    "img-alt-missing": "images without alt",
    "og-image-missing": "pages without og:image",
    "jsonld-invalid": "JSON-LD does not parse",
    "robots-blocks-api": "robots.txt blocks the configured API",
    "robots-disallows-api": "robots.txt disallows an /api path",
    "api-header-missing": "API response without X-Robots-Tag noindex",
    "api-status": "API did not answer 200",
    "icon-broken": "a declared icon does not resolve",
    "icon-none": "no icon declared and no /favicon.ico",
    "sitemap-missing": "no sitemap in robots.txt and no /sitemap.xml",
    "sitemap-empty": "a sitemap has no URLs (lastmod check)",
    # lastmod check
    "lastmod-missing": "no lastmod",
    "lastmod-bad": "lastmod is not a valid date",
    "lastmod-future": "lastmod is in the future",
    # list
    "list-file-missing": "the URL list does not exist",
    "list-not-compared": "a sitemap could not be read, list not compared",
    "list-fragments": "list lines that are fragment URLs",
    "list-duplicates": "list lines that are duplicates or slash variants",
    "list-urls-missing": "sitemap URLs missing from the list",
    "list-stale": "list lines in no sitemap",
    # config
    "config-pages-mismatch": "sitemap page count differs from the config",
    # Bing
    "bing-not-connected": "no Bing key is available",
    "bing-host-missing": "host is in Search Console, not in Bing Webmaster",
    "bing-crawl-issue": "a crawl issue reported by Bing",
    "bing-client-errors": "URLs return 4xx",
    "bing-server-errors": "URLs return 5xx",
    "bing-blocked-by-robots": "URLs blocked by robots.txt",
    "bing-timeouts": "connection timeouts",
    "bing-dns-failures": "DNS failures",
    "bing-malware": "URLs flagged as malware",
    "bing-crawl-errors": "crawl errors in the last 14 days of data",
    "bing-sitemap-status": "Bing sitemap status is not Success",
    "bing-sitemap-stale": "Bing has not read a sitemap for a long time",
    "bing-urls-blocked": "URLs are blocked in Bing Webmaster",
    # Google
    "google-not-connected": "no Google credentials are available",
    "google-sitemap-errors": "sitemap has errors in Search Console",
    "google-sitemap-warnings": "sitemap has warnings in Search Console",
    "google-sitemap-pending": "sitemap is pending in Search Console",
    "google-not-indexed": "Google does not index the page",
    "google-fetch-failed": "Google could not fetch the page",
    "google-robots-blocked": "robots.txt blocks Google",
    "google-indexing-forbidden": "the page forbids indexing",
    "google-canonical-differs": "Google chose another canonical",
    "google-rich-results": "rich results problem",
}


def fnd(code, severity, source, where, finding, action):
    return {
        "code": code,
        "severity": severity,
        "source": source,
        "where": where,
        "finding": finding,
        "action": action,
    }


# ---------------------------------------------------------------- Bing
def bing(method, body=None, tries=4, base=2.0, key=None, **params):
    """GET a Get* method, or POST JSON `body` to a Submit* method. Returns (status, data); status 0 = network failure.
    key is a key to try (connect bing); without it the stored key is used."""
    global _KEY
    if key:
        _KEY = key
    url = f"{BING}{method}?{urllib.parse.urlencode({'apikey': key or bing_key(), **params})}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": f"indexwatch/{__version__}"}
    if data:
        headers["Content-Type"] = "application/json; charset=utf-8"

    def once():
        try:
            with urllib.request.urlopen(
                urllib.request.Request(url, data=data, headers=headers),
                timeout=CFG["timeout"],
            ) as r:
                return r.status, json.loads(r.read().decode() or "{}").get("d")
        except urllib.error.HTTPError as e:
            e.body = e.read().decode("utf-8", "replace")
            raise

    try:
        return retry(once, tries=tries, base=base)
    except urllib.error.HTTPError as e:
        if transient(e):
            FAILS.append(f"Bing {method}: HTTP {e.code}")
        return e.code, redact(e.body)[:200]
    except Exception as e:  # URLError, timeout, bad JSON
        if transient(e):
            FAILS.append(f"Bing {method}: {msg(e)}")
        return 0, msg(e)


def bing_ok(method, **params):
    """(rows, ok): the list a Get* call returns; ([], False) when it failed or answered anything else, also an empty
    body or null (the failure is recorded in FAILS). Every method read through here answers with a list; the calls
    that answer with an object (GetUrlInfo, GetUrlSubmissionQuota) or null (the Submit* calls) do not use it."""
    st, d = bing(method, **params)
    if st == 200 and isinstance(d, list):
        return d, True
    if not any(
        x.startswith(f"Bing {method}:") for x in FAILS
    ):  # bing() already recorded the transient ones
        FAILS.append(
            f"Bing {method}: "
            + (f"HTTP {st} {redact(d)[:80]}" if st != 200 else "unexpected answer")
        )
    return [], False


def bing_rows(method, **params):
    """The list a Get* call returns; [] when it failed or answered something else (recorded in FAILS)."""
    return bing_ok(method, **params)[0]


def bing_quota(site):
    """GetUrlSubmissionQuota as a dict, or None when the call failed (recorded in FAILS)."""
    st, d = bing("GetUrlSubmissionQuota", siteUrl=site)
    if st == 200 and isinstance(d, dict) and "DailyQuota" in d and "MonthlyQuota" in d:
        return d
    if not any(x.startswith("Bing GetUrlSubmissionQuota:") for x in FAILS):
        FAILS.append(
            f"Bing GetUrlSubmissionQuota: HTTP {st} {redact(d)[:80]}"
            if st != 200
            else "Bing GetUrlSubmissionQuota: unexpected answer"
        )
    return None


def bing_sites():
    st, d = bing("GetUserSites")
    if st != 200 or not isinstance(d, list):
        die(f"GetUserSites failed: {st} {d}", 3)
    return [s["Url"] for s in d if s.get("IsVerified") is not False]


def same_site(site, url):
    """url is on site: same scheme and host (parsed, not a string prefix), and below the site's path."""
    a, b = urllib.parse.urlsplit(site), urllib.parse.urlsplit(url)
    return (a.scheme.lower(), a.netloc.lower()) == (
        b.scheme.lower(),
        b.netloc.lower(),
    ) and (b.path + "/").startswith(a.path.rstrip("/") + "/")


def bing_site_of(url, sites):
    return next((s for s in sites if same_site(s, url)), None)


def gsc_entries(svc):
    """The properties of the account: [{"siteUrl", "permissionLevel"}]."""
    return ex(svc.sites().list()).get("siteEntry", [])


def gsc_props(svc):
    """The properties to work with: the one in the config when it is set, else the account's verified ones."""
    if CFG["property"]:
        return [CFG["property"]]
    return [
        e["siteUrl"]
        for e in gsc_entries(svc)
        if e.get("permissionLevel") != "siteUnverifiedUser"
    ]


def lower_origin(url):
    sp = urllib.parse.urlsplit(url)
    return f"{sp.scheme.lower()}://{sp.netloc.lower()}{sp.path or '/'}"


def property_for(url, props):
    """The Search Console property that covers url: the longest URL-prefix property the URL starts with, else
    the sc-domain: property of its host or of the nearest parent domain, else None."""
    full = lower_origin(url)
    prefix = [
        p
        for p in props
        if not p.startswith("sc-domain:") and full.startswith(lower_origin(p))
    ]
    if prefix:
        return max(prefix, key=len)
    labels = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").split(".")
    for n in range(len(labels)):
        if (name := "sc-domain:" + ".".join(labels[n:])) in props:
            return name
    return None


def property_of(url, props):
    """property_for, except that 'property' in the config covers every URL."""
    return CFG["property"] or property_for(url, props)


def gsc_sitemaps(svc, site):
    return ex(svc.sitemaps().list(siteUrl=site)).get("sitemap", [])


def google_unusable(e):
    """The failure line for Google credentials that cannot be turned into a client."""
    why = (e.text if isinstance(e, Die) else msg(e, 100)).split("\n")[0]
    return f"Google: the login or key cannot be used ({why}). Run indexwatch connect google again"


def google_hosts():
    """The hosts Search Console knows: those of the sitemaps registered in each property, the host of every
    URL-prefix property and the domain of every domain property. With 'property' in the config, only the
    sitemap hosts of that property."""
    hosts = []
    try:
        svc = gsc()
        for p in gsc_props(svc):
            if not CFG["property"]:
                hosts.append(
                    f"https://{p[10:]}/"
                    if p.startswith("sc-domain:")
                    else origin(p) + "/"
                )
            try:
                hosts += [origin(m["path"]) + "/" for m in gsc_sitemaps(svc, p)]
            except Exception as e:
                FAILS.append(f"Google sitemaps.list: {msg(e)}")
    except (
        SystemExit
    ) as e:  # die() already said why on stderr; this caller only wanted extra hosts
        FAILS.append(google_unusable(e))  # callers ask only when Google is connected
        return []
    except Exception as e:
        FAILS.append(f"Google sites.list: {msg(e)}")
    return sorted(set(hosts))


def all_sites():
    """Every host to look at: the hosts in the config, the verified Bing sites when Bing is connected, and the Search
    Console sitemap hosts when Google is connected. With none of them, exit 2 and say what to do."""
    sites = bing_sites() if bing_connected() else []
    extra = (google_hosts() if google_connected() else []) + [
        f"https://{h}/" for h in CFG["sites"]
    ]
    sites += [h for h in dict.fromkeys(extra) if h not in sites]
    if not sites:
        die(
            "no sites to look at.\nTo check a site without an account: indexwatch check SITE\n"
            "To connect an engine: indexwatch connect bing, or indexwatch connect google"
        )
    return sites


def url_info(site, url):
    """GetUrlInfo with the backoff Bing's throttling needs (about 3 s between calls)."""
    res = bing("GetUrlInfo", tries=5, base=4.0, siteUrl=site, url=url)
    time.sleep(3)
    return res


def window(rows, key, days):
    return sum(r[key] for r in rows if 0 <= (TODAY - day(r["Date"])).days < days)


def cmd_bing_status(a):
    sites = bing_sites()
    d = {"sites": [], "sitemaps": [], "quota": None, "urls": None}
    for site in sites:
        cs = sorted(
            bing_rows("GetCrawlStats", siteUrl=site), key=lambda r: day(r["Date"])
        )
        tr = bing_rows("GetRankAndTrafficStats", siteUrl=site)
        c = cs[-1] if cs else None
        c30, c60 = window(cs, "CrawledPages", 30), window(cs, "CrawledPages", 60)
        d["sites"].append(
            {
                "site": site,
                "indexed": c and c["InIndex"],
                "http_2xx": c and c["Code2xx"],
                "http_4xx": c["Code4xx"] if c else 0,
                "http_5xx": c["Code5xx"] if c else 0,
                "inbound_links": c and c["InLinks"],
                "crawled_30d": c30,
                "crawled_prev_30d": c60 - c30,
                "impressions_30d": window(tr, "Impressions", 30),
                "clicks_30d": window(tr, "Clicks", 30),
            }
        )
        for f in bing_rows("GetFeeds", siteUrl=site):
            if same_site(site, f["Url"]):
                d["sitemaps"].append(
                    {
                        "site": site,
                        "sitemap": f["Url"],
                        "status": f["Status"],
                        "urls": f["UrlCount"],
                        "last_crawled_days": (TODAY - day(f["LastCrawled"])).days,
                    }
                )
    q = bing_quota(sites[0]) if sites else None
    if q:
        d["quota"] = {"daily": q["DailyQuota"], "monthly": q["MonthlyQuota"]}
    if a.urls:
        d["urls"] = {"known": 0, "unknown": [], "skipped": []}
        with err.status("checking URLs in Bing") as st:
            for n, u in enumerate(read_list(a.list or CFG["url_list"]), 1):
                st.update(f"checking URLs in Bing {n}")
                site = bing_site_of(u, sites)
                code, info = url_info(site, u) if site else (None, None)
                if site is None:
                    d["urls"]["skipped"].append({"url": u, "reason": NOT_IN_BING})
                elif code != 200:
                    d["urls"]["skipped"].append(
                        {"url": u, "reason": skip_reason(code, info)}
                    )
                elif str(day(info["DiscoveryDate"])) == NEVER:
                    d["urls"]["unknown"].append(u)
                else:
                    d["urls"]["known"] += 1
    return finish(
        a,
        d,
        show_bing_status,
        3
        if d["urls"] and any(x["reason"] != NOT_IN_BING for x in d["urls"]["skipped"])
        else 0,
    )


def skip_reason(code, body):
    return (
        "network error"
        if code == 0
        else "throttled"
        if "Throttle" in str(body)
        else f"HTTP {code}"
    )


def show_bing_status(d):
    num = (
        "indexed",
        "2xx",
        "4xx",
        "5xx",
        "inbound",
        "crawled 30d",
        "prev 30d",
        "impr 30d",
        "clicks",
    )
    t = table("site", *num, right=num)
    for s in d["sites"]:
        t.add_row(
            short(s["site"]),
            "?" if s["indexed"] is None else str(s["indexed"]),
            "?" if s["http_2xx"] is None else str(s["http_2xx"]),
            f"[red]{s['http_4xx']}[/]" if s["http_4xx"] else "0",
            f"[red]{s['http_5xx']}[/]" if s["http_5xx"] else "0",
            "?" if s["inbound_links"] is None else str(s["inbound_links"]),
            str(s["crawled_30d"]),
            str(s["crawled_prev_30d"]),
            str(s["impressions_30d"]),
            str(s["clicks_30d"]),
        )
    maps = table("sitemap", "status", "urls", "last crawled", right=("urls",))
    for f in d["sitemaps"]:
        maps.add_row(
            short(f["sitemap"]),
            f"[{'green' if f['status'] == 'Success' else 'yellow'}]{escape(f['status'])}[/]",
            str(f["urls"]),
            age(f["last_crawled_days"]),
        )
    out.print(t)
    out.print("[dim]a parent site's row includes its subdomains[/]")
    out.print()
    out.print(maps)
    if d["quota"]:
        out.print(
            f"\nURL submission quota left (first site): [bold]{d['quota']['daily']}[/]/day, {d['quota']['monthly']}/month"
        )
    if d["urls"]:
        u = d["urls"]
        out.print(
            f"\nURL check: known to Bing [green]{u['known']}[/], unknown [red]{len(u['unknown'])}[/], throttled (not checked) [yellow]{len(u['skipped'])}[/]"
        )
        for x in u["unknown"]:
            out.print(f"  [red]UNKNOWN[/]   {short(x)}")
        for x in u["skipped"]:
            out.print(
                f"  [yellow]THROTTLED[/] {short(x['url'])}  [dim]({escape(x['reason'])})[/]"
            )


def plan_bing_submit(a):
    """Work out (and with --apply do) the Bing sitemap and URL submissions."""
    sites = bing_sites()
    name = " ".join(x for x in (getattr(a, "cmd", None), getattr(a, "sub", None)) if x)
    d = {
        "apply": a.apply,
        "stale_days": a.stale_days,
        "reserve": a.reserve,
        "sitemaps": [],
        "urls": [],
    }

    def submit(method, body):
        code, resp = bing(
            method, body, tries=1
        )  # no retry on a POST: after a read timeout it may have gone through and spent quota
        res = "submitted" if code == 200 else f"HTTP {code} {resp}"
        what = body["feedUrl"] if "feedUrl" in body else f"{len(body['urlList'])} urls"
        err.print(
            escape(f"{method} {body['siteUrl']} {what}: {res}"), highlight=False
        )  # logged now, so a later crash still leaves the record
        log_write(name, f"bing {method} {body['siteUrl']} {what}", res)
        return res

    with err.status("planning"):
        for site in sites:
            feeds = {f["Url"]: f for f in bing_rows("GetFeeds", siteUrl=site)}
            for sm in sitemaps_of(site):
                f = feeds.get(sm)
                n = (TODAY - day(f["LastCrawled"])).days if f else None
                why = (
                    "not submitted to Bing yet"
                    if f is None
                    else f"status {f['Status']}"
                    if f["Status"] != "Success"
                    else "--force"
                    if a.force
                    else f"last crawled {n} days ago"
                    if n > a.stale_days
                    else None
                )
                if why:
                    d["sitemaps"].append(
                        {
                            "site": site,
                            "sitemap": sm,
                            "reason": why,
                            "result": submit(
                                "SubmitFeed", {"siteUrl": site, "feedUrl": sm}
                            )
                            if a.apply
                            else None,
                        }
                    )
            if a.urls:
                q = bing_quota(site)
                if q is None:
                    d["urls"].append(
                        {
                            "site": site,
                            "quota": None,
                            "candidates": [],
                            "room": 0,
                            "result": None,
                            "skipped": "quota unavailable: URL submissions skipped",
                        }
                    )
                    continue
                quota = q["DailyQuota"]
                cands = []
                for sm in sitemaps_of(site):
                    for loc, lm in sitemap_urls(sm):
                        st, info = url_info(site, loc)
                        if st != 200:
                            continue
                        crawled = day(info["LastCrawledDate"])
                        if str(day(info["DiscoveryDate"])) == NEVER:
                            cands.append({"url": loc, "reason": "unknown to Bing"})
                        elif (when := lastmod_date(lm)) and crawled < when:
                            cands.append(
                                {
                                    "url": loc,
                                    "reason": f"changed {lm[:10]}, crawled {crawled}",
                                }
                            )
                        elif (TODAY - crawled).days > a.stale_days:
                            cands.append(
                                {"url": loc, "reason": f"last crawled {crawled}"}
                            )
                room = max(0, quota - a.reserve)
                res = (
                    submit(
                        "SubmitUrlBatch",
                        {"siteUrl": site, "urlList": [c["url"] for c in cands[:room]]},
                    )
                    if a.apply and cands[:room]
                    else None
                )
                d["urls"].append(
                    {
                        "site": site,
                        "quota": quota,
                        "candidates": cands,
                        "room": room,
                        "result": res,
                    }
                )
    return d


def show_bing_submit(d):
    out.print(
        "[bold green]APPLY[/]"
        if d["apply"]
        else "[bold yellow]DRY RUN[/] nothing is submitted; add --apply",
        f"- stale after {d['stale_days']} days\n",
    )
    show_results(d["sitemaps"], ("site", "sitemap", "reason", "result"))
    for u in d["urls"]:
        if u.get("skipped"):
            out.print(f"\n{short(u['site'])}: [red]{escape(u['skipped'])}[/]")
            continue
        out.print(
            f"\n{short(u['site'])}: {len(u['candidates'])} URL candidates, quota left {u['quota']} (reserve {d['reserve']}), "
            f"submitting {min(len(u['candidates']), u['room'])}  {fmt_result(u['result'])}"
        )
        for i, c in enumerate(u["candidates"]):
            out.print(
                f"  {'' if i < u['room'] else '[red]SKIPPED (quota)[/] '}{short(c['url'])}  [dim]({escape(c['reason'])})[/]"
            )


def fmt_result(res):
    return (
        "-"
        if res is None
        else "[green]submitted[/]"
        if res == "submitted"
        else f"[red]{escape(res)}[/]"
    )


def show_results(rows, cols):
    """Table of planned submissions; cols are data keys."""
    t = table(*cols)
    for r in rows:
        t.add_row(
            *(
                short(r[c])
                if c in ("site", "sitemap")
                else fmt_result(r[c])
                if c == "result"
                else escape(r[c])
                for c in cols
            )
        )
    out.print(t if t.row_count else "[green]no sitemap needs resubmitting[/]")


def failed(rows):
    return any(r["result"] not in (None, "submitted") for r in rows)


def cmd_bing_submit(a):
    d = plan_bing_submit(a)
    return finish(a, d, show_bing_submit, 1 if failed(d["sitemaps"] + d["urls"]) else 0)


# ---------------------------------------------------------------- Google
def gsc(write=False):
    need_google()
    if problem := google_env_problem():
        die(problem)
    from googleapiclient.discovery import build

    kind, path = google_source() or (None, None)
    scope = "https://www.googleapis.com/auth/webmasters" + ("" if write else ".readonly")
    if kind == "token":
        from indexwatch import connect

        creds = connect.user_credentials(path, write)
    else:
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(
            path, scopes=[scope]
        )
    socket.setdefaulttimeout(
        CFG["timeout"]
    )  # googleapiclient.http.build_http() takes its HTTP timeout from here
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def ex(request):
    return retry(request.execute)


def quota_spent(e):
    """Google says the quota is used up: HTTP 429, or a 403 whose error reason or message names quota or rate limit.
    Other errors (an ordinary 403 for a missing permission, 5xx, network) are not."""
    status = getattr(getattr(e, "resp", None), "status", None)
    if status == 429:
        return True
    if status != 403:
        return False
    content = getattr(e, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    return bool(re.search(r"quota|rate\s*limit", f"{content} {e}", re.I))


def inspect_urls(urls, site, on_row=None):
    """URL Inspection for every URL (retried: the API throws sporadic 500s). Returns the rows; failures are verdict ERROR.
    When Google says the quota is spent (see quota_spent) that URL and every later one are rows with verdict SKIPPED
    and coverageState QUOTA_SPENT: not retried, and not an ERROR. on_row(row) is called as each row is made."""
    svc, rows = gsc(), []
    spent = False
    with err.status("inspecting URLs in Google") as st:
        for n, url in enumerate(urls, 1):
            if spent:
                rows.append(
                    {"url": url, "verdict": "SKIPPED", "coverageState": QUOTA_SPENT}
                )
                if on_row:
                    on_row(rows[-1])
                continue
            st.update(f"inspecting URLs in Google {n}/{len(urls)}")
            try:
                res = retry(
                    svc.urlInspection()
                    .index()
                    .inspect(
                        body={
                            "inspectionUrl": url,
                            "siteUrl": site,
                            "languageCode": "en-US",
                        }
                    )
                    .execute,
                    retriable=lambda e: transient(e) and not quota_spent(e),
                ).get("inspectionResult", {})
                idx = res.get("indexStatusResult", {})
                rows.append(
                    {
                        "url": url,
                        **idx,
                        "richResults": (res.get("richResultsResult") or {}).get(
                            "verdict", ""
                        ),
                        "link": res.get("inspectionResultLink"),
                    }
                )
            except Exception as e:  # keep going; the table shows the failure
                spent = quota_spent(e)
                rows.append(
                    {"url": url, "verdict": "SKIPPED", "coverageState": QUOTA_SPENT}
                    if spent
                    else {"url": url, "verdict": "ERROR", "coverageState": msg(e, 100)}
                )
            if on_row:
                on_row(rows[-1])
            time.sleep(0.3)
    return rows


def google_totals(svc, site):
    end = TODAY - datetime.timedelta(days=2)
    body = {
        "startDate": str(end - datetime.timedelta(days=480)),
        "endDate": str(end),
        "dimensions": ["date"],
        "rowLimit": 1000,
    }
    rows = ex(svc.searchanalytics().query(siteUrl=site, body=body)).get("rows", [])
    by = {r["keys"][0]: r for r in rows}

    def win(a, b):
        sel = [
            r
            for k, r in by.items()
            if a <= (end - datetime.date.fromisoformat(k)).days < b
        ]
        return sum(r["clicks"] for r in sel), sum(r["impressions"] for r in sel)

    return end, by, win


def perf_property(a, svc):
    """The property `google perf` reads: that of --site, else the only one the account has."""
    props = gsc_props(svc)
    if a.site:
        return property_of(f"https://{site_host(a.site)}/", props) or die(
            f"{a.site} is not in Search Console. Run: indexwatch doctor"
        )
    if len(props) == 1:
        return props[0]
    die(
        "the account has "
        + ("no properties" if not props else f"{len(props)} properties")
        + ". Choose one with --site HOST, or run: indexwatch doctor"
    )


def cmd_google_perf(a):
    svc = gsc()
    site = perf_property(a, svc)
    d = {
        "sitemaps": [],
        "history_since": None,
        "windows": [],
        "months": [],
        "days": a.days,
        "top_pages": [],
        "top_queries": [],
    }
    for m in gsc_sitemaps(svc, site):
        d["sitemaps"].append(
            {
                "sitemap": m["path"],
                "errors": int(m.get("errors", 0)),
                "warnings": int(m.get("warnings", 0)),
                "downloaded": m.get("lastDownloaded", "-")[:10],
                "pending": bool(m.get("isPending")),
            }
        )
    end, by, win = google_totals(svc, site)
    d["history_since"] = min(by) if by else None
    for lab, (x, y) in (
        ("last 30 days", (0, 30)),
        ("previous 30", (30, 60)),
        ("days 60-90", (60, 90)),
    ):
        c, i = win(x, y)
        d["windows"].append({"window": lab, "clicks": c, "impressions": i})
    months = {}
    for k, r in by.items():
        m = months.setdefault(k[:7], [0, 0])
        m[0] += r["clicks"]
        m[1] += r["impressions"]
    d["months"] = [
        {"month": m, "clicks": c, "impressions": i}
        for m, (c, i) in sorted(months.items())
    ]

    for dim, key in (("page", "top_pages"), ("query", "top_queries")):
        body = {
            "startDate": str(end - datetime.timedelta(days=a.days)),
            "endDate": str(end),
            "dimensions": [dim],
            "rowLimit": a.top + 20,
        }
        rows = ex(svc.searchanalytics().query(siteUrl=site, body=body)).get("rows", [])
        d[key] = [
            {
                "clicks": r["clicks"],
                "impressions": r["impressions"],
                "position": r["position"],
                dim: r["keys"][0],
            }
            for r in rows
            if not r["keys"][0].startswith("site:")
        ][: a.top]
    return finish(a, d, show_google_perf)


def show_google_perf(d):
    maps = table("sitemap", "errors", "warnings", "downloaded", "state")
    for m in d["sitemaps"]:
        maps.add_row(
            short(m["sitemap"]),
            f"[red]{m['errors']}[/]" if m["errors"] else "0",
            f"[yellow]{m['warnings']}[/]" if m["warnings"] else "0",
            m["downloaded"],
            "[yellow]pending[/]" if m["pending"] else "[green]ok[/]",
        )
    out.print(maps)
    t = table(
        "window",
        "clicks",
        "impressions",
        right=("clicks", "impressions"),
        title=f"Google, history since {d['history_since']}",
    )
    for w in d["windows"]:
        t.add_row(w["window"], str(w["clicks"]), str(w["impressions"]))
    out.print()
    out.print(t)
    mt = table("month", "clicks", "impressions", right=("clicks", "impressions"))
    for m in d["months"]:
        mt.add_row(m["month"], str(m["clicks"]), str(m["impressions"]))
    out.print()
    out.print(mt)
    for dim, key, title in (
        ("page", "top_pages", f"top pages, last {d['days']} days"),
        (
            "query",
            "top_queries",
            f"top queries, last {d['days']} days (your site: checks hidden)",
        ),
    ):
        tt = table(
            "clicks", "impr", "pos", dim, title=title, right=("clicks", "impr", "pos")
        )
        for r in d[key]:
            tt.add_row(
                f"[green]{r['clicks']}[/]" if r["clicks"] else "0",
                str(r["impressions"]),
                f"{r['position']:.1f}",
                short(r[dim]),
            )
        out.print()
        out.print(tt)
    out.print("\n[dim]note: the totals above still include your own site: searches[/]")


# ---------------------------------------------------------------- submit (sitemaps to both engines)
def cmd_submit(a):
    """Resubmit sitemaps to Bing and Google (dry run unless --apply)."""
    d = {
        "apply": a.apply,
        "bing": None,
        "google": None,
        "no_property": [],
        "not_connected": [],
    }
    bing_on, google_on = bing_connected(), google_connected()
    if a.bing_only and not bing_on:
        bing_key()  # exit 2 with the message
    if a.google_only and not google_on:
        need_google()
    if not bing_on and not google_on:
        die(
            "neither engine is connected. Connect one or both:\n"
            "  indexwatch connect bing\n  indexwatch connect google\n"
            "To see what is set up: indexwatch doctor"
        )
    do_bing, do_google = bing_on and not a.google_only, google_on and not a.bing_only
    d["not_connected"] = [
        n for n, on in (("Bing", bing_on), ("Google", google_on)) if not on
    ]
    if do_google:  # a config problem must fail before the first write, so Google is set up before Bing submits anything
        svc = gsc(write=a.apply)
        props, sites = gsc_props(svc), all_sites()
        known = {
            p: {m["path"]: m for m in gsc_sitemaps(svc, p)}
            for p in {property_of(x, props) for x in sites} - {None}
        }
    if do_bing:
        a.urls, a.reserve = False, 5
        d["bing"] = plan_bing_submit(a)
    if do_google:
        d["google"] = []
        for site in sites:
            gp = property_of(site, props)
            if gp is None:
                d["no_property"].append(bare(site).rstrip("/"))
                continue
            for sm in sitemaps_of(site):
                m = known[gp].get(sm)
                n = (
                    (TODAY - datetime.date.fromisoformat(m["lastDownloaded"][:10])).days
                    if m and m.get("lastDownloaded")
                    else None
                )
                why = (
                    "not in Search Console"
                    if m is None
                    else "pending"
                    if m.get("isPending")
                    else "--force"
                    if a.force
                    else f"last read {n} days ago"
                    if n is not None and n > a.stale_days
                    else None
                )
                if why:
                    res = None
                    if a.apply:
                        try:
                            ex(svc.sitemaps().submit(siteUrl=gp, feedpath=sm))
                            res = "submitted"
                        except Exception as e:
                            res = msg(e, 80)
                        err.print(escape(f"Google submit {sm}: {res}"), highlight=False)
                        log_write("submit", f"google {gp} {sm}", res)
                    d["google"].append({"sitemap": sm, "reason": why, "result": res})

    def render(d):
        for name in d["not_connected"]:
            how = bing_how() if name == "Bing" else google_how()
            out.print(
                f"[yellow]{name} is not connected: skipped.[/]\n[dim]{escape(how)}[/]\n"
            )
        if d["bing"]:
            out.print("[bold]BING[/]")
            show_bing_submit(d["bing"])
        if d["google"] is not None:
            out.print(
                "\n[bold]GOOGLE[/] [dim](writing needs Full permission for the service account in Search Console)[/]"
            )
            show_results(d["google"], ("sitemap", "reason", "result"))
            for host in d["no_property"]:
                out.print(f"[yellow]{escape(host)}[/]: not in Search Console, skipped")

    bad = failed(
        (d["bing"] or {"sitemaps": [], "urls": []})["sitemaps"] + (d["google"] or [])
    )
    return finish(a, d, render, 1 if bad else 0)


# ---------------------------------------------------------------- findings of the engines
GOOGLE_ADVICE = {
    "Crawled - currently not indexed": "Google read it and chose not to index it: make the page more substantial or distinct, link to it from other pages",
    "Discovered - currently not indexed": "known but not crawled yet: link to it internally, keep the sitemap current, request indexing in Search Console",
    "URL is unknown to Google": "not discovered: confirm it is in the sitemap and linked from other pages, then request indexing in Search Console",
    "Soft 404": "Google sees an empty or error-like page: add real content, or return a proper 404",
    "Duplicate without user-selected canonical": "Google found a duplicate: set a canonical to the preferred URL",
    "Page with redirect": "the URL redirects: list the final URL in the sitemap",
    "Blocked by robots.txt": "robots.txt blocks it: remove the rule if it should be indexed",
    "Not found (404)": "the URL returns 404: fix it or remove it from the sitemap",
}


CRAWL_FIELDS = (
    "CrawlErrors",
    "Code4xx",
    "Code5xx",
    "BlockedByRobotsTxt",
    "ConnectionTimeout",
    "DnsFailures",
    "ContainsMalware",
)


def subtract_children(rows, children):
    """A parent site's crawl-stats rows include its subdomains: rows minus the per-date sum of the children's rows, floored at 0."""
    sub = {}
    for r in children:
        t = sub.setdefault(day(r["Date"]), dict.fromkeys(CRAWL_FIELDS, 0))
        for k in CRAWL_FIELDS:
            t[k] += r[k]
    return [
        {
            **r,
            **{
                k: max(0, r[k] - sub.get(day(r["Date"]), {}).get(k, 0))
                for k in CRAWL_FIELDS
            },
        }
        for r in rows
    ]


def direct_children(site, sites):
    """Sites one level below `site`. Rows nest: app.example.com's row already includes docs.app.example.com, so example.com subtracts app only."""
    host = {x: urllib.parse.urlsplit(x).netloc for x in sites}

    def under(a, b):
        return host[a].endswith("." + host[b])

    return [
        x
        for x in sites
        if under(x, site) and not any(under(x, y) and under(y, site) for y in sites)
    ]


def bing_findings(sites=None, only=None, data=None, ghosts=None):
    """Findings from Bing's site reports. sites = the verified Bing sites (default: ask Bing), only = report just
    the sites of these hosts (their direct child sites are read too, to subtract them), ghosts = the Search Console
    host URLs to compare with the Bing sites (default: ask Google when it is connected). `data`, when given, is
    filled with what was read: {site: {"stats": rows, "feeds": rows, "failed": [methods that failed]}}."""
    f, data = [], {} if data is None else data
    sites = bing_sites() if sites is None else sites
    if ghosts is None:
        ghosts = google_hosts() if google_connected() else []
    report = [
        s
        for s in sites
        if only is None or urllib.parse.urlsplit(s).netloc.lower() in only
    ]
    kids = {s: direct_children(s, sites) for s in report}

    def get(site, method):
        rows, ok = bing_ok(method, siteUrl=site)
        if not ok:
            data.setdefault(site, {}).setdefault("failed", []).append(method)
        return rows

    for h in ghosts:
        if h not in sites:
            f.append(
                fnd(
                    "bing-host-missing",
                    "warning",
                    "Bing",
                    bare(h),
                    "host is in Search Console but not in Bing Webmaster",
                    "Bing Webmaster > Add site > Import from Google Search Console",
                )
            )
    stats = {
        site: sorted(get(site, "GetCrawlStats"), key=lambda r: day(r["Date"]))
        for site in dict.fromkeys(report + [k for v in kids.values() for k in v])
    }
    for site, rows in stats.items():
        data.setdefault(site, {})["stats"] = rows
    for site in report:
        host = bare(site)
        if any(data[k].get("failed") for k in kids[site]):
            data[site].setdefault("failed", []).append("GetCrawlStats of a child site")
        for i in get(site, "GetCrawlIssues"):
            f.append(
                fnd(
                    "bing-crawl-issue",
                    "error",
                    "Bing",
                    host,
                    f"crawl issue {json.dumps(i)[:80]}",
                    "see Bing Webmaster > Reports",
                )
            )
        cs, own = stats[site], ""
        if kids[site]:
            cs, own = (
                subtract_children(cs, [r for x in kids[site] for r in stats[x]]),
                " (own: subdomain rows subtracted)",
            )
        if cs:
            c = cs[-1]
            for key, code, what, sev, advice in [
                (
                    "Code4xx",
                    "bing-client-errors",
                    "URLs return 4xx",
                    "error",
                    "fix or redirect the broken URLs",
                ),
                (
                    "Code5xx",
                    "bing-server-errors",
                    "URLs return 5xx",
                    "error",
                    "check the server",
                ),
                (
                    "BlockedByRobotsTxt",
                    "bing-blocked-by-robots",
                    "URLs blocked by robots.txt",
                    "warning",
                    "check that this is intended",
                ),
                (
                    "ConnectionTimeout",
                    "bing-timeouts",
                    "connection timeouts",
                    "warning",
                    "check hosting speed",
                ),
                (
                    "DnsFailures",
                    "bing-dns-failures",
                    "DNS failures",
                    "error",
                    "check DNS",
                ),
                (
                    "ContainsMalware",
                    "bing-malware",
                    "URLs flagged as malware",
                    "error",
                    "clean the site and request a review",
                ),
            ]:
                if c[key]:
                    f.append(
                        fnd(code, sev, "Bing", host, f"{c[key]} {what}{own}", advice)
                    )
            latest = day(cs[-1]["Date"])
            errs = [
                r for r in cs if r["CrawlErrors"] and (latest - day(r["Date"])).days < 14
            ]
            if errs:
                last = max(day(r["Date"]) for r in errs)
                total = sum(r["CrawlErrors"] for r in errs)
                f.append(
                    fnd(
                        "bing-crawl-errors",
                        "warning" if (latest - last).days <= 2 else "info",
                        "Bing",
                        host,
                        f"{total} crawl errors in the last 14 days of data, latest {last} (data runs to {latest}){own}",
                        "which URLs is only visible in the Bing UI (Site Explorer)",
                    )
                )
        feeds = get(site, "GetFeeds")
        data[site]["feeds"] = feeds
        for fd in feeds:
            if same_site(site, fd["Url"]):
                n = (TODAY - day(fd["LastCrawled"])).days
                if fd["Status"] != "Success":
                    f.append(
                        fnd(
                            "bing-sitemap-status",
                            "error",
                            "Bing",
                            bare(fd["Url"]),
                            f"sitemap status {fd['Status']}",
                            "fix the sitemap or run indexwatch bing submit --apply",
                        )
                    )
                elif n > 30:
                    f.append(
                        fnd(
                            "bing-sitemap-stale",
                            "warning",
                            "Bing",
                            bare(fd["Url"]),
                            f"sitemap not read for {n} days",
                            "indexwatch bing submit --apply --force",
                        )
                    )
        if get(site, "GetBlockedUrls"):
            f.append(
                fnd(
                    "bing-urls-blocked",
                    "info",
                    "Bing",
                    host,
                    "URLs are blocked in Bing Webmaster",
                    "check that they should stay blocked",
                )
            )
    return f


def google_sitemap_findings(sitemaps):
    f = []
    for m in sitemaps:
        if int(m.get("errors", 0)):
            f.append(
                fnd(
                    "google-sitemap-errors",
                    "error",
                    "Google",
                    bare(m["path"]),
                    f"sitemap has {m['errors']} errors",
                    "open it in Search Console",
                )
            )
        if int(m.get("warnings", 0)):
            f.append(
                fnd(
                    "google-sitemap-warnings",
                    "warning",
                    "Google",
                    bare(m["path"]),
                    f"sitemap has {m['warnings']} warnings",
                    "open it in Search Console",
                )
            )
        if m.get("isPending"):
            f.append(
                fnd(
                    "google-sitemap-pending",
                    "warning",
                    "Google",
                    bare(m["path"]),
                    f"sitemap pending since {m.get('lastSubmitted', '?')[:10]}",
                    "resubmit it in Search Console",
                )
            )
    return f


def google_url_findings(rows):
    f = []
    for r in rows:
        u, state = bare(r["url"]), r.get("coverageState", "")
        if r["verdict"] != "PASS":
            f.append(
                fnd(
                    "google-not-indexed",
                    "warning",
                    "Google",
                    u,
                    state,
                    GOOGLE_ADVICE.get(state, "see the URL in Search Console"),
                )
            )
        for key, code, ok, advice in (
            (
                "pageFetchState",
                "google-fetch-failed",
                "SUCCESSFUL",
                "Google could not fetch the page",
            ),
            (
                "robotsTxtState",
                "google-robots-blocked",
                "ALLOWED",
                "robots.txt blocks Google",
            ),
            (
                "indexingState",
                "google-indexing-forbidden",
                "INDEXING_ALLOWED",
                "the page forbids indexing (noindex?)",
            ),
        ):
            if (
                r.get(key) and r[key] != ok and "UNSPECIFIED" not in r[key]
            ):  # UNSPECIFIED = Google has no data yet
                f.append(fnd(code, "error", "Google", u, f"{key} {r[key]}", advice))
        if (
            r.get("googleCanonical")
            and r.get("userCanonical")
            and norm(r["googleCanonical"]) != norm(r["userCanonical"])
        ):
            f.append(
                fnd(
                    "google-canonical-differs",
                    "warning",
                    "Google",
                    u,
                    f"Google chose another canonical: {bare(r['googleCanonical'])}",
                    "make the pages differ or point the canonical at the preferred URL",
                )
            )
        if r.get("richResults") not in (None, "", "PASS", "VERDICT_UNSPECIFIED"):
            f.append(
                fnd(
                    "google-rich-results",
                    "warning",
                    "Google",
                    u,
                    f"rich results {r['richResults']}",
                    "fix the structured data",
                )
            )
    return f


def config_findings(count):
    """Hosts whose sitemaps list a different number of pages than the config expects. count(host) = the number
    of sitemap pages the caller already knows, None to skip the host."""
    f = []
    for host, s in CFG["sites"].items():
        if "pages" in s:
            n = count(host)
            if n is not None and n != s["pages"]:
                f.append(
                    fnd(
                        "config-pages-mismatch",
                        "warning",
                        "Config",
                        host,
                        f"sitemap lists {n} pages, config expects {s['pages']}",
                        "check the sitemap, or update pages in the config",
                    )
                )
    return f


# Chinese, Japanese and Thai are written without spaces: each of these characters counts as a word
NO_SPACES = re.compile(
    "[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]"
)


def count_words(text):
    return len(NO_SPACES.findall(text)) + len(NO_SPACES.sub(" ", text).split())


class PageFacts(HTMLParser):
    """What the SEO checks need from one HTML page."""

    def __init__(self, url=""):
        super().__init__()
        self.title, self.desc, self.canonical, self.lang = "", None, None, None
        self.h1, self.imgs_no_alt, self.noindex, self.viewport, self.og_image = (
            0,
            0,
            False,
            False,
            False,
        )
        self.ld, self._in, self._buf = [], None, ""
        self.words, self._head, self._skip, self._titled = (
            0,
            False,
            0,
            False,
        )  # words of text outside head, title, script, style, template
        self.icons, self.icon_inline, self.url = [], False, url

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "head":
            self._head = True
        elif tag == "body":
            self._head = False  # </head> is optional
        elif tag in ("script", "style", "template", "title"):
            self._skip += 1
        if tag == "html":
            self.lang = a.get("lang")
        elif tag == "meta":
            n, p = (a.get("name") or "").lower(), a.get("property")
            if n == "description":
                self.desc = a.get("content") or ""
            elif n in ("robots", "googlebot") and noindex(a.get("content") or ""):
                self.noindex = True
            elif n == "viewport":
                self.viewport = True
            elif p == "og:image":
                self.og_image = True
        elif tag == "link" and "canonical" in (a.get("rel") or "").lower().split():
            self.canonical = a.get("href")
        elif (
            tag == "link"
            and "icon" in (a.get("rel") or "").lower().split()
            and a.get("href")
        ):
            href = urllib.parse.urljoin(self.url, a["href"])
            if a["href"].strip().lower().startswith("data:"):
                self.icon_inline = True  # declared, nothing to fetch
            elif is_url(href) and href not in self.icons:
                self.icons.append(href)
        elif tag == "h1":
            self.h1 += 1
        elif tag == "img" and a.get("alt") is None:
            self.imgs_no_alt += 1
        elif (
            tag == "title" and not self._titled
        ):  # only the first one: an inline <svg><title> is not the page title
            self._in, self._buf, self._titled = tag, "", True
        elif tag == "script" and a.get("type") == "application/ld+json":
            self._in, self._buf = tag, ""

    def handle_data(self, data):
        if self._in:
            self._buf += data
        if not self._head and not self._skip:
            self.words += count_words(data)

    def handle_endtag(self, tag):
        if tag == "head":
            self._head = False
        if tag in ("script", "style", "template", "title"):
            self._skip = max(0, self._skip - 1)
        if tag == self._in:
            if tag == "title":
                self.title = self._buf.strip()
            else:
                self.ld.append(self._buf)
            self._in = None


# one robots directive: noindex or none (= noindex, nofollow), after an optional "botname:" prefix; "max-image-preview:none" is not one
NOINDEX = re.compile(r"(?:(?!max-|unavailable_after)[\w-]+:\s*)?(noindex|none)", re.I)


def noindex(content):
    return any(NOINDEX.fullmatch(d.strip()) for d in content.split(","))


CRAWLERS = ("Googlebot", "bingbot", "*")


def rule_status(w, u, st, final):
    if st != 200:
        return [
            fnd(
                "page-status",
                "error",
                "Page",
                w,
                f"sitemap URL returns HTTP {st}",
                "fix the page or remove it from the sitemap",
            )
        ]
    if final != u:
        return [
            fnd(
                "page-redirect",
                "error",
                "Page",
                w,
                f"sitemap URL redirects to {final}",
                "list the final URL in the sitemap",
            )
        ]
    return []


def rule_thin(w, words, min_words):
    """Under min_words words of raw-HTML text the page counts as a JavaScript shell."""
    if words < min_words:
        return [
            fnd(
                "shell",
                "warning",
                "Page",
                w,
                f"{words} words of text in the raw HTML (threshold {min_words})",
                "content appears only after JavaScript runs: prerender real text for this route",
            )
        ]
    return []


def rule_xrobots(w, headers):
    if noindex(headers.get("x-robots-tag", "")):
        return [
            fnd(
                "noindex-header",
                "error",
                "Page",
                w,
                "X-Robots-Tag noindex in the response",
                "remove the header if the page should be indexed",
            )
        ]
    return []


def rule_shared_canonical(canons):
    """canons = {(host, canonical): [sitemap urls whose raw HTML declares it]}."""
    return [
        fnd(
            "canonical-shared",
            "warning",
            "Page",
            host,
            f"{len(set(ws))} routes share one canonical: {c}",
            "each route needs its own self-referencing canonical in the raw HTML (same shell served for every route?)",
        )
        for (host, c), ws in canons.items()
        if len(set(ws)) > 1
    ]


def rule_robots(host, api, robots):
    """robots = robots.txt text of the API's origin when an api is configured, else of the host."""
    if api:
        # known limit: urllib.robotparser takes the first matching rule (Google takes the longest match) and ignores * and $ wildcards,
        # so a verdict can differ from Googlebot's: compare with the real robots.txt before trusting a surprising one
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(robots.splitlines())
        if not all(rp.can_fetch(agent, api) for agent in CRAWLERS):
            return [
                fnd(
                    "robots-blocks-api",
                    "error",
                    "Page",
                    host,
                    f"robots.txt blocks the API the pages load: {api}",
                    "crawlers that render JavaScript then see an empty page (Soft 404): remove the Disallow and send X-Robots-Tag: noindex on the API instead",
                )
            ]
    elif m := re.search(r"(?im)^disallow:\s*(/api\S*)", robots):
        return [
            fnd(
                "robots-disallows-api",
                "warning",
                "Page",
                host,
                f"robots.txt disallows {m.group(1)}",
                "fine only if no page loads data from it; set api for this site in the config to check exactly",
            )
        ]
    return []


def rule_api_header(api, st, headers):
    if st == 200 and not noindex(headers.get("x-robots-tag", "")):
        return [
            fnd(
                "api-header-missing",
                "warning",
                "Page",
                bare(api),
                "API response has no X-Robots-Tag: noindex",
                "JSON endpoints can end up in the index: send the header",
            )
        ]
    if st not in (0, 200):
        return [
            fnd(
                "api-status",
                "info",
                "Page",
                bare(api),
                f"API returned HTTP {st}: header not checked",
                "check the api URL in the config",
            )
        ]
    return []


def rule_icons(host, declared, favicon=None):
    """declared = {icon url: (status, content_type)} from the pages' <link rel=icon>; favicon = the same for /favicon.ico, fetched when none is declared.
    A 200 text/html is an SPA shell answering for a missing file; status 0 (network failure) is already in FAILS."""

    def miss(a):  # 429 and 5xx are an incomplete fetch, not a missing icon
        return (400 <= a[0] < 500 and a[0] != 429) or (
            a[0] == 200 and a[1].lower().startswith("text/html")
        )

    f = [
        fnd(
            "icon-broken",
            "warning",
            "Page",
            host,
            f"declared icon does not resolve: {u}",
            "serve an image at that URL or fix the <link>",
        )
        for u, a in declared.items()
        if miss(a)
    ]
    if not declared and favicon and miss(favicon):
        f.append(
            fnd(
                "icon-none",
                "warning",
                "Page",
                host,
                "no icon: pages declare none and /favicon.ico is missing",
                'declare one with <link rel="icon"> or serve /favicon.ico',
            )
        )
    return f


def host_findings(base, icons=(), inline_icon=False, guess_api=True):
    """Per-host rules; base is https://host, icons the icon URLs its pages declare, inline_icon = a page declares a data: icon.
    guess_api = also look for a Disallow: /api in robots.txt when the config has no api for the host."""
    host = urllib.parse.urlsplit(base).netloc
    api = CFG["sites"].get(host, {}).get("api")
    root = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(api)) if api else base
    f = rule_robots(host, api, fetch(root + "/robots.txt")) if api or guess_api else []
    if api:
        st, _, hd, _ = fetch_full(api)
        f += rule_api_header(api, st, hd)

    def probe(u):
        st, _, hd, _ = fetch_full(u)
        return st, hd.get("content-type", "")

    return f + rule_icons(
        host,
        {u: probe(u) for u in icons},
        None if icons or inline_icon else probe(base + "/favicon.ico"),
    )


def audit_page(u):
    """Fetch one page and apply the rules that need that page alone. Returns (facts, findings, p), or None when the
    fetch was incomplete (timeout, 429, 5xx: already in FAILS). facts is what the history stores: status, title,
    description, canonical (absolute), h1 and words, None where the page has no such thing. p is the parsed
    PageFacts of an HTML page that answered 200, else None."""
    code, final, hd, text = fetch_full(u)
    p, w = PageFacts(u), bare(u)
    if code == 0 or code == 429 or code >= 500:  # incomplete fetch: already in FAILS
        return None
    f = rule_status(w, u, code, final)
    facts = dict.fromkeys(("title", "description", "canonical", "h1", "words"))
    facts["status"] = code
    if code != 200:
        return facts, f, None
    ctype = hd.get("content-type", "").split(";")[0].strip().lower()
    if ctype not in HTML_TYPES:  # a PDF or an image in the sitemap: no HTML rules
        return facts, f + rule_xrobots(w, hd), None
    p.feed(text)
    if p.canonical:
        p.canonical = urllib.parse.urljoin(
            u, p.canonical
        )  # a relative canonical is relative to the page
    f += rule_thin(w, p.words, CFG["min_words"]) + rule_xrobots(w, hd)
    if not p.title:
        f.append(fnd("title-missing", "error", "Page", w, "no <title>", "add a title"))
    elif not 50 <= len(p.title) <= 60:
        f.append(
            fnd(
                "title-length",
                "warning",
                "Page",
                w,
                f"title is {len(p.title)} characters",
                "Bing recommends 50-60",
            )
        )
    if p.desc is None or not p.desc.strip():
        f.append(
            fnd(
                "description-missing",
                "error",
                "Page",
                w,
                "no meta description",
                "add one",
            )
        )
    elif len(p.desc) > 160:
        f.append(
            fnd(
                "description-long",
                "warning",
                "Page",
                w,
                f"description is {len(p.desc)} characters (over 160)",
                "shorten it to 160 or fewer",
            )
        )
    elif len(p.desc) < 150:
        f.append(
            fnd(
                "description-short",
                "info",
                "Page",
                w,
                f"description is {len(p.desc)} characters (Bing suggests 150-160)",
                "fine if it says what the page is",
            )
        )
    if p.h1 != 1:
        f.append(
            fnd(
                "h1-count",
                "warning",
                "Page",
                w,
                f"{p.h1} <h1> elements",
                "use exactly one",
            )
        )
    if not p.canonical:
        f.append(
            fnd(
                "canonical-missing",
                "warning",
                "Page",
                w,
                "no canonical link",
                "add a self-referencing canonical",
            )
        )
    elif norm(p.canonical) != norm(u):
        f.append(
            fnd(
                "canonical-elsewhere",
                "warning",
                "Page",
                w,
                f"canonical points elsewhere: {bare(p.canonical)}",
                "check that this is intended",
            )
        )
    if p.noindex:
        f.append(
            fnd(
                "noindex-meta",
                "error",
                "Page",
                w,
                "meta robots noindex",
                "remove it if the page should be indexed",
            )
        )
    if not p.lang:
        f.append(
            fnd(
                "lang-missing",
                "warning",
                "Page",
                w,
                "no lang on <html>",
                "add lang",
            )
        )
    if not p.viewport:
        f.append(
            fnd(
                "viewport-missing",
                "warning",
                "Page",
                w,
                "no viewport meta",
                "add one for mobile",
            )
        )
    if p.imgs_no_alt:
        f.append(
            fnd(
                "img-alt-missing",
                "warning",
                "Page",
                w,
                f"{p.imgs_no_alt} images without alt",
                'describe them or use alt=""',
            )
        )
    for blob in p.ld:
        try:
            json.loads(blob)
        except ValueError:
            f.append(
                fnd(
                    "jsonld-invalid",
                    "error",
                    "Page",
                    w,
                    "JSON-LD does not parse",
                    "fix the structured data",
                )
            )
    facts.update(
        title=p.title,
        description=p.desc,
        canonical=p.canonical,
        h1=p.h1,
        words=p.words,
    )
    return facts, f, p


def new_extras():
    """What the pages of a run leave for the per-host and per-site rules: icons, inline icons, pages without og:image."""
    return {"icons": {}, "inline": set(), "no_og": {}}


def note_page(extras, u, p):
    host = urllib.parse.urlsplit(u).netloc
    extras["icons"].setdefault(host, {}).update(dict.fromkeys(p.icons))
    if p.icon_inline:
        extras["inline"].add(host)
    if not p.og_image:
        extras["no_og"].setdefault(host, []).append(bare(u))


def og_findings(extras):
    return [
        fnd(
            "og-image-missing",
            "info",
            "Page",
            host,
            f"{len(ws)} pages without og:image",
            "add one for link previews",
        )
        for host, ws in extras["no_og"].items()
    ]


def cross_findings(pages):
    """The rules across pages, from the stored facts: pages = {url: facts of audit_page}."""
    canons, seen_t, seen_d = {}, {}, {}
    for u, x in pages.items():
        host, w = urllib.parse.urlparse(u).netloc, bare(u)
        if x["canonical"]:
            canons.setdefault((host, x["canonical"]), []).append(w)
        seen_t.setdefault((host, x["title"]), []).append(w)
        seen_d.setdefault((host, x["description"]), []).append(w)
    f = rule_shared_canonical(canons)
    for seen, label in ((seen_t, "title"), (seen_d, "description")):
        for (_, text), ws in seen.items():
            if text and len(ws) > 1:
                f.append(
                    fnd(
                        f"{label}-duplicate",
                        "warning",
                        "Page",
                        f"{len(ws)} pages on {ws[0].split('/')[0]}",
                        f"identical {label}: {text[:50]}",
                        f"give each page its own {label}",
                    )
                )
    return f


def audit_findings(urls, guess_api=True):
    """Bing's SEO-report rules, checked on the live HTML (neither API exposes that report), plus the crawl rules."""
    f, extras, facts = [], new_extras(), {}
    with err.status("auditing pages") as st:
        for n, u in enumerate(urls, 1):
            st.update(f"auditing pages {n}/{len(urls)}")
            if got := audit_page(u):
                facts[u] = got[0]
                f += got[1]
                if got[2]:
                    note_page(extras, u, got[2])
    f += og_findings(extras) + cross_findings(facts)
    with err.status("checking robots.txt and icons"):
        for base in dict.fromkeys(
            "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(u)) for u in urls
        ):
            host = urllib.parse.urlsplit(base).netloc
            f += host_findings(
                base,
                list(extras["icons"].get(host, ())),
                host in extras["inline"],
                guess_api,
            )
    return f


SEV = {"error": "red", "warning": "yellow", "info": "blue"}


def findings_doc(findings):
    order = {"error": 0, "warning": 1, "info": 2}
    findings = sorted(
        findings, key=lambda x: (order[x["severity"]], x["source"], x["where"])
    )
    return {
        "findings": findings,
        "counts": {s: sum(x["severity"] == s for x in findings) for s in order},
    }


def findings_table(findings, title=None):
    t = table("", "source", "where", "finding", "suggested action", title=title)
    for x in findings:
        t.add_row(
            f"[{SEV[x['severity']]}]{x['severity'][:4].upper()}[/]",
            x["source"],
            escape(x["where"]),
            escape(x["finding"]),
            f"[dim]{escape(x['action'])}[/]",
        )
    return t


def show_findings(d):
    if not d["findings"]:
        out.print("[green]nothing to report[/]")
        return
    out.print(findings_table(d["findings"]))
    c = d["counts"]
    out.print(
        f"\n[red]{c['error']} errors[/], [yellow]{c['warning']} warnings[/], [blue]{c['info']} notes[/]"
    )


def sitemap_scan():
    """([every sitemap URL, in order, unique], [sitemaps that failed])."""
    urls, failed = [], []
    for site in all_sites():
        for _sm, rows in site_sitemaps(site, failed):
            urls += [loc for loc, _ in rows or []]
    return list(dict.fromkeys(urls)), failed


def plan_list(lines, sitemap):
    """Plain-data plan for the Bing URL list. Blank and non-URL lines are kept as they are."""

    def key(u):  # RFC 3986: an empty path equals "/", so the root URL has one identity
        return (
            u + "/"
            if urllib.parse.urlsplit(u).path == "" and not urllib.parse.urlsplit(u).query
            else u
        )

    def url_of(
        line,
    ):  # the URL of a line is its first token, the rest is the author's note
        return (line.split() or [""])[0]

    sm = {key(u) for u in sitemap}
    sm_by_norm = {}
    for u in sm:
        sm_by_norm.setdefault(norm(u), u)
    kept, remove, seen = [], [], []
    for line in lines:
        tok = url_of(line)
        u = key(tok)
        if not is_url(tok):
            kept.append(line)
            continue
        if "#" in u:
            why = "fragment"
        elif u in seen:
            why = "duplicate"
        elif u not in sm and (
            sm_by_norm.get(norm(u), u) != u
            or any(v != u and norm(v) == norm(u) for v in seen)
        ):
            why = "slash variant"
        else:
            why = None
        seen.append(u)
        if why:
            remove.append({"line": tok, "reason": why})
        else:
            kept.append(line)
    have = {key(url_of(x)) for x in kept}
    add = [u for u in dict.fromkeys(sitemap) if key(u) not in have]
    stale = [url_of(x) for x in kept if is_url(url_of(x)) and key(url_of(x)) not in sm]
    out_lines = list(kept)
    for u in add:
        host = urllib.parse.urlsplit(u).netloc
        at = max(
            (
                k
                for k, x in enumerate(out_lines)
                if urllib.parse.urlsplit(url_of(x)).netloc == host
            ),
            default=len(out_lines) - 1,
        )
        out_lines.insert(at + 1, u)
    return {"add": add, "remove": remove, "stale": stale, "lines": out_lines}


def list_findings(path, sitemap, failed):
    """The state of the Bing URL list as findings (source List)."""
    where = str(path)
    if not Path(path).exists():
        return [
            fnd(
                "list-file-missing",
                "info",
                "List",
                where,
                "Bing URL list not found",
                "set url_list in the config",
            )
        ]
    if failed:
        return [
            fnd(
                "list-not-compared",
                "info",
                "List",
                where,
                f"list not compared: could not fetch {', '.join(bare(x) for x in failed)}",
                "rerun when the sitemap answers",
            )
        ]
    plan = plan_list(Path(path).read_text(encoding="utf-8-sig").splitlines(), sitemap)
    how = "indexwatch list sync (dry run) / indexwatch list sync --apply"
    frag = [r for r in plan["remove"] if r["reason"] == "fragment"]
    dup = [r for r in plan["remove"] if r["reason"] != "fragment"]
    f = []
    if frag:
        f.append(
            fnd(
                "list-fragments",
                "warning",
                "List",
                where,
                f"{len(frag)} list lines are fragment URLs",
                how,
            )
        )
    if dup:
        f.append(
            fnd(
                "list-duplicates",
                "warning",
                "List",
                where,
                f"{len(dup)} list lines are duplicates or slash variants",
                how,
            )
        )
    if plan["add"]:
        f.append(
            fnd(
                "list-urls-missing",
                "info",
                "List",
                where,
                f"{len(plan['add'])} sitemap URLs missing from the Bing list",
                how,
            )
        )
    if plan["stale"]:
        f.append(
            fnd(
                "list-stale",
                "info",
                "List",
                where,
                f"{len(plan['stale'])} list lines not in any sitemap",
                how,
            )
        )
    return f


def cmd_list_sync(a):
    path = Path(
        a.list or CFG["url_list"]
    ).resolve()  # a symlinked list is written through the link
    if not path.exists():
        die(f"URL list not found: {path}")
    with err.status("reading sitemaps"):
        sitemap, failed = sitemap_scan()
    plan = plan_list(path.read_text(encoding="utf-8-sig").splitlines(), sitemap)
    todo = bool(plan["add"] or plan["remove"])
    written = False
    if (
        a.apply and todo and not failed
    ):  # with a sitemap missing the add set may be incomplete: write nothing
        bak, tmp = path.with_name(path.name + ".bak"), path.with_name(path.name + ".tmp")
        bak.write_bytes(path.read_bytes())
        tmp.write_text("\n".join(plan["lines"]) + "\n", encoding="utf-8")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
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

    def render(d):
        out.print(
            "[bold green]APPLY[/]"
            if d["apply"]
            else "[bold yellow]DRY RUN[/] nothing is written; add --apply",
            f"- {escape(d['list'])}\n",
        )
        for u in d["add"]:
            out.print(f"[green]ADD   [/] {escape(u)}")
        for r in d["remove"]:
            out.print(f"[red]REMOVE[/] {escape(r['line'])}  [dim]({r['reason']})[/]")
        for u in d["stale"]:
            out.print(
                f"[yellow]STALE [/] {escape(u)}  [dim](not in any sitemap; kept)[/]"
            )
        out.print(
            f"\n{len(d['add'])} to add, {len(d['remove'])} to remove, {len(d['stale'])} stale (never removed)"
        )
        if d["written"]:
            out.print(f"[green]written[/], previous content in {escape(d['list'])}.bak")
        for sm in d["failed_sitemaps"]:
            out.print(
                f"[red]could not fetch sitemap[/] {escape(sm)}: the add list may be incomplete"
                + (", nothing written" if d["apply"] else "")
            )

    return finish(a, d, render, 3 if failed else 1 if todo and not a.apply else 0)


def missing_findings(hosts):
    return [
        fnd(
            "sitemap-missing",
            "info",
            "Page",
            bare(h).rstrip("/"),
            "no sitemap found: robots.txt lists none and /sitemap.xml does not exist",
            "publish a sitemap and list it in robots.txt",
        )
        for h in dict.fromkeys(hosts)
    ]


def not_connected_findings(names):
    """One info finding for each engine in `names` that was not connected: never an error."""
    f = []
    if "bing" in names:
        f.append(
            fnd(
                "bing-not-connected",
                "info",
                "Bing",
                "-",
                "Bing was not connected: no Bing crawl or sitemap data in this snapshot",
                one_line(bing_how()),
            )
        )
    if "google" in names:
        f.append(
            fnd(
                "google-not-connected",
                "info",
                "Google",
                "-",
                "Google was not connected: no Search Console data in this snapshot",
                one_line(google_how()),
            )
        )
    return f


# ---------------------------------------------------------------- check (no account needed)
LASTMOD_FINDINGS = {
    "lastmod-missing": (
        "info",
        "have no lastmod",
        "add the date each page last changed",
    ),
    "lastmod-bad": (
        "warning",
        "have a lastmod that is not a valid date",
        "use a W3C date such as 2026-01-31",
    ),
    "lastmod-future": (
        "warning",
        "have a lastmod in the future",
        "use the date the page last changed",
    ),
}


def sitemap_findings(sm, rows):
    """The lastmod checks of one sitemap as findings: one per problem, with the number of URLs it affects."""
    where = bare(sm)
    if not rows:
        return [
            fnd(
                "sitemap-empty",
                "warning",
                "Page",
                where,
                "the sitemap has no URLs, or could not be read",
                "list the pages in it, or fix the address",
            )
        ]
    n = {}
    for _, lm in rows:
        code = lastmod_problem(lm)[0]
        if code:
            n[code] = n.get(code, 0) + 1
    return [
        fnd(
            code,
            LASTMOD_FINDINGS[code][0],
            "Page",
            where,
            f"{k} of {len(rows)} URLs {LASTMOD_FINDINGS[code][1]}",
            LASTMOD_FINDINGS[code][2],
        )
        for code, k in n.items()
    ]


def split_site(arg):
    """(origin, page) of a command-line site. page is the URL when it has a path other than /, else None."""
    t = urllib.parse.urldefrag(arg.strip())[0]
    t = t if "://" in t else "https://" + t
    try:
        sp = urllib.parse.urlsplit(t)
        sp.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        sp = None
    if sp is None or sp.scheme.lower() not in ("http", "https") or not sp.hostname:
        die(
            f"not a site address: {arg} (examples: example.com, https://example.com, http://localhost:8000)"
        )
    return origin(t), (None if sp.path in ("", "/") and not sp.query else t)


def check_site(base, page, limit):
    """Plain data for one site given to `check`: what was found on one page, or on the pages of its sitemaps."""
    doc = {
        "site": base,
        "reachable": True,
        "pages_total": 0,
        "pages_checked": 0,
        "sitemaps": [],
    }
    first = len(FAILS)
    if (
        fetch_full(base + "/robots.txt")[0] == 0
    ):  # no answer at all: say so once and stop
        why = re.sub(
            r"^fetch \S+: ", "", FAILS[first] if len(FAILS) > first else "no answer"
        )
        del FAILS[first:]
        FAILS.append(f"{bare(base)}: cannot connect: {why}")
        return {**doc, "reachable": False, **findings_doc([])}
    findings, urls = [], [page]
    if not page:
        failed, urls = [], []
        for sm, rows in site_sitemaps(base + "/", failed):
            if rows is None:
                findings += missing_findings([base])
                continue
            doc["sitemaps"].append({"sitemap": sm, "urls": len(rows)})
            findings += sitemap_findings(sm, rows)
            urls += [loc for loc, _ in rows]
        urls = list(dict.fromkeys(urls)) or [base + "/"]
    doc["pages_total"] = len(urls)
    todo = urls[:limit] if limit else urls
    doc["pages_checked"] = len(todo)
    findings += audit_findings(todo, guess_api=False)
    return {**doc, **findings_doc(findings)}


def cmd_check(a):
    if a.limit < 0:
        die("--limit must be 0 or more")
    targets = [
        split_site(x) for x in dict.fromkeys(a.sites)
    ]  # every argument is checked before the first fetch
    d = {
        "sites": [check_site(base, page, a.limit) for base, page in targets],
        "connected": {"bing": bing_connected(), "google": google_connected()},
    }
    bad = any(s["counts"]["error"] for s in d["sites"])
    return finish(a, d, show_check, 1 if bad else 0)


def show_check(d):
    for s in d["sites"]:
        c, n, t = s["counts"], s["pages_checked"], s["pages_total"]
        pages = (
            f"checked {n} of {t} pages (raise with --limit)"
            if n < t
            else f"{n} page{'s' if n != 1 else ''} checked"
        )
        out.print(
            f"[bold]{short(s['site'])}[/]: "
            + (
                f"{pages}, [red]{c['error']} errors[/], [yellow]{c['warning']} warnings[/], [blue]{c['info']} notes[/]"
                if s["reachable"]
                else "[red]could not connect, nothing checked[/]"
            )
        )
    for s in d["sites"]:
        if s["findings"]:
            out.print()
            out.print(findings_table(s["findings"], title=bare(s["site"])))
    off = [
        f"indexwatch connect {name}"
        for name, on in (
            ("bing", d["connected"]["bing"]),
            ("google", d["connected"]["google"]),
        )
        if not on
    ]
    if not all(s["reachable"] for s in d["sites"]):
        nxt = "Check the address and that the site is up, then run check again."
    else:
        nxt = (
            "Fix the errors, then run check again. "
            if any(s["counts"]["error"] for s in d["sites"])
            else ""
        )
        nxt += (
            "To add index and crawl data, run " + " or ".join(off) + "."
            if off
            else "Run indexwatch sync to keep a history of these sites."
        )
    out.print(f"\n{escape(nxt)}")


# ---------------------------------------------------------------- lastmod
def lastmod_problem(lm):
    """(code, why) when a lastmod value is missing, not a real W3C date or in the future; (None, None) when it is fine."""
    when = lastmod_date(lm) if W3C.match(lm) else None
    return (
        ("lastmod-missing", "no lastmod")
        if not lm
        else ("lastmod-bad", f"bad format {lm}")
        if when is None
        else ("lastmod-future", f"in the future {lm}")
        if when > TODAY
        else (None, None)
    )


# ---------------------------------------------------------------- sites, sync
def site_host(arg):
    """The host of a site given as a host name or a URL: lower case, no trailing dot, no default port."""
    sp = urllib.parse.urlsplit(split_site(arg)[0])
    host = (sp.hostname or "").rstrip(".")  # hostname is lower case
    if ":" in host:
        host = f"[{host}]"
    return (
        host
        if sp.port in (None, 443 if sp.scheme == "https" else 80)
        else f"{host}:{sp.port}"
    )


def open_store():
    try:
        return store.open_db(CFG["data_dir"])
    except store.StoreError as e:
        die(msg(e, 300))


def open_store_ro():
    """The history for a command that only reads: nothing is created, a missing database is "no snapshot yet"."""
    try:
        return store.open_ro(CFG["data_dir"])
    except store.StoreError as e:
        die(msg(e, 300))


def discover():
    """([{host, base, engines}], Bing site URLs): every site the config and the connected engines know.
    engines says which of "bing" and "google" know the host."""
    found, bsites = {}, []

    def add(url, engine=None):
        host = urllib.parse.urlsplit(url).netloc.lower()
        s = found.setdefault(
            host, {"host": host, "base": origin(url) + "/", "engines": []}
        )
        if engine and engine not in s["engines"]:
            s["engines"].append(engine)

    if bing_connected():
        bsites = bing_sites()
        for s in bsites:
            add(s, "bing")
    for s in google_hosts() if google_connected() else []:
        add(s, "google")
    for h in CFG["sites"]:
        add(f"https://{h}/")
    return list(found.values()), bsites


def cmd_sites(a):
    conn = open_store() if a.only or a.all else open_store_ro()
    try:
        if a.only:
            store.set_tracked(conn, list(dict.fromkeys(site_host(x) for x in a.only)))
        elif a.all:
            store.set_tracked(conn, [])
        chosen, counts = store.tracked(conn), store.page_counts(conn)
    finally:
        conn.close()
    found, _ = discover()
    rows = {s["host"]: s for s in found}
    for h in chosen:
        rows.setdefault(h, {"host": h, "engines": []})
    d = {
        "database": str(Path(CFG["data_dir"]) / "history.db"),
        "chosen": bool(chosen),
        "sites": [
            {
                "host": h,
                "tracked": not chosen or h in chosen,
                "engines": s["engines"],
                "pages": counts.get(h),
            }
            for h, s in rows.items()
        ],
    }

    def render(d):
        if not d["sites"]:
            out.print(
                "no sites found. Connect an engine (indexwatch connect bing, indexwatch connect google), "
                "or run: indexwatch sites --only HOST. To see what is set up: indexwatch doctor"
            )
            return
        t = table("host", "tracked", "known to", "pages", right=("pages",))
        for s in d["sites"]:
            t.add_row(
                escape(s["host"]),
                "yes" if s["tracked"] else "no",
                ", ".join(s["engines"]) or "-",
                "-" if s["pages"] is None else str(s["pages"]),
            )
        out.print(t)
        out.print(
            "[dim]sites --only HOST... chooses the tracked sites, sites --all tracks every site again[/]"
            if d["chosen"]
            else "[dim]no choice made: every site is tracked. sites --only HOST... chooses.[/]"
        )

    return finish(a, d, render)


def stale(checked, fresh):
    """A checked value must be fetched again: --fresh, never checked, or checked max_age_days ago or more."""
    return bool(
        fresh
        or not checked
        or (TODAY - datetime.date.fromisoformat(checked)).days >= CFG["max_age_days"]
    )


def utc_now():
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_write(command, target, result):
    """Append one line to writes.log in the data directory: what a command wrote outside the tool's own files."""
    line = json.dumps(
        {
            "time": utc_now(),
            "command": command,
            "target": target,
            "result": redact(result),
        }
    )
    try:
        folder = Path(CFG["data_dir"])
        store.private_dir(folder)
        fd = os.open(
            folder / "writes.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
        )
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        err.print(f"[red]could not write writes.log:[/] {escape(str(e))}")


def today():
    """The date of this run; sync reads it once, at its start."""
    return datetime.date.today()


def say(text):
    err.print(escape(text), highlight=False)


def bing_lookup_values(code, d):
    """({page columns}, None) from a GetUrlInfo answer, or (None, why there is none)."""
    if code != 200:
        return None, skip_reason(code, d)
    try:
        seen, crawled = day(d["DiscoveryDate"]), day(d["LastCrawledDate"])
    except (
        TypeError,
        KeyError,
        AttributeError,
        ValueError,
    ):  # day() raises ValueError for a huge value
        return None, "unexpected answer"
    known = bing_date(seen) is not None
    return {
        "b_known": int(known),
        "b_seen": bing_date(seen),
        "b_crawled": bing_date(crawled) if known else None,
        "b_checked": str(TODAY),
    }, None


def bing_numbers(site, d, traffic_through):
    """The site numbers sync keeps of one Bing site: newest crawl stats row, sitemaps, how far each series runs."""
    c = (d.get("stats") or [None])[-1]
    return {
        "known": True,
        "site": site,
        "crawl": c
        and {
            "date": str(day(c["Date"])),
            "in_index": c.get("InIndex"),
            "crawled": c.get("CrawledPages"),
            "http_4xx": c.get("Code4xx"),
            "http_5xx": c.get("Code5xx"),
        },
        "sitemaps": [
            {
                "url": f["Url"],
                "status": f["Status"],
                "urls": f["UrlCount"],
                "last_crawled": bing_date(day(f["LastCrawled"])),
            }
            for f in d.get("feeds", [])
            if same_site(site, f["Url"])
        ],
        "through": {
            "crawl_stats": str(day(c["Date"])) if c else None,
            "traffic": traffic_through,
        },
        "failed_reports": d.get("failed", []),
    }


def cmd_sync(a):
    global TODAY
    TODAY = today()
    bing_on, google_on = bing_connected(), google_connected()
    n0 = len(FAILS)
    found, bsites = discover()
    dfail = (
        len(FAILS) > n0
    )  # the only failure discover() records is the Search Console host list (Bing dies)
    conn = open_store()
    try:
        return run_sync(a, conn, found, bsites, bing_on, google_on, dfail)
    finally:
        conn.commit()
        conn.close()


# per-host and cross-page rules of the page audit: when the audit of a site was incomplete, sync keeps these
HOST_CODES = {
    "title-duplicate",
    "description-duplicate",
    "canonical-shared",
    "og-image-missing",
    "robots-blocks-api",
    "robots-disallows-api",
    "api-header-missing",
    "api-status",
    "icon-broken",
    "icon-none",
}


def run_sync(a, conn, found, bsites, bing_on, google_on, dfail=False):
    by_host = {s["host"]: s for s in found}
    chosen = store.tracked(conn)
    tracked = chosen or list(by_host)
    if not chosen and not (bing_on and google_on and not dfail):
        # an engine that cannot name its sites now must not make its sites leave the tracked set
        tracked += [h for h in store.last_hosts(conn) if h not in tracked]
    tracked = sorted(tracked)
    if not tracked:
        die(
            "no sites to sync.\nConnect an engine: indexwatch connect bing, or indexwatch connect google\n"
            "Or name a site: indexwatch sites --only HOST\n"
            "To see what is set up: indexwatch doctor"
        )
    names = list(dict.fromkeys(site_host(x) for x in a.sites))
    for h in names:
        if h not in tracked:
            die(f"{h} is not a tracked site (see: indexwatch sites)")
    read_hosts = [h for h in tracked if not names or h in names]

    def base_of(h):
        return by_host[h]["base"] if h in by_host else f"https://{h}/"

    snap, resumed = store.open_snapshot(conn, utc_now())
    if resumed:
        store.keep_hosts(
            conn, snap, tracked
        )  # sites untracked since the run was interrupted
    say(
        f"sync: {'continuing' if resumed else 'starting'} snapshot {snap}, "
        f"{len(read_hosts)} of {len(tracked)} sites to read"
    )
    S, R, failed_sm = (
        {},
        {},
        [],
    )  # site data, run state of the sites read, sitemaps not read

    def carry(host, why):
        if store.carry_site(conn, snap, host, {"why": why}) is None:
            store.put_site(
                conn, snap, host, {"pages": 0, "carried": {"from": None, "why": why}}
            )
            conn.commit()
        S[host] = store.get_site(conn, snap, host)

    # 1. the sitemaps and the page audit; sites that are not read, or not readable, are carried forward
    for host in tracked:
        if host not in read_hosts:
            if store.has_site(conn, snap, host):
                S[host] = store.get_site(conn, snap, host) or {}
            else:
                carry(host, "not named on the command line")
            continue
        base = base_of(host)
        say(f"{host}: reading the sitemaps")
        n0, failed = len(FAILS), []
        got = site_sitemaps(base, failed)
        if failed or len(FAILS) > n0:
            why = "; ".join(redact(x) for x in FAILS[n0:][:2]) or (
                f"sitemap {bare(failed[0])} not read"
            )
            FAILS.append(
                f"{host}: the sitemaps were not read, its pages are carried forward"
            )
            failed_sm += failed or [base]
            carry(host, f"the sitemaps could not be read: {why}")
            continue
        before = store.site_snapshot(conn, host, snap)
        if all(rows is None for _, rows in got) and (
            before and store.pages(conn, before, {host})
        ):  # a site that had pages does not lose them all because its sitemap is gone
            why = "no sitemap found; the previous pages were kept"
            FAILS.append(f"{host}: {why}")
            carry(host, why)
            continue
        urls = {}
        for _, rows in got:
            for loc, lm in rows or []:
                urls.setdefault(loc, lm)
        urls = store.set_pages(
            conn, snap, host, urls
        )  # a URL another host has stays with it
        conn.commit()
        run = R[host] = {
            "base": base,
            "urls": list(urls),
            "count": sum(len(rows or []) for _, rows in got),
            "missing": all(rows is None for _, rows in got),
            "page_f": {},
            "bad": [],
            "extras": new_extras(),
        }
        S[host] = {
            "pages": len(urls),
            "sitemaps": [
                {"url": sm, "urls": len(rows)} for sm, rows in got if rows is not None
            ],
        }
        for n, u in enumerate(urls, 1):
            if n % BATCH == 1:
                say(f"{host}: auditing pages {n}/{len(urls)}")
            if got_page := audit_page(u):
                facts, run["page_f"][u], p = got_page
                store.update_page(conn, snap, u, a_checked=str(TODAY), **facts)
                conn.commit()  # no transaction stays open while the next page is fetched
                if p:
                    note_page(run["extras"], u, p)
            else:
                run["bad"].append(u)
        S[host]["audit"] = {
            "fetched": len(urls) - len(run["bad"]),
            "incomplete": len(run["bad"]),
        }
    read = list(R)

    # 2. Bing: site numbers, findings and traffic
    bhost = {}
    for s in bsites:
        bhost.setdefault(urllib.parse.urlsplit(s).netloc.lower(), s)
    bdata, bfind, tinfo = {}, [], {}
    if bing_on and read:
        say("Bing: reading the site reports")
        lost = [  # in Search Console, not in Bing Webmaster
            by_host[h]["base"]
            for h in read
            if h in by_host and by_host[h]["engines"] == ["google"]
        ]
        bfind = bing_findings(bsites, set(read), bdata, lost)
        mine = [bhost[h] for h in read if h in bhost]
        traffic = bing_page_traffic(TRAFFIC_DAYS, mine, tinfo) if mine else None
        if traffic is not None and not tinfo.get("failed"):
            for h in read:
                for u in R[h]["urls"] if h in bhost else ():
                    t = traffic.get(norm(u), [0, 0])
                    store.update_page(conn, snap, u, b_clicks=t[0], b_impressions=t[1])
            conn.commit()

    # 3. Google: the property of each host, then its sitemaps and traffic, once per property
    gprop, gmaps, ginfo, gfail = {}, {}, {}, {}  # host -> property; the rest by property
    props = []
    if google_on and read:
        say("Google: reading sitemaps and traffic")
        svc = None
        try:
            svc = gsc()
        except (
            Exception,
            Die,
        ) as e:  # the client cannot be built or refreshed: a failure of this run
            dfail = True
            FAILS.append(
                f"Google sites.list: {msg(e)}"
                if isinstance(e, Exception) and transient(e)
                else google_unusable(e)
            )
        if svc is not None:
            try:
                props = gsc_props(svc)
            except Exception as e:
                dfail = True  # the hosts are then treated as the host list failing: nothing changes for them
                FAILS.append(f"Google sites.list: {msg(e)}")
        for h in read:
            if svc is not None and (p := property_of(R[h]["base"], props)):
                gprop[h] = p
        for p in dict.fromkeys(gprop.values()):
            gfail[p], ginfo[p], gmaps[p] = [], {}, None
            try:
                gmaps[p] = gsc_sitemaps(svc, p)
            except Exception as e:
                gfail[p].append("the sitemap list")
                FAILS.append(f"Google sitemaps.list: {msg(e)}")
            try:
                traffic = google_page_traffic(TRAFFIC_DAYS, p, ginfo[p])
                for h in gprop:
                    for u in R[h]["urls"] if gprop[h] == p else ():
                        t = traffic.get(norm(u), [0, 0])
                        store.update_page(
                            conn, snap, u, g_clicks=t[0], g_impressions=t[1]
                        )
                conn.commit()
            except Exception as e:
                ginfo[p].pop("through", None)
                gfail[p].append("the traffic")
                FAILS.append(f"Google searchanalytics.query: {msg(e)}")
    ghosts = list(gprop)

    # 4. Google URL inspection: oldest first, within the daily budget of each property, until Google says its quota is spent
    gnow = {h: {"inspected": 0, "failed": 0, "left": 0} for h in ghosts}
    spent, why_left = (
        set(),
        {},
    )  # properties whose quota is spent; why a property was not finished
    if google_on and ghosts:
        rows = store.pages(conn, snap, set(ghosts))
        used = {} if a.fresh else store.inspected_by_host(conn, str(TODAY))
        host_of = {p["url"]: p["host"] for p in rows}
        tried, first_error, done = set(), [], [0]

        def save(row):
            host, v = host_of[row["url"]], row.get("verdict")
            if v == "SKIPPED":
                spent.add(gprop[host])
                return
            tried.add(row["url"])
            if (
                not v or v == "ERROR"
            ):  # an answer without a verdict is a failed lookup too
                gnow[host]["failed"] += 1
                first_error.append(
                    row.get("coverageState") or ("" if v else "no verdict")
                )
                return
            store.update_page(
                conn,
                snap,
                row["url"],
                g_indexed=int(v == "PASS"),
                g_state=row.get("coverageState"),
                g_crawled=(row.get("lastCrawlTime") or "")[:10] or None,
                g_canonical=row.get("googleCanonical") or None,
                g_link=row.get("link"),
                g_checked=str(TODAY),
            )
            store.replace_url_findings(
                conn, snap, host, bare(row["url"]), google_url_findings([row])
            )  # the values and their findings are one lookup
            conn.commit()  # no transaction stays open while the next URL is inspected
            gnow[host]["inspected"] += 1
            done[0] += 1
            if done[0] % BATCH == 0:
                say(f"Google: inspected {done[0]} pages")

        total = 0
        for p in dict.fromkeys(gprop.values()):
            want = sorted(
                (
                    x
                    for x in rows
                    if gprop[x["host"]] == p and stale(x["g_checked"], a.fresh)
                ),
                key=lambda x: x["g_checked"] or "",
            )
            # what the property used today, whichever host and snapshot it was for
            left_today = CFG["inspect_budget"] - sum(
                n for h, n in used.items() if property_of(base_of(h), props) == p
            )
            batch = want[: max(0, left_today)]
            if batch:
                say(f"Google: inspecting {len(batch)} of {len(want)} pages")
                inspect_urls([x["url"] for x in batch], p, save)
                conn.commit()
            total += len(batch)
            for x in want:
                if x["url"] not in tried:
                    gnow[x["host"]]["left"] += 1
            why_left[p] = (
                "quota spent"
                if p in spent
                else "inspect_budget"
                if len(batch) < len(want)
                else None
            )
        if first_error:
            FAILS.append(
                f"Google URL inspection: {len(first_error)} of {total} failed ({first_error[0]})"
            )

    # 5. Bing URL lookups: oldest first, about one every 3 seconds
    bnow = {h: {"looked_up": 0, "failed": 0, "left": 0} for h in read if h in bhost}
    if bing_on and bnow:
        rows = [
            p
            for p in store.pages(conn, snap, set(bnow))
            if stale(p["b_checked"], a.fresh) and bing_site_of(p["url"], bsites)
        ]
        rows.sort(key=lambda p: p["b_checked"] or "")
        streak, reasons = 0, []
        for n, p in enumerate(rows, 1):
            if (
                streak >= 5
            ):  # the API answers nothing useful: stop, a later run continues
                bnow[p["host"]]["left"] += 1
                continue
            if n % 10 == 1:
                say(
                    f"Bing: looking up pages {n}/{len(rows)} (about {(len(rows) - n) * 3 // 60 + 1} min left)"
                )
            code, d = url_info(bing_site_of(p["url"], bsites), p["url"])
            values, why = bing_lookup_values(code, d)
            if values is None:
                streak += 1
                bnow[p["host"]]["failed"] += 1
                reasons.append(why)
                continue
            streak = 0
            store.update_page(conn, snap, p["url"], **values)
            conn.commit()
            bnow[p["host"]]["looked_up"] += 1
        if reasons:
            FAILS.append(
                f"Bing GetUrlInfo: {len(reasons)} of {len(rows)} lookups failed ({reasons[0]})"
            )

    # 6. the findings and the site rows
    cf = config_findings({h: R[h]["count"] for h in read}.get)
    for host in read:
        run, data = R[host], S[host]
        prev = store.site_snapshot(conn, host, snap)
        old = store.get_findings(conn, prev, host) if prev else []
        by_where = {}
        for x in old:
            by_where.setdefault((x["source"], x["where"]), []).append(x)
        facts = {p["url"]: p for p in store.pages(conn, snap, {host})}
        f = []
        for u in run[
            "urls"
        ]:  # a page whose audit failed keeps its old findings; one that was fetched has its own
            f += (
                run["page_f"][u]
                if u in run["page_f"]
                else by_where.get(("Page", bare(u)), [])
            )
        if (
            run["bad"] and prev
        ):  # an incomplete audit must not rebuild the site's findings from less
            f += [x for x in old if x["source"] == "Page" and x["code"] in HOST_CODES]
        else:
            f += cross_findings(facts) + og_findings(run["extras"])
        if run["urls"] and not (run["bad"] and prev):
            f += host_findings(
                origin(run["base"]),
                list(
                    run["extras"]["icons"].get(
                        urllib.parse.urlsplit(run["base"]).netloc, ()
                    )
                ),
                urllib.parse.urlsplit(run["base"]).netloc in run["extras"]["inline"],
                guess_api=False,
            )
        if run["missing"]:
            f += missing_findings([run["base"]])
        f += [x for x in cf if x["where"] == host]
        errs = []
        if run["bad"]:
            errs.append(f"{len(run['bad'])} pages could not be fetched")
        if host in gnow:
            errs += [f"Google: {x} could not be read" for x in gfail[gprop[host]]]
            if gnow[host]["failed"]:
                errs.append(f"{gnow[host]['failed']} Google inspections failed")
        if host in bhost:
            errs += [
                f"Bing: {m} failed" for m in bdata.get(bhost[host], {}).get("failed", [])
            ]
            if tinfo.get("failed"):
                errs.append("Bing: the traffic could not be read")
            if bnow[host]["failed"]:
                errs.append(f"{bnow[host]['failed']} Bing lookups failed")
        data["errors"] = errs
        data["not_connected"] = [
            n for n, on in (("bing", bing_on), ("google", google_on)) if not on
        ]
        if bing_on:
            site = bhost.get(host)
            data["bing"] = (
                {
                    **bing_numbers(
                        site,
                        bdata.get(site, {}),
                        str(tinfo.get("through") or "") or None,
                    ),
                    **bnow[host],
                }
                if site
                else {"known": False}
            )
            mine = [x for x in bfind if x["where"].split("/")[0].lower() == host]
            f += (
                [x for x in old if x["source"] == "Bing"]
                if site and data["bing"]["failed_reports"]
                else mine
            )
        else:  # not connected: what the last snapshot knew stays, as the page values do
            f += [x for x in old if x["source"] == "Bing"]
        if google_on:
            data["google"] = {"known": host in gnow, "property": gprop.get(host)}
            if host in gnow:
                gp = gprop[host]
                gm = gmaps[gp]
                data["google"].update(
                    gnow[host],
                    stopped=why_left[gp] if gnow[host]["left"] else None,
                    traffic={"days": TRAFFIC_DAYS, "through": ginfo[gp].get("through")},
                    sitemaps=[
                        {
                            "path": m["path"],
                            "errors": int(m.get("errors", 0)),
                            "warnings": int(m.get("warnings", 0)),
                            "pending": bool(m.get("isPending")),
                        }
                        for m in gm or []
                        if urllib.parse.urlsplit(m["path"]).netloc.lower() == host
                    ],
                )
                kept = [x for x in old if x["source"] == "Google"]
                f += (
                    google_sitemap_findings(
                        [
                            m
                            for m in gm
                            if urllib.parse.urlsplit(m["path"]).netloc.lower() == host
                        ]
                    )
                    if gm is not None
                    else [x for x in kept if x["code"].startswith("google-sitemap-")]
                )
        if not google_on or (dfail and host not in gnow):
            f += [  # as for Bing; the findings of single pages are stored with their values
                x
                for x in old
                if x["source"] == "Google" and x["code"].startswith("google-sitemap-")
            ]
        places = {bare(u) for u in run["urls"]}
        f += [
            x
            for x in store.get_findings(conn, snap, host, "Google")
            if not x["code"].startswith("google-sitemap-") and x["where"] in places
        ]
        if dfail and host not in gnow:
            errs.append("Google: the host list could not be read")
        store.replace_findings(conn, snap, host, f)
        store.put_site(conn, snap, host, data)
        conn.commit()
    store.replace_findings(
        conn,
        snap,
        "",
        list_findings(
            CFG["url_list"], [p["url"] for p in store.pages(conn, snap)], failed_sm
        ),
    )
    store.finish_snapshot(conn, snap, utc_now())
    done = [x for x in store.snapshots(conn) if x["finished"]]
    me = next(x for x in done if x["id"] == snap)
    before = next((x for x in done if x["id"] < snap), None)
    changes = changes_doc(conn, before, me)

    skipped = []
    for h in tracked:
        c = S[h].get("carried")
        if c:
            skipped.append(
                {"host": h, "what": "the whole site, carried forward", "why": c["why"]}
            )
        g = S[h].get("google") or {}
        if g.get("left"):
            skipped.append(
                {
                    "host": h,
                    "what": f"{g['left']} Google inspections",
                    "why": g["stopped"],
                }
            )
        b = S[h].get("bing") or {}
        if b.get("left"):
            skipped.append(
                {
                    "host": h,
                    "what": f"{b['left']} Bing lookups",
                    "why": "lookups kept failing",
                }
            )
    d = {
        "snapshot": snap,
        "resumed": resumed,
        "database": str(Path(CFG["data_dir"]) / "history.db"),
        "sites": [{"host": h, **S[h]} for h in tracked],
        "skipped": skipped,
        "changes": changes,
    }
    return finish(a, d, show_sync, 1 if changes["worse"] else 0)


def show_sync(d):
    for s in d["sites"]:
        c = s.get("carried")
        if c:
            out.print(
                f"[bold]{escape(s['host'])}[/]: {s.get('pages', 0)} pages carried forward "
                + (f"from snapshot {c['from']}" if c["from"] else "(nothing to carry)")
                + f": {escape(c['why'])}"
            )
            continue
        bits = [f"{s.get('pages', 0)} pages"]
        if "audit" in s:
            bits.append(f"audited {s['audit']['fetched']}")
            if s["audit"]["incomplete"]:
                bits.append(f"[red]{s['audit']['incomplete']} not fetched[/]")
        g, b = s.get("google"), s.get("bing")
        if g and g["known"]:
            bits.append(
                f"Google inspected {g['inspected']}"
                + (f", {g['left']} left ({g['stopped']})" if g["left"] else "")
                + (f", [red]{g['failed']} failed[/]" if g["failed"] else "")
            )
        if b and b["known"]:
            bits.append(
                f"Bing looked up {b['looked_up']}"
                + (f", {b['left']} left" if b["left"] else "")
                + (f", [red]{b['failed']} failed[/]" if b["failed"] else "")
            )
        if g is not None and not g["known"]:
            bits.append("not in Search Console")
        if b is not None and not b["known"]:
            bits.append("not known to Bing")
        bits += [f"{n} not connected" for n in s.get("not_connected", [])]
        out.print(f"[bold]{escape(s['host'])}[/]: {', '.join(bits)}")
    for n in sorted({n for s in d["sites"] for n in s.get("not_connected", [])}):
        out.print(
            f"[dim]{n.capitalize()} is not connected: run indexwatch connect {n}[/]"
        )
    out.print(
        f"\nsnapshot {d['snapshot']} {'continued and ' if d['resumed'] else ''}finished; data in {escape(d['database'])}\n"
    )
    show_changes(d["changes"])


# ---------------------------------------------------------------- changes, status, issues (read the history)
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# the kinds of change, worst news first: key, label, colour
KINDS = (
    ("google_lost", "Google lost", "red"),
    ("bing_lost", "Bing lost", "red"),
    ("status_changed", "status", "yellow"),
    ("pages_removed", "removed", "red"),
    ("findings_appeared", "new finding", "red"),
    ("google_state_changed", "Google state", "yellow"),
    ("title_changed", "title", "yellow"),
    ("canonical_changed", "canonical", "yellow"),
    ("pages_added", "added", "green"),
    ("google_gained", "Google gained", "green"),
    ("bing_gained", "Bing gained", "green"),
    ("findings_resolved", "resolved", "green"),
)
TRAFFIC = (  # engine, measure, page column
    ("google", "impressions", "g_impressions"),
    ("google", "clicks", "g_clicks"),
    ("bing", "impressions", "b_impressions"),
    ("bing", "clicks", "b_clicks"),
)
NO_SNAPSHOT = (
    "no snapshot yet. Run: indexwatch sync\n"
    "Nothing connected yet? indexwatch doctor says what to do (indexwatch check SITE needs no account)"
)


def moved(o, n, col):
    """A value changed only when both rows have it. The page audit columns are the exception: no value
    (no canonical tag) is a real answer there, so they are compared whenever both snapshots audited the page."""
    if col in AUDIT_COLUMNS:
        return bool(o["a_checked"] and n["a_checked"]) and o[col] != n[col]
    return o[col] is not None and n[col] is not None and o[col] != n[col]


AUDIT_COLUMNS = ("status", "title", "canonical")


def diff_pages(old, new):
    """The page changes between two {url: row} dicts. A value changed only when both sides have it."""
    d = {k: [] for k, _, _ in KINDS}
    for url in sorted(old.keys() - new.keys()):
        d["pages_removed"].append({"url": url})
    for url, n in new.items():
        o = old.get(url)
        if o is None:
            d["pages_added"].append(
                {
                    "url": url,
                    "google_indexed": n["g_indexed"],
                    "google_state": n["g_state"],
                    "bing_known": n["b_known"],
                }
            )
            continue

        if moved(o, n, "g_indexed"):
            d["google_gained" if n["g_indexed"] else "google_lost"].append(
                {"url": url, "state": n["g_state"]}
            )
        elif moved(o, n, "g_state"):
            d["google_state_changed"].append(
                {"url": url, "old": o["g_state"], "new": n["g_state"]}
            )
        if moved(o, n, "b_known"):
            d["bing_gained" if n["b_known"] else "bing_lost"].append({"url": url})
        for col, kind in (
            ("status", "status_changed"),
            ("title", "title_changed"),
            ("canonical", "canonical_changed"),
        ):
            if moved(o, n, col):
                d[kind].append({"url": url, "old": o[col], "new": n[col]})
    return d


def diff_findings(old, new):
    """Findings that appeared and that went away, matched by code and place, never by text."""

    def keyed(fs):
        found = {}
        for x in fs:
            found.setdefault((x["code"], x["where"], x["severity"]), []).append(
                {k: x[k] for k in ("code", "severity", "where", "finding")}
            )
        return found

    o, n = keyed(old), keyed(new)
    appeared, resolved = [], []
    for k in sorted(o.keys() | n.keys()):
        before, after = o.get(k, []), n.get(k, [])
        appeared += after[len(before) :]
        resolved += before[len(after) :]
    return {"findings_appeared": appeared, "findings_resolved": resolved}


def traffic_totals(old, new):
    """{engine: {measure: {old, new, diff}}}: the sum over a site's pages; None when a side has no numbers."""

    def total(rows, col):
        v = [r[col] for r in rows if r[col] is not None]
        return sum(v) if v else None

    t = {"google": {}, "bing": {}}
    for engine, measure, col in TRAFFIC:
        a, b = total(old, col), total(new, col)
        t[engine][measure] = {
            "old": a,
            "new": b,
            "diff": None if a is None or b is None else b - a,
        }
    return t


def is_worse(site):
    """Something got worse: indexed or known lost, a page that answered 200 does not any more, a new error or warning."""
    return bool(
        site["google_lost"]
        or site["bing_lost"]
        or any(e["old"] == 200 for e in site["status_changed"])
        or any(f["severity"] in ("error", "warning") for f in site["findings_appeared"])
    )


def changes_doc(conn, old, new, note=None):
    """Plain data: what changed between two finished snapshots (dicts with id and finished). old is None when
    there is nothing to compare with, new is None when there is no snapshot at all."""

    def ref(s):
        return s and {"id": s["id"], "finished": s["finished"]}

    d = {
        "from": ref(old),
        "to": ref(new),
        "days": None,
        "note": note,
        "sites": [],
        "new_sites": [],
        "gone_sites": [],
        "counts": {"total": 0, "sites": 0, **{k: 0 for k, _, _ in KINDS}},
        "worse": False,
    }
    if not (old and new):
        return d
    d["days"] = (
        datetime.date.fromisoformat(new["finished"][:10])
        - datetime.date.fromisoformat(old["finished"][:10])
    ).days
    before, after = store.sites(conn, old["id"]), store.sites(conn, new["id"])
    d["new_sites"] = sorted(after.keys() - before.keys())
    d["gone_sites"] = sorted(before.keys() - after.keys())
    for host in sorted(before.keys() & after.keys()) + [""]:  # "" = findings of no site
        o = {p["url"]: p for p in store.pages(conn, old["id"], {host})}
        n = {p["url"]: p for p in store.pages(conn, new["id"], {host})}
        site = {
            "host": host,
            **diff_pages(o, n),
            **diff_findings(
                store.get_findings(conn, old["id"], host),
                store.get_findings(conn, new["id"], host),
            ),
            "traffic": traffic_totals(list(o.values()), list(n.values())),
        }
        site["count"] = sum(len(site[k]) for k, _, _ in KINDS)
        if host and not site["count"] and not (o or n):
            continue
        d["sites"].append(site)
        d["counts"]["total"] += site["count"]
        d["counts"]["sites"] += bool(site["count"])
        for k, _, _ in KINDS:
            d["counts"][k] += len(site[k])
        d["worse"] = d["worse"] or is_worse(site)
    return d


def clip(text, n=40):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def change_text(kind, e):
    """The part of a change line after the label."""
    if kind.startswith("findings_"):
        return f"{e['severity']} {escape(e['code'])}  {escape(e['where'])}"
    text = short(e["url"])
    if kind in ("google_lost", "google_gained"):
        text += f"  ({escape(str(e['state']))})"
    elif kind == "pages_added":
        g = {1: "indexed", 0: f"not indexed ({e['google_state']})"}.get(
            e["google_indexed"], "not checked"
        )
        b = {1: "known", 0: "unknown"}.get(e["bing_known"], "not checked")
        text += f"  Google {escape(g)}, Bing {b}"
    elif "old" in e:
        a, b = (
            clip(bare(v) if kind == "canonical_changed" else v)
            for v in (e["old"], e["new"])
        )
        text += f"  {escape(a)} -> {escape(b)}"
    return text


def traffic_text(t):
    parts = []
    for engine in ("google", "bing"):
        bits = [
            f"{m} {v['old']} -> {v['new']} ({v['diff']:+d})"
            if v["diff"]
            else f"{m} {v['new']} (same)"
            for m, v in t[engine].items()
            if v["diff"] is not None
        ]
        if bits:
            parts.append(f"{engine.capitalize()} {', '.join(bits)}")
    return "; ".join(parts)


def traffic_differs(t):
    """At least one traffic number differs between the two snapshots."""
    return any(v["diff"] for engine in t.values() for v in engine.values())


def show_changes(d):
    if d["to"] is None:
        out.print(NO_SNAPSHOT)
        return
    if d["from"] is None:
        out.print(
            f"only one snapshot so far (finished {d['to']['finished'][:16].replace('T', ' ')} UTC): "
            "nothing to compare with yet. Run indexwatch sync again in a day or two."
        )
        return
    if d["note"]:
        out.print(f"[dim]{escape(d['note'])}[/]")
    when = [x["finished"][:16].replace("T", " ") for x in (d["from"], d["to"])]
    c = d["counts"]
    apart = (
        f"{d['days']} day{'s' if d['days'] != 1 else ''} apart"
        if d["days"]
        else "the same day"
    )
    head = f"changes from {when[0]} to {when[1]} UTC ({apart})"
    if not c["total"]:
        out.print(
            f"{head}: "
            + (
                "no page or finding changes, only traffic"
                if any(traffic_differs(s["traffic"]) for s in d["sites"])
                else "nothing changed"
            )
        )
    else:
        out.print(
            f"{head}: {c['total']} change{'s' if c['total'] != 1 else ''} "
            f"on {c['sites']} site{'s' if c['sites'] != 1 else ''}"
        )
    for s in d["sites"]:
        moved_traffic = traffic_differs(s["traffic"])
        if not s["count"] and not moved_traffic:
            continue
        out.print(f"\n[bold]{escape(s['host'] or '(not tied to a site)')}[/]")
        for kind, label, color in KINDS:
            for e in s[kind]:
                out.print(f"  [{color}]{label:<13}[/] {change_text(kind, e)}")
        if moved_traffic:
            out.print(f"  [dim]{'traffic':<13} {escape(traffic_text(s['traffic']))}[/]")
    for what, hosts in (
        ("sites new in the later snapshot", d["new_sites"]),
        ("sites no longer in the later snapshot", d["gone_sites"]),
    ):
        if hosts:
            out.print(f"[dim]{what}, not compared: {escape(', '.join(hosts))}[/]")


def since_cutoff(text, newest):
    """The newest `finished` stamp a snapshot may have to match --since: N days before `newest`, or the end of a date."""
    try:
        if text.isascii() and text.isdigit():
            return (
                datetime.datetime.strptime(newest["finished"], STAMP)
                - datetime.timedelta(days=int(text))
            ).strftime(STAMP)
        return datetime.date.fromisoformat(text).isoformat() + "T23:59:59Z"
    except (ValueError, OverflowError):
        die("--since takes a number of days or a date such as 2026-11-01")


def cmd_changes(a):
    if a.since is not None:
        since_cutoff(
            a.since, {"finished": utc_now()}
        )  # a bad --since is a usage error whatever the history holds
    conn = open_store_ro()
    try:
        done = [x for x in store.snapshots(conn) if x["finished"]]
        old = note = None
        if len(done) > 1:
            older = done[1:]
            if a.since is None:
                old = older[0]
            else:
                cutoff = since_cutoff(a.since, done[0])
                old = next((x for x in older if x["finished"] <= cutoff), None)
                if old is None:
                    old = older[-1]
                    note = (
                        f"no snapshot is as old as {a.since}: compared with the oldest one, "
                        f"snapshot {old['id']}"
                    )
        d = changes_doc(conn, old, done[0] if done else None, note)
    finally:
        conn.close()
    return finish(a, d, show_changes, 1 if d["worse"] else 0)


def latest_snapshot(conn):
    """(the latest finished snapshot or None, the id of a newer unfinished one or None)."""
    snaps = store.snapshots(conn)
    done = next((x for x in snaps if x["finished"]), None)
    newer = snaps[0] if snaps and not snaps[0]["finished"] else None
    return done, newer and newer["id"]


def ago(stamp):
    secs = (
        datetime.datetime.now(datetime.UTC)
        - datetime.datetime.strptime(stamp, STAMP).replace(tzinfo=datetime.UTC)
    ).total_seconds()
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if secs >= size:
            n = int(secs // size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def status_row(host, pages, findings):
    def known(col):
        v = [p[col] for p in pages if p[col] is not None]
        return {"yes": sum(v), "asked": len(v)}

    def total(col):
        v = [p[col] for p in pages if p[col] is not None]
        return sum(v) if v else None

    g, b = known("g_indexed"), known("b_known")
    return {
        "host": host,
        "pages": len(pages),
        "google_indexed": g["yes"],
        "google_looked_up": g["asked"],
        "bing_known": b["yes"],
        "bing_looked_up": b["asked"],
        **{f"{e}_{m}": total(col) for e, m, col in TRAFFIC},
        "findings": {
            s: sum(x["severity"] == s for x in findings)
            for s in ("error", "warning", "info")
        },
    }


def status_doc(conn, snap, newer):
    """Plain data for `status`: the latest finished snapshot, one row per site and a total."""
    sites = store.sites(conn, snap["id"])
    pages = store.pages(conn, snap["id"])
    finds = {h: store.get_findings(conn, snap["id"], h) for h in [*sites, ""]}
    rows = [status_row(h, [p for p in pages if p["host"] == h], finds[h]) for h in sites]
    return {
        "snapshot": {k: snap[k] for k in ("id", "started", "finished")},
        "unfinished": newer,
        "through": {
            "google": through(sites, "google", "traffic", "through"),
            "bing": through(sites, "bing", "through", "traffic"),
        },
        "not_connected": sorted(
            {n for s in sites.values() for n in s.get("not_connected", [])}
        ),
        "sites": rows,
        "total": status_row("total", pages, [x for h in sites for x in finds[h]]),
        "general_findings": len(finds[""]),
        "google_not_indexed": [
            {"url": p["url"], "state": p["g_state"]}
            for p in pages
            if p["g_indexed"] == 0
        ],
        "bing_unknown": [{"url": p["url"]} for p in pages if p["b_known"] == 0],
    }


def through(sites, *path):
    """The newest date the site data gives at `path` (how far an engine's data runs), or None."""
    found = []
    for data in sites.values():
        for k in path:
            data = data.get(k) if isinstance(data, dict) else None
        if data:
            found.append(data)
    return max(found, default=None)


def show_status(d):
    if d["snapshot"] is None:
        out.print(NO_SNAPSHOT)
        return
    if d["unfinished"]:
        out.print(
            f"[yellow]snapshot {d['unfinished']} was interrupted; showing the latest finished one. "
            "Run indexwatch sync to continue.[/]"
        )
    s, t = d["snapshot"], d["through"]
    out.print(
        f"snapshot {s['id']} taken {s['finished'][:16].replace('T', ' ')} UTC ({ago(s['finished'])}); "
        f"Google traffic to {t['google'] or '-'}, Bing traffic to {t['bing'] or '-'}"
        + "".join(
            f"; [red]{n.capitalize()} not connected[/]" for n in d["not_connected"]
        )
    )
    for n in d["not_connected"]:
        out.print(f"[dim]{n.capitalize()}: run indexwatch connect {n}[/]")
    tb = table(
        "site",
        "pages",
        "Google indexed",
        "Bing known",
        "Google impr",
        "Google clicks",
        "Bing impr",
        "Bing clicks",
        "err",
        "warn",
        "info",
        right=(
            "pages",
            "Google impr",
            "Google clicks",
            "Bing impr",
            "Bing clicks",
            "err",
            "warn",
            "info",
        ),
    )

    def cell(r, e):
        n, asked = (
            r[f"{e}_{'indexed' if e == 'google' else 'known'}"],
            r[f"{e}_looked_up"],
        )
        return frac(n, asked, r["pages"] - asked) if asked else "-"

    for r in [*d["sites"], d["total"]]:
        f = r["findings"]
        num = {
            k: "-" if r[k] is None else str(r[k])
            for k in (f"{e}_{m}" for e, m, _ in TRAFFIC)
        }
        tb.add_row(
            escape(r["host"]) if r is not d["total"] else "[bold]total[/]",
            str(r["pages"]),
            cell(r, "google"),
            cell(r, "bing"),
            num["google_impressions"],
            num["google_clicks"],
            num["bing_impressions"],
            num["bing_clicks"],
            f"[red]{f['error']}[/]" if f["error"] else "0",
            f"[yellow]{f['warning']}[/]" if f["warning"] else "0",
            str(f["info"]),
        )
    out.print(tb)
    if d["general_findings"]:
        out.print(
            f"[dim]{d['general_findings']} more findings belong to no site: indexwatch issues[/]"
        )
    for title, rows, key in (
        ("not indexed in Google", d["google_not_indexed"], "state"),
        ("unknown to Bing", d["bing_unknown"], None),
    ):
        if rows:
            out.print(f"\n{title} ({len(rows)}):")
            for r in rows[:9] if len(rows) > 10 else rows:
                out.print(
                    f"  {short(r['url'])}"
                    + (f"  [dim]{escape(str(r[key]))}[/]" if key else "")
                )
            if len(rows) > 10:
                out.print(f"  and {len(rows) - 9} more")


def cmd_status(a):
    conn = open_store_ro()
    try:
        snap, newer = latest_snapshot(conn)
        d = status_doc(conn, snap, newer) if snap else {"snapshot": None}
    finally:
        conn.close()
    return finish(a, d, show_status)


def cmd_issues(a):
    conn = open_store_ro()
    try:
        snap, _ = latest_snapshot(conn)
        sites = store.sites(conn, snap["id"]) if snap else {}
        host = site_host(a.site) if a.site else None
        if snap and host is not None and host not in sites:
            die(
                f"{host} is not in snapshot {snap['id']} (sites: {', '.join(sites) or 'none'})"
            )
        findings = store.get_findings(conn, snap["id"], host) if snap else []
    finally:
        conn.close()
    names = {
        n
        for h, s in sites.items()
        if host in (None, h)
        for n in s.get("not_connected", [])
    }
    d = {
        "snapshot": snap and {k: snap[k] for k in ("id", "started", "finished")},
        **findings_doc(findings + not_connected_findings(names)),
    }

    def render(d):
        if d["snapshot"] is None:
            out.print(NO_SNAPSHOT)
            return
        out.print(
            f"[dim]findings of snapshot {d['snapshot']['id']}, finished {d['snapshot']['finished'][:16].replace('T', ' ')} UTC[/]"
        )
        show_findings(d)

    return finish(a, d, render, 1 if d["counts"]["error"] else 0)


def has_terminal():
    return sys.stdout.isatty() and sys.stdin.isatty()


def cmd_ui(a):
    """The terminal UI; with no snapshot, how to start; with no terminal, an error."""
    return cmd_home(a, ui=True)


def cmd_home(a, ui=False):
    """`indexwatch` with no arguments: the UI on a terminal, else the status when there is a snapshot,
    else how to start."""
    conn = open_store_ro()
    try:
        have = latest_snapshot(conn)[0]
    finally:
        conn.close()
    if have and ui and not has_terminal():
        die("indexwatch ui needs a terminal; indexwatch status prints the same numbers")
    if have and (ui or has_terminal() and not getattr(a, "json", False)):
        from indexwatch import tui  # textual is imported only here

        return tui.run()
    if have:
        a.cmd = "status"
        return cmd_status(a)

    def render(d):
        out.print(
            "indexwatch has no snapshot yet. Four steps:\n\n"
            "1. Check a site (no account needed):\n"
            "     indexwatch check example.com\n\n"
            "2. Connect an engine (one is enough, the other can follow):\n"
            "     indexwatch connect bing      a few minutes\n"
            "     indexwatch connect google    15 to 25 minutes, needs a Google Cloud project\n\n"
            "3. See what is set up and what to do next:\n"
            "     indexwatch doctor\n\n"
            "4. Take the first snapshot, and again every day or two:\n"
            "     indexwatch sync\n\n"
            "For scripts: BING_API_KEY and GOOGLE_APPLICATION_CREDENTIALS in the environment\n"
            "work too (see indexwatch --help).\n",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )

    a.cmd = "status"
    return finish(a, {"snapshot": None}, render)


def cmd_connect_bing(a):
    from indexwatch import connect

    return connect.cmd_connect_bing(a)


def cmd_connect_google(a):
    from indexwatch import connect

    return connect.cmd_connect_google(a)


def cmd_doctor(a):
    from indexwatch import connect

    return connect.cmd_doctor(a)


# ---------------------------------------------------------------- traffic
def bing_page_traffic(days, sites=None, info=None):
    """{page: [clicks, impressions]} over the last `days`, from every site (a parent site rolls up its subdomains: dedupe by page+day).
    info, when given, gets "through" (the newest date in the series) and "failed" (a site's call failed)."""
    seen = {}
    for site in bing_sites() if sites is None else sites:
        rows, ok = bing_ok("GetPageStats", siteUrl=site)
        if not ok and info is not None:
            info["failed"] = True
        for r in rows:
            k = (norm(r["Query"]), r["Date"])
            if k not in seen or r["Impressions"] > seen[k]["Impressions"]:
                seen[k] = r
    if info is not None:
        info["through"] = max((day(r["Date"]) for r in seen.values()), default=None)
    res = {}
    for (page, _), r in seen.items():
        if (TODAY - day(r["Date"])).days < days:
            t = res.setdefault(page, [0, 0])
            t[0] += r["Clicks"]
            t[1] += r["Impressions"]
    return res


def google_page_traffic(days, site, info=None):
    """{page: [clicks, impressions, position]} over the last `days`, final data only. info, when given, gets
    "through": the last date with final data, from one more query by date."""
    end = TODAY - datetime.timedelta(days=2)
    body = {
        "startDate": str(end - datetime.timedelta(days=days)),
        "endDate": str(end),
        "dimensions": ["page"],
        "rowLimit": 2000 if info is None else 25000,
        "dataState": "final",
    }
    svc = gsc()
    rows = ex(svc.searchanalytics().query(siteUrl=site, body=body)).get("rows", [])
    if info is not None:
        dates = ex(
            svc.searchanalytics().query(
                siteUrl=site, body={**body, "dimensions": ["date"], "rowLimit": 1000}
            )
        ).get("rows", [])
        info["through"] = max((r["keys"][0] for r in dates), default=None)
    return {
        norm(r["keys"][0]): [r["clicks"], r["impressions"], r["position"]] for r in rows
    }


# ---------------------------------------------------------------- CLI
class Parser(argparse.ArgumentParser):
    def error(self, message) -> NoReturn:
        """A usage error; with --json on the command line the JSON error document goes to stdout too."""
        print(f"{self.prog}: error: {redact(message)}", file=sys.stderr)
        if "--json" in sys.argv[1:]:
            name = self.prog.split(" ", 1)[1] if " " in self.prog else ""
            print(
                json.dumps(
                    {"command": name, "errors": [redact(message)], "exit": 2}, indent=1
                )
            )
        sys.exit(2)


def main():
    for stream in (
        sys.stdout,
        sys.stderr,
    ):  # a console that cannot encode a character gets "?" instead of a crash
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print one JSON document on stdout instead of tables",
    )
    p = Parser(
        prog="indexwatch",
        description=__doc__,
        epilog=EPILOG,
        formatter_class=RawDescriptionRichHelpFormatter,
        parents=[common],
    )
    p.add_argument("--version", action="version", version=f"indexwatch {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="command")

    def add(parent, name, fn, help_, **kw):
        s = parent.add_parser(
            name,
            help=help_.split("\n")[0],
            description=help_,
            formatter_class=RawDescriptionRichHelpFormatter,
            parents=[common],
            **kw,
        )
        s.set_defaults(fn=fn)
        return s

    s = add(
        sub,
        "check",
        cmd_check,
        "check a site's pages and sitemap: no account, no config needed (reads)\n"
        "A site is example.com, https://example.com or http://localhost:8000; with a path (https://example.com/blog/post) only that page is checked.",
    )
    s.add_argument("sites", nargs="+", metavar="SITE")
    s.add_argument(
        "--limit",
        type=int,
        default=200,
        help="check the first N sitemap URLs of a site, 0 = all (default %(default)s)",
    )
    c = add(
        sub,
        "connect",
        None,
        "store and check the credentials of an engine (writes only the tool's own files)",
    ).add_subparsers(dest="sub", metavar="engine", required=True)
    s = add(
        c,
        "bing",
        cmd_connect_bing,
        "store and check a Bing Webmaster API key (a few minutes)\n"
        "Prints the steps, asks for the key (hidden), checks it by listing your sites, then stores it in the env file.",
    )
    s.add_argument(
        "--key-stdin",
        action="store_true",
        help="read the key from stdin instead of asking",
    )
    s.add_argument(
        "--replace",
        action="store_true",
        help="store a new key even when the one in use works",
    )
    s = add(
        c,
        "google",
        cmd_connect_google,
        "store and check Google Search Console access (a service account takes 15 to 25 minutes, once)\n"
        "Default: a service account key file. With --oauth: a browser login with your own OAuth client.",
    )
    s.add_argument(
        "--key-file", metavar="PATH", help="the service account key (else you are asked)"
    )
    s.add_argument(
        "--oauth",
        metavar="CLIENT_SECRETS",
        help="log in with a browser, using your OAuth client file (type Desktop app)",
    )
    s.add_argument(
        "--write",
        action="store_true",
        help="with --oauth: also allow writing (indexwatch submit --apply); default is read only",
    )
    add(
        sub,
        "doctor",
        cmd_doctor,
        "what is set up, what is missing, and the next step (reads; a few API calls)\n"
        "Exit 0 when an engine works or nothing is set up yet, 1 when something set up does not work, 3 when the network failed.",
    )
    s = add(
        sub,
        "sync",
        cmd_sync,
        "take a snapshot of the tracked sites into the history database (reads; writes only its own files)\n"
        "Reads the sitemaps, audits every page, and asks the connected engines about the pages not checked in "
        "the last max_age_days. An interrupted run continues where it stopped. Exit 3 when something failed.",
    )
    s.add_argument(
        "sites",
        nargs="*",
        metavar="SITE",
        help="read only these sites; the other tracked sites are carried forward unchanged",
    )
    s.add_argument(
        "--fresh",
        action="store_true",
        help="ask the engines about every page again, whatever the checked dates say",
    )
    s = add(
        sub,
        "changes",
        cmd_changes,
        "what changed between two snapshots: pages, Google and Bing state, HTTP status, titles, findings, traffic (reads the history)\n"
        "Compares the latest snapshot with the one before it. Exit 1 when something got worse: a page lost in Google or Bing, "
        "a page that no longer answers 200, a new error or warning finding.",
    )
    s.add_argument(
        "--since",
        metavar="N|DATE",
        help="compare with the newest snapshot at least N days older than the latest, or finished on or before DATE (YYYY-MM-DD); "
        "the oldest one when none is that old",
    )
    add(
        sub,
        "status",
        cmd_status,
        "one screen from the latest snapshot: pages, indexed in Google, known to Bing, traffic, findings (reads the history, no network)",
    )
    s = add(
        sub,
        "issues",
        cmd_issues,
        "the findings stored with the latest snapshot, each with a suggested action (reads the history, no network)",
    )
    s.add_argument("--site", metavar="HOST", help="only this site's findings")
    add(
        sub,
        "ui",
        cmd_ui,
        "the terminal UI on the stored snapshots: sites, pages, changes, issues (reads the history, no network)\n"
        "Enter opens, Esc goes back, / filters, : switches view, ? shows the keys, r starts a sync.",
    )
    s = add(
        sub,
        "sites",
        cmd_sites,
        "show the sites each engine and the config know, and choose the tracked ones\n"
        "With no choice made every site is tracked. A host no engine knows may be tracked too: it gets the page audit only.",
    )
    g = s.add_mutually_exclusive_group()
    g.add_argument(
        "--only",
        nargs="+",
        metavar="HOST",
        help="track only these hosts (stored in the history database)",
    )
    g.add_argument(
        "--all", action="store_true", help="clear the choice: track every site"
    )
    s = add(
        sub,
        "submit",
        cmd_submit,
        "resubmit sitemaps to Bing and Google: only stale or pending ones, or all with --force (writes with --apply)",
    )
    s.add_argument(
        "--apply", action="store_true", help="actually submit (default is a dry run)"
    )
    s.add_argument("--force", action="store_true", help="resubmit every sitemap")
    s.add_argument(
        "--stale-days",
        type=int,
        default=30,
        help="a sitemap not read for N days counts as stale (default %(default)s)",
    )
    s.add_argument("--bing-only", action="store_true", help="Bing only")
    s.add_argument("--google-only", action="store_true", help="Google only")
    lst = add(
        sub, "list", None, "the Bing URL list (url_list of the config)"
    ).add_subparsers(dest="sub", metavar="action", required=True)
    s = add(
        lst,
        "sync",
        cmd_list_sync,
        "compare the list with the sitemaps: URLs to add, lines to drop, stale lines (writes with --apply)\n"
        "Exit 1 on a dry run with changes, 3 when a sitemap could not be fetched. --apply keeps a <list>.bak and replaces the file atomically.",
    )
    s.add_argument(
        "--apply", action="store_true", help="write the list (default is a dry run)"
    )
    s.add_argument("--list", help="URL list (default: url_list of the config)")

    b = add(
        sub,
        "bing",
        None,
        "Bing Webmaster API (needs a key: indexwatch connect bing)",
    ).add_subparsers(dest="sub", metavar="action", required=True)
    s = add(
        b,
        "status",
        cmd_bing_status,
        "per-site index size, crawl, traffic, sitemaps (reads)",
    )
    s.add_argument(
        "--urls",
        action="store_true",
        help="also check each URL in --list with GetUrlInfo (slow: Bing throttles, 15+ min)",
    )
    s.add_argument("--list", help="URL list (default: url_list of the config)")
    s = add(
        b,
        "submit",
        cmd_bing_submit,
        "plan, and with --apply do, sitemap and URL submissions (writes with --apply)",
    )
    s.add_argument(
        "--apply", action="store_true", help="actually submit (default is a dry run)"
    )
    s.add_argument(
        "--urls",
        action="store_true",
        help="also plan URL submissions: unknown, changed or stale URLs, within the daily quota (slow)",
    )
    s.add_argument(
        "--force",
        action="store_true",
        help="resubmit every sitemap, crawled recently or not",
    )
    s.add_argument(
        "--stale-days",
        type=int,
        default=30,
        help="resubmit a sitemap or URL not crawled for N days (default %(default)s)",
    )
    s.add_argument(
        "--reserve",
        type=int,
        default=5,
        help="keep N URL submissions of the daily quota unused (default %(default)s)",
    )

    g = add(
        sub,
        "google",
        None,
        "Google Search Console API (needs credentials: indexwatch connect google; read-only)",
    ).add_subparsers(dest="sub", metavar="action", required=True)
    s = add(
        g,
        "perf",
        cmd_google_perf,
        "Search Console sitemaps, clicks and impressions, top pages and queries (reads)",
    )
    s.add_argument(
        "--days",
        type=int,
        default=28,
        help="window for the top lists (default %(default)s)",
    )
    s.add_argument(
        "--top", type=int, default=10, help="rows in the top lists (default %(default)s)"
    )
    s.add_argument(
        "--site",
        metavar="HOST",
        help="read the Search Console property of this host (needed when the account has several)",
    )

    a = p.parse_args()
    if a.cmd is None:
        a.fn = cmd_home
    urllib.request.install_opener(urllib.request.build_opener(WebRedirects))
    text = None
    try:
        load_config()
        code = a.fn(a) or 0
    except KeyboardInterrupt:
        code, text = 130, "interrupted"
    except Die as e:  # the message is already on stderr
        code, text = e.code, e.text
    except Exception as e:  # anything else becomes one redacted line
        if os.environ.get("INDEXWATCH_DEBUG"):
            raise
        text = (
            "another indexwatch is writing the history database; try again when it has finished"
            if isinstance(e, sqlite3.OperationalError) and "locked" in str(e)
            else msg(e, 300)
        )
        print(text, file=sys.stderr)
        code = 3
    if text is not None and getattr(
        a, "json", False
    ):  # --json promises one document on stdout, also when the run died
        name = " ".join(x for x in (a.cmd, getattr(a, "sub", None)) if x)
        print(
            json.dumps(
                {"command": name, "errors": [redact(text)], "exit": code}, indent=1
            )
        )
    sys.exit(code)


if __name__ == "__main__":
    main()
