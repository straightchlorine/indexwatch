"""The output contract: what reaches stdout and stderr, the exit codes, the finding codes, and keeping secrets out of all of it."""

import contextlib
import io
import json
import os
import re
import sys

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.theme import Theme

from indexwatch import urltools

FAILS: list[
    str
] = []  # API or network failures that survived the retries; any entry makes the exit code 3


KEY = ""  # the Bing key once loaded, so redact() can hide it


WIDTH = (
    None if sys.stdout.isatty() else 150
)  # pipes get a readable width, terminals their own


# The one palette. Markup in the code names these styles, never a colour. Rich's own style names are not used here.
STYLE = {
    "error": "red",  # the severity of a finding
    "warning": "yellow",
    "info": "blue",
    "good": "green",  # a state: indexed, known, submitted
    "bad": "red",  # lost, failed
    "unsure": "yellow",  # partial, pending, stale
    "muted": "dim",  # notes
    "head": "bold cyan",  # table headers
    "strong": "bold",  # names
    "google": "magenta",  # the engine a line or a source cell is about
    "bing": "cyan",
    "apply": "bold green",  # the APPLY and DRY RUN banners
    "dry": "bold yellow",
}
THEME = Theme(STYLE)


def console(**kw):
    """A Console with the palette that prints no styles at all (no bold or dim either) when NO_COLOR is set."""
    return Console(
        highlight=False,
        color_system=None if os.environ.get("NO_COLOR") else "auto",
        theme=THEME,
        **kw,
    )


out = console(width=WIDTH)
err = console(
    stderr=True, soft_wrap=True
)  # log and failure lines never wrap, also when redirected


def progress(text):
    """One progress or log line on stderr, as it is: no markup, no highlighting."""
    err.print(escape(text), highlight=False)


class Die(SystemExit):
    """die() raises this: main() turns it into the exit code (and the JSON error document)."""

    def __init__(self, text, code):
        super().__init__(code)
        self.text = text


def die(msg, code=2):
    print(redact(msg), file=sys.stderr)
    raise Die(str(msg), code)


def redact(text):
    """Hide the Bing key, apikey= parameters and PEM private keys."""
    text = str(text)
    if KEY:
        text = text.replace(KEY, "***")
    text = re.sub(r"(?i)apikey=[^&\s'\"]+", "apikey=***", text)
    return re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "***",
        text,
        flags=re.S,
    )


CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def printable(text):
    """The text without terminal control characters: C0, DEL, C1 and the bidi overrides and isolates are removed, tab and newline become a space. None stays None."""
    if text is None:
        return None
    return CONTROL_CHARS.sub(lambda m: " " if m[0] in "\t\n" else "", str(text))


PLAIN = str.maketrans(
    {
        **dict.fromkeys("\u2018\u2019\u201a\u201b", "'"),
        **dict.fromkeys("\u201c\u201d", '"'),
        **dict.fromkeys("\u2013\u2014\u2212", "-"),
        "\u00a0": " ",
        "\ufeff": None,
    }
)


def plain(text):
    """Text from Google or from a file in plain ASCII punctuation, with the white space collapsed: curly quotes
    become ' and ", en and em dashes and the minus sign become -, a no-break space becomes a space, a BOM goes."""
    return " ".join(str(text or "").translate(PLAIN).split())


def msg(e, n=200):
    """One redacted line for an exception."""
    return " ".join(redact(f"{type(e).__name__}: {e}").split())[:n]


