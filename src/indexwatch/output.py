"""Console output, exit codes, finding codes and secret redaction."""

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
from rich.text import Text
from rich.theme import Theme

from indexwatch import urltools

FAILS: list[
    str
] = []  # API or network failures that survived the retries; finish() exits with code 3 when there are any


KEY = ""  # the Bing key once loaded, so that redact() can hide it


WIDTH = (
    None if sys.stdout.isatty() else 150
)  # a pipe gets a fixed width, a terminal keeps its own


# The one palette. Markup in the code uses these style names, never a colour.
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
    """A Console with the palette. When NO_COLOR is set and not empty, it prints no styles at all."""
    no_color = bool(os.environ.get("NO_COLOR"))
    return Console(
        highlight=False,
        no_color=no_color,
        color_system=None if no_color else "auto",
        theme=THEME,
        **kw,
    )


out = console(width=WIDTH)
err = console(
    stderr=True, soft_wrap=True
)  # log and failure lines never wrap, also when redirected


def progress(text):
    """Print one line to stderr, as it is, without markup or highlighting."""
    err.print(escape(text), highlight=False)


class Die(SystemExit):
    """Raised by die(); main() turns it into the exit code and the JSON error document."""

    def __init__(self, text, code):
        super().__init__(code)
        self.text = text


def die(msg, code=2):
    print(redact(msg), file=sys.stderr)
    raise Die(str(msg), code)


def redact(text):
    """The text with the Bing key, apikey= values and PEM private keys replaced by ***."""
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
    """The text without terminal control characters and bidi overrides; a tab or newline becomes a space. None stays None."""
    if text is None:
        return None
    return CONTROL_CHARS.sub(lambda m: " " if m[0] in "\t\n" else "", str(text))


def safe(text):
    """Text from outside the tool, made printable and safe inside Rich markup."""
    return escape(printable(text))


def plural(n, word):
    """n and the word, plural unless n is 1: "1 page", "2 pages", "0 pages"."""
    return f"{n} {word}{'' if n == 1 else 's'}"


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
    """The text with curly quotes, dashes and no-break spaces made plain, a BOM dropped and white space collapsed."""
    return " ".join(str(text or "").translate(PLAIN).split())


def msg(e, n=200):
    """The exception as one redacted line of at most `n` characters."""
    return " ".join(redact(f"{type(e).__name__}: {e}").split())[:n]


class FitTable(Table):
    """A table that prints one block per row when its columns cannot fit the terminal."""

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

    for i, c in enumerate(
        cols
    ):  # right-aligned columns and the first column never wrap; other text folds instead of being cut off
        t.add_column(
            c,
            justify="right" if c in right else "left",
            no_wrap=c in right or i == 0,
            overflow="fold",
        )

    return t


def frac(n, total, unknown=0):
    """n/total colored by how complete it is; `+k?` counts the `unknown` lookups not done yet."""
    style = (
        "good" if n == total and not unknown else "unsure" if n * 2 >= total else "bad"
    )
    return f"[{style}]{n}/{total}[/]" + (f"[muted]+{unknown}?[/]" if unknown else "")


def age(days):
    return f"[{'good' if days <= 7 else 'unsure' if days <= 30 else 'bad'}]{days}d[/]"


def short(url):
    return safe(urltools.bare(url))


def command_name(a):
    """The command name, such as "sync", or "google perf" when it has a subcommand."""
    return " ".join(x for x in (getattr(a, "cmd", None), getattr(a, "sub", None)) if x)


def print_document(name, doc, errors, code):
    """Print the JSON document of --json: the command, its data, the errors and the exit code."""
    print(
        json.dumps(
            {"command": name, **doc, "errors": errors, "exit": code},
            indent=1,
            default=str,
        )
    )


def quietly(fn):
    """Call fn() with stderr muted, for a die() whose message the caller reports itself."""
    with contextlib.redirect_stderr(io.StringIO()):
        return fn()


def finish(a, doc, render, code=0):
    """Print the data as JSON, or render it, and return the exit code; 3 when an API call failed."""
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