class FitTable(Table):
    """A table that prints one block per row when its columns cannot fit the terminal, so the name stays readable."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.all_rows = []

    def add_row(self, *cells, **kw):
        self.all_rows.append(cells)
        super().add_row(*cells, **kw)

    def __rich_console__(self, console, options):
        if self.__rich_measure__(console, options).minimum <= options.max_width:
            yield from super().__rich_console__(console, options)
            return
        if self.title:
            yield f"[strong]{self.title}[/]"
        heads = [c.header for c in self.columns]
        for first, *rest in self.all_rows:
            block = Table(box=None, show_header=False, pad_edge=False)
            block.add_column(style=STYLE["muted"])
            block.add_column(overflow="fold")
            for head, cell in zip(heads[1:], rest, strict=False):
                block.add_row(head, cell)
            yield f"[strong]{first}[/]"
            yield block


def table(*cols, title=None, right=()):
    t = FitTable(
        box=box.ASCII2,
        header_style=STYLE["head"],
        title=title,
        title_style=STYLE["strong"],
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
    style = (
        "good" if n == total and not unknown else "unsure" if n * 2 >= total else "bad"
    )
    return f"[{style}]{n}/{total}[/]" + (f"[muted]+{unknown}?[/]" if unknown else "")


def age(days):
    return f"[{'good' if days <= 7 else 'unsure' if days <= 30 else 'bad'}]{days}d[/]"


def short(url):
    return escape(printable(urltools.bare(url)))


def command_name(a):
    """The command as typed: "sync", or "google perf" for a command with an engine or action."""
    return " ".join(x for x in (getattr(a, "cmd", None), getattr(a, "sub", None)) if x)


def print_document(name, doc, errors, code):
    """The one JSON document --json promises on stdout: the command, its data, the errors and the exit code."""
    print(
        json.dumps(
            {"command": name, **doc, "errors": errors, "exit": code},
            indent=1,
            default=str,
        )
    )


def quietly(fn):
    """fn() with stderr muted, for a die() whose message the caller reports itself."""
    with contextlib.redirect_stderr(io.StringIO()):
        return fn()


def finish(a, doc, render, code=0):
    """Print the command's data as JSON, or render it; returns the exit code (3 when an API failed)."""
    errors = [redact(x) for x in dict.fromkeys(FAILS)]
    if errors:
        code = 3
    if getattr(a, "json", False):
        print_document(command_name(a), doc, errors, code)
    else:
        render(doc)
        for e in errors[:5]:
            err.print(f"[bad]failed:[/] {escape(e)}")
        if len(errors) > 5:
            err.print(f"[bad]... and {len(errors) - 5} more failures[/]")
    return code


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
    "bing-site-scheme": "Bing has the site only under the other scheme than its pages",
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
    "google-indexed-problem": "Google indexes the page but names a problem",
    "google-urls-not-indexed": "URLs outside the sitemap that Google does not index",
    "google-sitemap-unsubmitted": "a sitemap the site lists is not in Search Console",
    "google-query-duplicates": "URLs that differ only by a query parameter",
    "google-host-untracked": "a host with Google search data is not tracked",
    # page rule over several pages
    "app-shell": "several pages serve the same HTML",
}

# the codes whose finding text is the Google state, so that one state is one group
STATE_CODES = ("google-not-indexed", "google-urls-not-indexed", "google-indexed-problem")

# What a root-cause finding explains: root code -> the codes of the findings it absorbs when their place is one of
# its members. Absorbed findings stay stored and in --json; the issues text hides them.
ABSORBS = {
    "google-sitemap-unsubmitted": ("google-not-indexed",),
    "app-shell": (
        "shell",
        "title-duplicate",
        "description-duplicate",
        "canonical-missing",
        "canonical-shared",
        "h1-count",
        "title-length",
        "description-short",
        "description-long",
        "description-missing",
        "google-not-indexed",
    ),
    "google-query-duplicates": (
        "google-not-indexed",
        "google-canonical-differs",
        "google-urls-not-indexed",
    ),
}


def fnd(code, severity, source, where, finding, action, **extra):
    """A finding. `extra` keys (detail, link, count, examples, under) are stored with it; a root-cause finding
    passes `members`, the places it explains, which absorb() uses and drops."""
    return {
        "code": code,
        "severity": severity,
        "source": source,
        "where": where,
        "finding": finding,
        "action": action,
        **extra,
    }


def absorb(findings):
    """Mark the findings that a root-cause finding explains: each finding whose place is in the root's `members`
    and whose code is in ABSORBS[root code] gets `under` = "<root code> <root place>" (the first root that names
    it wins). Then the roots lose `members`. Nothing is removed. Returns the findings."""
    for root in findings:
        for place in root.get("members", ()) if root["code"] in ABSORBS else ():
            for f in findings:
                if f["where"] == place and f["code"] in ABSORBS[root["code"]]:
                    f.setdefault("under", f"{root['code']} {root['where']}")
    for root in findings:
        root.pop("members", None)
    return findings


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
            f"[{x['severity']}]{x['severity'][:4].upper()}[/]",
            f"[{x['source'].lower()}]{x['source']}[/]"
            if x["source"] in ("Google", "Bing")
            else escape(x["source"]),
            escape(printable(x["where"])),
            escape(printable(x["finding"])),
            f"[muted]{escape(printable(x['action']))}[/]",
        )
    return t


def show_findings(d):
    if not d["findings"]:
        out.print("[good]nothing to report[/]")
        return
    out.print(findings_table(d["findings"]))
    c = d["counts"]
    out.print(
        f"\n[error]{c['error']} errors[/], [warning]{c['warning']} warnings[/], [info]{c['info']} notes[/]"
    )