# The number of pages of a host with identical HTML that make one app-shell finding.
SHELL_PAGES = 3


# Every finding has a code: a kebab-case slug for its rule, without numbers or site data.
# One rule has one code. Snapshots are compared by code and place, so a released code must not change.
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

# The codes whose finding text is the Google state, so that each state forms its own group.
STATE_CODES = ("google-not-indexed", "google-urls-not-indexed", "google-indexed-problem")

# The Search Console states that a shell page, or a page with a query parameter in its URL, can be in because of that.
# They leave out "unknown" and "discovered", because Google has not read such a page, so its HTML cannot be the reason.
SHELL_STATES = (
    "Crawled - currently not indexed",
    "Duplicate without user-selected canonical",
    "Duplicate, Google chose different canonical than user",
    "Alternate page with proper canonical tag",
    "Soft 404",
)
QUERY_STATES = (
    "Crawled - currently not indexed",
    "Duplicate without user-selected canonical",
    "Duplicate, Google chose different canonical than user",
    "Alternate page with proper canonical tag",
)

# What a root-cause finding explains, as {root code: {absorbed code: states}}. Only findings at the root's members count.
# None as the states means any state. A finding whose state is not listed has its own cause, so it stays visible.
# Absorbed findings stay stored and in --json; only the issues text hides them.
ABSORBS = {
    "google-sitemap-unsubmitted": {
        "google-not-indexed": (
            "URL is unknown to Google",
            "Discovered - currently not indexed",
        )
    },
    "app-shell": {
        "shell": None,
        "title-duplicate": None,
        "description-duplicate": None,
        "canonical-missing": None,
        "canonical-shared": None,
        "h1-count": None,
        "title-length": None,
        "description-short": None,
        "description-long": None,
        "description-missing": None,
        "google-not-indexed": SHELL_STATES,
    },
    "google-query-duplicates": {
        "google-not-indexed": QUERY_STATES,
        "google-canonical-differs": None,
        "google-urls-not-indexed": QUERY_STATES,
    },
}


def fnd(code, severity, source, where, finding, action, **extra):
    """A finding as a dict. A root-cause finding passes `members`, the places it explains, which absorb() uses and drops."""
    return {
        "code": code,
        "severity": severity,
        "source": source,
        "where": where,
        "finding": finding,
        "action": action,
        **extra,
    }


def root_key(f):
    """The key of a root-cause finding, its code and place, which `under` of the findings it explains holds."""
    return f"{f['code']} {f['where']}"


def absorb(findings):
    """Set `under` to the root key on each finding that a root-cause finding explains, and return the findings.

    A finding is explained when its place is in the root's `members` and ABSORBS lists its code and state. The first root wins.
    An `under` that names a root not among the findings is dropped first. The roots lose `members`. No finding is removed.
    """
    roots = {root_key(f) for f in findings if f["code"] in ABSORBS}
    for f in findings:
        if f.get("under") not in roots:
            f.pop("under", None)

    for root in findings:
        explained = ABSORBS.get(root["code"], {})
        for place in root.get("members", ()) if explained else ():
            for f in findings:
                if f["where"] == place and f["code"] in explained:
                    states = explained[f["code"]]
                    if states is None or f["finding"] in states:
                        f.setdefault("under", root_key(root))

    for root in findings:
        root.pop("members", None)

    return findings


SEVERITIES = {"error": 0, "warning": 1, "info": 2}  # the lowest number is the worst
LABELS = {"error": "ERR", "warning": "WARN", "info": "INFO"}
PLACE = re.compile(r"[^/\s:]+/")  # matches a place that is a host followed by a path


def site_of(where):
    """The host of a place: the text before its first / or ': '. A place of no site gives ""."""
    site = where.split("/")[0].split(": ")[0]
    return "" if site == "-" else site


# The unit that a group of each of these codes counts, instead of pages or URLs.
UNITS = {
    "google-sitemap-unsubmitted": "sitemap",
    "google-host-untracked": "host",
    "google-query-duplicates": "parameter",
    "app-shell": "set",
}


def group_base(f):
    """The (site, code, reason, action) that findings share to be one group, before the URL pattern and root cause.

    The reason is the finding text for the codes of STATE_CODES, else "".
    """
    reason = f["finding"] if f["code"] in STATE_CODES else ""
    return site_of(f["where"]), f["code"], reason, f["action"]


def group_patterns(findings):
    """The URL pattern of each place, by group_base. A root cause, a place that is no page and a finding with `examples` get none."""
    places = {}
    for f in findings:
        if PLACE.match(f["where"]) and f["code"] not in ABSORBS and "examples" not in f:
            places.setdefault(group_base(f), set()).add(f["where"])
    return {k: urltools.url_patterns(sorted(v)) for k, v in places.items()}


def group_key(f, patterns):
    """The key of the group a finding is in: group_base, the pattern and the root cause.

    A finding with `examples` is a group already and keeps the rest of its place after the host as its pattern.
    """
    base = group_base(f)
    if "examples" in f:
        pattern = f["where"][len(base[0]) :]
    else:
        pattern = patterns.get(base, {}).get(f["where"], "")
    return (*base, pattern, f.get("under", ""))


def fold_singles(found):
    """The group key that each one-page group joins, from `found`, a dict of findings by group key.

    A one-page group joins the biggest group of several pages with the same site, code, reason, action and root cause.
    Root causes, places with no pattern and groups of URLs never join.
    """

    def pages(k):
        fs = found[k]
        return k[4] and not any("examples" in f for f in fs)

    many = {}
    for k, fs in found.items():
        if pages(k) and len({f["where"] for f in fs}) > 1:
            many.setdefault((*k[:4], k[5]), []).append(k)

    joins = {}
    for k, fs in found.items():
        if pages(k) and len({f["where"] for f in fs}) == 1 and (*k[:4], k[5]) in many:
            joins[k] = min(many[(*k[:4], k[5])], key=lambda t: (-len(found[t]), t[4]))

    return joins


def group_rows(fs):
    """The members of a group, a {where, detail, link} row each; a finding with `examples` gives its examples.

    The detail is the finding text with its detail in parentheses, except for STATE_CODES, where it is the detail alone.
    """
    rows = []
    for f in sorted(fs, key=lambda f: f["where"]):
        text = f.get("detail") or f["finding"]
        if f.get("detail") and f["code"] not in STATE_CODES:
            text = f"{f['finding']} ({f['detail']})"
        rows += f.get("examples") or [
            {"where": f["where"], "detail": text, "link": f.get("link")}
        ]

    return rows


def new_group(k, fs, before, members):
    """The group dict for the findings `fs` with key `k`, without an id.

    `before` is the count of the group in the earlier snapshot, or None when there is nothing to compare with.
    `under` still holds the root key, and `absorbs` is 0.
    """
    site, code, reason, action, pattern, _ = k
    rows = group_rows(fs)
    urls = "examples" in fs[0]
    count = sum(f.get("count", 1) if "examples" in f else 1 for f in fs)
    places = count if urls else len({f["where"] for f in fs})

    return {
        "kind": "urls" if urls else "pages",
        "site": site,
        "property": None,
        "code": code,
        "severity": min((f["severity"] for f in fs), key=SEVERITIES.get),
        "source": fs[0]["source"],
        "reason": reason,
        "pattern": pattern,
        "count": count,
        "places": places,
        "previous": before,
        "change": None if before is None else count - before,
        "since": None,
        "examples": rows[:3],
        "action": action,
        "link": None,
        "under": k[5],
        "absorbs": 0,
        **({"members": rows} if members else {}),
    }


def group_findings(findings, before=None, members=False):
    """The findings as group dicts, one group for each site, code, reason, action, URL pattern and root cause.

    The patterns come from urltools.url_patterns over the places of the findings and of `before`,
    the findings of an earlier snapshot, so that a pattern stays the same when pages come and go.
    `count` adds up what the findings stand for: 1 each, or the `count` of a finding that is a group already.
    `previous` is the same count for `before`, and `places` is the number of distinct places.
    A one-page group joins a bigger group (see fold_singles), and its pattern is added to that group's, as "/{slug}/ and /".
    `under` is the id of the root-cause group, and `absorbs` counts the findings that the group's root cause explains.
    `members=True` adds every finding as `members`. The caller sets `property`, `link` and `since`.
    Ids g1, g2 and so on run by site with no site last, then root causes first, then severity and count.
    """
    patterns = group_patterns([*findings, *(before or [])])

    found, past = {}, {}
    for f in findings:
        found.setdefault(group_key(f, patterns), []).append(f)

    for f in before or []:
        k = group_key(f, patterns)
        past[k] = past.get(k, 0) + (f.get("count", 1) if "examples" in f else 1)

    groups = join_groups(found, fold_singles(found), past, before, members)
    count_absorbed(groups)

    return number_groups(groups)


def join_groups(found, joins, past, before, members):
    """The (group, findings) pairs, with each one-page group in `joins` merged into the group it joins."""
    groups = []
    for k, fs in found.items():
        if k in joins:
            continue

        joined = [j for j, to in joins.items() if to == k]
        for j in joined:
            fs = fs + found[j]

        key = (*k[:4], " and ".join([k[4], *(j[4] for j in sorted(joined))]), k[5])
        was = sum(past.get(x, 0) for x in [k, *joined])
        groups.append((new_group(key, fs, None if before is None else was, members), fs))

    return groups


def count_absorbed(groups):
    """Sets `absorbs` on each group whose code is in ABSORBS: the findings its root causes explain."""
    explained = {}
    for g, _ in groups:
        explained[g["under"]] = explained.get(g["under"], 0) + g["count"]

    for g, fs in groups:
        if g["code"] in ABSORBS:
            g["absorbs"] = sum(explained.get(root_key(f), 0) for f in fs)


def number_groups(groups):
    """The groups sorted and numbered g1, g2 and so on, with `under` turned from a root key into a group id."""
    groups.sort(
        key=lambda x: (
            x[0]["site"] == "",
            x[0]["site"],
            not x[0]["absorbs"],
            SEVERITIES[x[0]["severity"]],
            -x[0]["count"],
            x[0]["code"],
            x[0]["pattern"],
        )
    )

    ids = {}
    for n, (g, fs) in enumerate(groups, 1):
        g["id"] = f"g{n}"
        ids.update(dict.fromkeys((root_key(f) for f in fs), g["id"]))

    for g, _ in groups:
        g["under"] = ids.get(g["under"]) if g["under"] else None

    return [{"id": g.pop("id"), **g} for g, _ in groups]


def findings_doc(findings, before=None, members=False):
    """The findings sorted by severity, the count of each severity, and the groups from group_findings."""
    findings = sorted(
        findings, key=lambda x: (SEVERITIES[x["severity"]], x["source"], x["where"])
    )
    return {
        "findings": findings,
        "counts": {s: sum(x["severity"] == s for x in findings) for s in SEVERITIES},
        "groups": group_findings(findings, before, members),
    }


def findings_table(findings, title=None):
    t = table("", "source", "where", "finding", "suggested action", title=title)
    for x in findings:
        t.add_row(
            f"[{x['severity']}]{LABELS[x['severity']]}[/]",
            f"[{x['source'].lower()}]{x['source']}[/]"
            if x["source"] in ("Google", "Bing")
            else escape(x["source"]),
            safe(x["where"]),
            safe(x["finding"]),
            f"[muted]{safe(x['action'])}[/]",
        )

    return t


def short_place(where, site):
    """The place of a finding without its host, when it starts with `site`."""
    return where[len(site) :] if site and where.startswith(f"{site}/") else where


def trend(previous, change):
    """How a count moved since the earlier snapshot: "" without one, "new" after a count of 0, "same", or a signed difference."""
    if change is None:
        return ""
    return "new" if previous == 0 else "same" if change == 0 else f"{change:+d}"


def count_text(g):
    """What a group counts, with its unit, such as "3 pages", "1 URL" or "2 findings on 1 page"."""
    n, places = g["count"], g["places"]
    if g["kind"] == "urls":
        unit = "URL"
    elif g["code"] in UNITS:
        unit = UNITS[g["code"]]
    elif g["pattern"] and places < n:
        return f"{n} findings on {plural(places, 'page')}"
    else:
        unit = "page" if g["pattern"] or g["kind"] == "report" else "finding"

    return plural(n, unit)


def hang(lead, text, more=0):
    """Print `lead` and `text`. Wrapped lines continue under the text, indented `more` columns further."""
    start = Text.from_markup(lead)
    indent = Text(" " * (start.cell_len + more))
    room = max(out.width - len(indent), 20)
    for n, line in enumerate(Text.from_markup(text).wrap(out, room, overflow="fold")):
        row = Text.assemble(start if n == 0 else indent, line)
        row.rstrip()
        out.print(row)


def show_group(g, full=False, indent=""):
    """Print one group: its header, its examples (all its members with `full`), the fix and the Search Console link."""
    label = g["reason"] or CODES[g["code"]]
    n = g["count"]
    since = trend(g["previous"], g["change"])
    hang(
        f"{indent}[{g['severity']}]{LABELS[g['severity']]:<4}[/]  ",
        f"{safe(label)}: {count_text(g)}"
        + (f" like {safe(g['pattern'])}" if g["pattern"] and g["places"] > 1 else "")
        + (
            f"  [muted]({since} since snapshot {g['since']['snapshot']})[/]"
            if since and g["since"]
            else ""
        )
        + (f"  [muted]explains {g['absorbs']} more findings[/]" if g["absorbs"] else ""),
    )

    shown = g.get("members") if full and g.get("members") else g["examples"]
    for e in shown:
        what = e["detail"] or ""
        hang(
            f"{indent}  ",
            f"{safe(short_place(e['where'], g['site']))}"
            + (f"  [muted]{safe(what)}[/]" if what else ""),
            2,
        )

    if len(shown) < n and g["kind"] == "pages":
        hang(f"{indent}  ", f"[muted]and {n - len(shown)} more[/]", 2)

    hang(f"{indent}  [muted]fix:[/] ", safe(g["action"]))
    if g["link"]:
        out.print(f"{indent}  [muted]Search Console:[/]")
        out.print(
            Text(f"{indent}  {printable(g['link'])}"), soft_wrap=True
        )  # a link is never wrapped, so that it stays clickable


def show_groups(groups, full=False):
    """Print the groups by site. A group that a root cause explains is hidden, or with `full` shown under its root."""
    kids = {}
    groups = [g for g in groups if g["kind"] != "report"]
    for g in groups:
        if g["under"]:
            kids.setdefault(g["under"], []).append(g)

    site = None
    for g in groups:
        if g["under"]:
            continue

        if g["site"] != site:
            site = g["site"]
            tail = " (not tracked)" if g["code"] == "google-host-untracked" else ""
            out.print(f"\n[strong]{safe(site or '(no site)')}{tail}[/]")

        show_group(g, full)
        for k in kids.get(g["id"], []) if full else []:
            show_group(k, full, "  ")


def show_findings(d, full=False):
    """Print the groups of a findings document, then one line that counts them."""
    if not d["findings"]:
        out.print("[good]nothing to report[/]")
        return

    show_groups(d["groups"], full)

    c = d["counts"]
    shown = sum(g["kind"] != "report" and (full or not g["under"]) for g in d["groups"])
    out.print()
    hang(
        "",
        f"{plural(shown, 'group')} from {plural(len(d['findings']), 'finding')}: "
        f"[error]{plural(c['error'], 'error')}[/], [warning]{plural(c['warning'], 'warning')}[/], "
        f"[info]{plural(c['info'], 'note')}[/]"
        + ("" if full else "; indexwatch issues --all shows every finding"),
    )
