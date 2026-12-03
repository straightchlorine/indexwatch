"""The `indexwatch import` command: reads Search Console Page indexing exports into the history."""

import csv
import datetime
import hashlib
import io
import itertools
import re
import zipfile
import zlib
from pathlib import Path

from rich.markup import escape

from indexwatch import (
    config,
    diagnosis,
    gather,
    google_api,
    output,
    report_view,
    snapshots,
    store,
    url_list,
    urltools,
)

MAX_BYTES = 5 * 1024 * 1024  # the most bytes one export may hold, in all its files
MAX_ROWS = 20000  # the most rows one file of an export may have
# Pairs of a file name part and a role. "non-critical issues" must come before "critical issues" because
# the first name contains the second.
ROLES = (
    ("non-critical issues", "non-critical"),
    ("critical issues", "critical"),
    ("chart", "chart"),
    ("metadata", "metadata"),
    ("table", "table"),
)
HEADERS = {  # maps a lowercase column header to the key of its column
    "reason": "reason",
    "issue": "reason",
    "source": "source",
    "validation": "validation",
    "validation status": "validation",
    "pages": "pages",
    "affected pages": "pages",
    "url": "url",
    "page": "url",
    "address": "url",
    "last crawled": "last_crawled",
    "last crawl": "last_crawled",
    "date": "date",
}
DAY_FORMATS = ("%b %d, %Y", "%d %b %Y")  # the date formats tried after ISO
NO_EXPORT = (
    "No Search Console export found in {dirs}.\n"
    "  1. In Search Console open Indexing > Pages, then Export > Download CSV.\n"
    "  2. Import it:\n"
    "       indexwatch import PATH"
)


# ---------------------------------------------------------------- reading an export
def role_of(name):
    """Return the role of an export file from its name, or None."""
    key = output.plain(name).lower()
    return next((role for part, role in ROLES if part in key), None)


def read_limited(stream, left):
    """Read the bytes of a file and exit when there are more than `left`."""
    data = stream.read(left + 1)
    if len(data) > left:
        output.die(f"the export is larger than {MAX_BYTES // 1024 // 1024} MB")
    return data


def read_export(path):
    """Read an export (a ZIP, a folder or one CSV) as ({role: text}, [names of files left out])."""
    path, got = Path(path), {}
    if not path.exists():
        output.die(f"{path} does not exist")
    if path.is_file() and path.suffix.lower() not in (".zip", ".csv"):
        output.die(f"{path} is not a ZIP file, a folder or a CSV file")
    if path.suffix.lower() == ".zip" and not zipfile.is_zipfile(path):
        output.die(f"{path} is not a ZIP file")

    try:
        if path.is_file() and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                for info in z.infolist():
                    name = Path(info.filename)
                    if (
                        info.filename.lower().endswith(".csv")
                        and not info.is_dir()
                        and not name.name.startswith(".")
                        and "__MACOSX" not in name.parts
                    ):
                        with z.open(info) as f:
                            got[Path(info.filename).name] = read_limited(
                                f, MAX_BYTES - sum(map(len, got.values()))
                            )
        else:
            for file in sorted((path if path.is_dir() else path.parent).glob("*.csv")):
                if file.name.startswith("."):
                    continue
                with file.open("rb") as f:
                    got[file.name] = read_limited(
                        f, MAX_BYTES - sum(map(len, got.values()))
                    )
    except (
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,  # an encrypted member
        NotImplementedError,  # a compression the zipfile module does not have
        OSError,
        ValueError,
    ) as e:
        output.die(f"cannot read {path}: {e}")

    texts, ignored = {}, []
    for name, data in got.items():
        role = role_of(name)
        if role is None or role in texts:
            ignored.append(name)
        else:
            texts[role] = data.decode("utf-8-sig", errors="replace")

    return texts, ignored


def number(text):
    """Return the whole number in a cell, ignoring commas and spaces, or None."""
    t = (text or "").replace(",", "").replace(" ", "")
    return int(t) if re.fullmatch(r"[0-9]+", t) else None


def day(text):
    """Return the ISO date of a cell, or None when it is not a date."""
    t = output.plain(text)
    for fmt in (None, *DAY_FORMATS):
        try:
            return (
                datetime.date.fromisoformat(t[:10])
                if fmt is None
                else datetime.datetime.strptime(t, fmt).date()
            ).isoformat()
        except ValueError:
            pass

    return None


def cell(text):
    """Return a cell as plain text without terminal control characters."""
    return output.printable(output.plain(text))


def read_table(text):
    """Return the rows of a CSV text, exiting when there are more than MAX_ROWS."""
    rows = list(
        itertools.islice(csv.reader(io.StringIO(text, newline="")), MAX_ROWS + 1)
    )
    if len(rows) > MAX_ROWS:
        output.die(f"a file of the export has more than {MAX_ROWS} rows")
    return rows


def read_rows(text):
    """Return the rows of a CSV text as dicts keyed by HEADERS, or by the lowercase header."""
    rows = read_table(text)
    if not rows:
        return []

    keys = [HEADERS.get(k := output.plain(h).lower(), k) for h in rows[0]]
    return [
        {k: cell(c) or None for k, c in zip(keys, row, strict=False)}
        for row in rows[1:]
        if any(c.strip() for c in row)
    ]


def read_chart(text):
    """Return the chart as {"columns", "rows"} and the newest day that has a value, or None."""
    table = read_table(text)
    columns = [cell(h) for h in table[0]] if table else []
    rows = [
        [d, *(number(c) for c in r[1:])] for r in table[1:] if r and (d := day(r[0]))
    ]
    through = max((r[0] for r in rows if len(r) > 1 and r[1] is not None), default=None)

    return {"columns": columns, "rows": rows}, through


def read_overview(texts):
    """Return the reason rows of an overview, the critical ones first."""
    return [
        {
            "reason": diagnosis.state_label(r.get("reason")),
            "source": r.get("source"),
            "validation": r.get("validation"),
            "pages": number(r.get("pages")),
            "critical": int(role == "critical"),
        }
        for role in ("critical", "non-critical")
        for r in read_rows(texts.get(role, ""))
        if r.get("reason")
    ]


def read_drilldown(texts):
    """Return the reason, the validation and the (url, last crawled) pairs of a drill-down."""
    meta = {
        output.plain(r.get("property")).lower(): r.get("value")
        for r in read_rows(texts.get("metadata", ""))
    }
    reason = meta.get("issue") or meta.get("reason")

    urls = {}
    for r in read_rows(texts["table"]):
        if r.get("url") and urltools.is_url(r["url"]):
            urls.setdefault(
                r["url"], day(r.get("last_crawled")) or r.get("last_crawled")
            )

    return (
        diagnosis.state_label(reason) if reason else None,
        meta.get("validation") or meta.get("validation status"),
        list(urls.items()),
    )


# ---------------------------------------------------------------- what an export is about
def export_property(name, known, override):
    """Return the property of an export from its folder `name`, or None when it cannot be told.

    The `override` wins. Otherwise a domain property, a URL-prefix property with that host, and the name
    read as a URL (https___example.com_ is https://example.com/) are looked up in `known`.
    A name that looks like a domain is taken as a domain property when none matches.
    """
    if override:
        return override
    if not name:
        return None

    asked = name.replace("___", "://").replace("_", "/")
    for p in (
        f"sc-domain:{name}",
        *(
            k
            for k in known
            if not k.startswith("sc-domain:") and urltools.host(k) == name
        ),
        asked,
        asked.rstrip("/") + "/",
    ):
        if p in known:
            return p

    return (
        f"sc-domain:{name}"
        if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", name)
        else None
    )


def known_properties(conn):
    """Return the properties named by the latest snapshot and the config."""
    snap = snapshots.latest_snapshot(conn)[0]
    props = {
        (s.get("google") or {}).get("property")
        for s in (store.sites(conn, snap["id"]) if snap else {}).values()
    }
    return sorted({*props, config.CFG["property"]} - {None})


def exported_on(path):
    """Return the date in the name of an export, else the date it last changed."""
    m = re.search(r"\d{4}-\d{2}-\d{2}", Path(path).name)
    if m and day(m[0]):
        return m[0]
    return datetime.date.fromtimestamp(Path(path).stat().st_mtime).isoformat()


# The accepted forms of --property.
PROPERTY = re.compile(r"sc-domain:[A-Za-z0-9.-]+|https?://\S+")


def digest_of(prop, texts):
    """Return a hash of the property and the files, ignoring line endings and surrounding blank lines."""
    same = sorted(
        (role, "\n".join(x.rstrip() for x in text.strip().splitlines()))
        for role, text in texts.items()
    )

    return hashlib.sha256(
        repr((prop, same)).encode("utf-8", errors="replace")
    ).hexdigest()


def parse_export(path, known, override=None):
    """Read an export into a dict without touching the history, exiting when it is not a valid export."""
    path = Path(path)
    if override and not PROPERTY.fullmatch(override):
        output.die(
            f"--property takes sc-domain:example.com or a URL like https://example.com/, not {override}"
        )

    texts, ignored = read_export(path)
    if not (texts.keys() & {"critical", "non-critical", "table"}):
        output.die(
            f"{path} is not a Search Console Page indexing export: no Critical issues.csv and no Table.csv in it"
        )

    folder = path.parent if path.suffix.lower() == ".csv" else path
    prop = export_property(
        (re.match(r"(?i)(.*?)-Coverage", folder.name) or [None, None])[1],
        known,
        override,
    )
    if prop is None:
        output.die(
            f"cannot tell the property of {folder.name}; run with --property sc-domain:example.com"
        )

    overview = bool(texts.keys() & {"critical", "non-critical"})
    try:
        chart, through = read_chart(texts.get("chart", ""))
        rows, reason, validation, urls = [], None, None, []
        if overview:
            rows = read_overview(texts)
            if not rows:
                output.die(f"{path} has no row with a Reason column and a reason in it")
        else:
            reason, validation, urls = read_drilldown(texts)
            if not reason:
                output.die(
                    f"{path} names no issue in its Metadata.csv (a row Issue,<reason>)"
                )
    except (csv.Error, ValueError) as e:  # csv raises this for a field it cannot read
        output.die(f"cannot read {path}: {e}")

    inside = [x for x in urls if google_api.property_for(x[0], [prop]) == prop]
    if len(inside) < len(urls):
        output.note(
            f"{path.name}: {len(urls) - len(inside)} of {len(urls)} URLs are not in {prop} and are left out"
        )

    return {
        "path": path,
        "ignored": ignored,
        "digest": digest_of(prop, texts),
        "prop": prop,
        "kind": "overview" if overview else "drilldown",
        "reason": reason,
        "validation": validation,
        "rows": rows,
        "urls": inside,
        "chart": chart,
        "through": through,
    }


def drilldown_row(conn, x):
    """Return the single reason row of a drill-down, taking source and critical from the newest overview."""
    wanted = next(
        (
            r
            for r in report_view.latest_rows(conn, x["prop"])
            if r["reason"] == x["reason"]
        ),
        {},
    )

    return {
        "reason": x["reason"],
        "source": wanted.get("source"),
        "validation": x["validation"] or wanted.get("validation"),
        "pages": next(
            (r[1] for r in reversed(x["chart"]["rows"]) if r[1] is not None),
            len(x["urls"]),
        ),
        "critical": wanted.get("critical", 1),
    }


def import_one(conn, x):
    """Write one parsed export into the history and return {"imported": ...} or {"already": ...}.

    The caller commits.
    """
    path = x["path"]
    if report := store.report_by_digest(conn, x["digest"]):
        return {
            "already": {
                "file": path.name,
                "report": report["id"],
                "imported": report["imported"][:10],
            }
        }

    rows = x["rows"] or [drilldown_row(conn, x)]
    meta = {
        "property": x["prop"],
        "kind": x["kind"],
        "reason": x["reason"],
        "digest": x["digest"],
        "file": path.name,
        "exported": exported_on(path),
        "through": x["through"],
        "imported": config.utc_now(),
        "chart": x["chart"],
    }

    before = report_view.latest_rows(conn, x["prop"]) if x["kind"] == "overview" else []
    rid = store.add_report(conn, meta, rows, x["urls"])
    store.note_urls(
        conn,
        x["prop"],
        [(u, urltools.host(u), "import", None) for u, _ in x["urls"]],
        str(config.TODAY),
    )

    past = {r["reason"]: r["pages"] for r in before}
    return {
        "imported": {
            "file": path.name,
            "report": rid,
            "property": x["prop"],
            "kind": x["kind"],
            "reason": x["reason"],
            "exported": meta["exported"],
            "through": x["through"],
            "rows": [
                {
                    **r,
                    "previous": past.get(r["reason"]),
                    "change": None
                    if r["reason"] not in past or None in (r["pages"], past[r["reason"]])
                    else r["pages"] - past[r["reason"]],
                }
                for r in rows
            ],
            "urls": len(x["urls"]),
            "ignored": x["ignored"],
        }
    }


# ---------------------------------------------------------------- finding exports
def looks_like_export(path):
    """Return True for a folder or ZIP named -Coverage that holds an issues or Table CSV file."""
    if not re.search(r"(?i)-coverage", path.name):
        return False

    try:
        if path.is_dir():
            names = [f.name for f in path.glob("*.csv")]
        elif path.suffix.lower() == ".zip" and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                names = [
                    Path(n).name for n in z.namelist() if n.lower().endswith(".csv")
                ]
        else:
            return False
    except (OSError, zipfile.BadZipFile):
        return False

    return any(
        role_of(n) in ("critical", "non-critical", "table")
        for n in names
        if not n.startswith(".")
    )


def find_exports(dirs):
    """Return the exports directly inside the folders `dirs`, oldest first, skipping unreadable entries."""
    found = {}
    for d in dirs:
        try:
            entries = list(Path(d).iterdir())
        except OSError:
            continue

        for p in entries:
            try:
                if (p.is_dir() or p.suffix.lower() == ".zip") and looks_like_export(p):
                    found[p] = (p.stat().st_mtime, p.name)
            except OSError:
                continue

    return sorted(found, key=found.get)


# ---------------------------------------------------------------- --refresh
def refresh(conn):
    """Inspect again the URLs of the newest drill-down of each property and reason.

    A URL is skipped when an inspection since the import found it fixed, or when gather.stale says its
    last check is recent. The URLs go in gather.known_order, so a URL that keeps failing goes last.
    The reasons take turns, and each property stops at the day's budget that is left.
    """
    newest = {}
    for r in store.reports(conn, kind="drilldown"):
        newest.setdefault((r["property"], r["reason"]), r)

    known = {
        p: {k["url"]: k for k in store.known_urls(conn, p)}
        for p in {p for p, _ in newest}
    }

    todo = {}
    for (prop, _), r in newest.items():
        fixed = {
            u
            for u, (_, outcome) in report_view.answered_since(conn, r).items()
            if outcome == "fixed"
        }

        todo.setdefault(prop, []).append(
            [
                u["url"]
                for u in store.report_urls(conn, r["id"])
                if u["url"] not in fixed
                and u["url"] in known[prop]
                and gather.stale(known[prop][u["url"]]["checked"], False)
            ]
        )

    done = {}
    for prop, lists in todo.items():
        turns = dict.fromkeys(
            u for group in itertools.zip_longest(*lists) for u in group if u
        )
        urls = sorted(turns, key=lambda u: gather.known_order(known[prop][u])[:-1])

        limit = store.calls_left(
            conn, str(config.TODAY), prop, config.CFG["inspect_budget"]
        )
        got = gather.inspect_known(conn, prop, urls, limit)

        tried = len(got["inspected"]) + len(got["failed"])
        if got["failed"]:
            output.FAILS.append(
                f"Google URL inspection: {len(got['failed'])} of {tried} failed ({got['errors'][0]})"
            )

        done[prop] = {
            "inspected": len(got["inspected"]),
            "failed": len(got["failed"]),
            "left": len(urls) - tried,
            "stopped": got["stopped"] if tried < len(urls) else None,
        }

    return {
        "properties": done,
        "reports": [
            report_view.since_import(conn, r, store.report_rows(conn, r["id"]))
            for r in newest.values()
        ],
    }


# ---------------------------------------------------------------- the command
def cmd_import(a):
    config.TODAY = config.today()
    if a.refresh:
        config.need_google()

    scan = [Path(a.path)] if a.path else find_exports(config.CFG["import_dirs"])
    if not scan and not a.refresh:
        no_export()

    # Parsing ends before the history is opened for writing, so a refused export changes nothing.
    parsed = parse_scan(a, scan)
    lock = config.lock_sync()
    try:
        conn = config.open_store()
        try:
            d, code = run_import(a, conn, parsed)
        finally:
            conn.commit()
            conn.close()
    finally:
        lock.close()

    return output.finish(a, d, show_import, code)


def no_export():
    """Exit 2 with the steps for getting an export; the command to run stands on its own line, in bold."""
    text = NO_EXPORT.format(
        dirs=", ".join(url_list.with_tilde(x) for x in config.CFG["import_dirs"])
    )
    markup = escape(text).replace(
        "indexwatch import PATH", output.cmd("indexwatch import PATH")
    )
    output.err.print(markup, highlight=False, soft_wrap=True)
    raise output.Die(text, 2)


def parse_scan(a, scan):
    """Parse the exports in `scan`, skipping a refused one unless a PATH was given or nothing else parsed."""
    conn = config.open_store_ro()
    try:
        known = known_properties(conn)
    finally:
        conn.close()

    parsed, refused = [], None
    for path in scan:
        try:
            parsed.append(parse_export(path, known, a.property))
        except output.Die as e:  # parse_export has printed the reason already
            if a.path:
                raise
            refused = e

    if refused and not (parsed or a.refresh):
        raise refused

    return parsed


def run_import(a, conn, parsed):
    """Import the parsed exports, run --refresh if asked, and return (document, exit code)."""
    d = {"imported": [], "already": [], "ignored": [], "refresh": None}
    for x in parsed:
        got = import_one(conn, x)
        d["imported" if "imported" in got else "already"].append(
            got.get("imported") or got["already"]
        )
        conn.commit()

    d["ignored"] = sorted({n for x in d["imported"] for n in x.pop("ignored")})

    code = 0
    if a.refresh:
        d["refresh"] = refresh(conn)
        code = int(any(r["still"] for r in d["refresh"]["reports"]))

    return d, code


VALIDATION_STYLE = {"failed": "bad", "passed": "good"}  # the other states are dim


def validation_cell(text):
    """The validation state of a row, red when Failed and green when Passed; any other state is dim."""
    shown = output.safe(text or "-")
    return f"[{VALIDATION_STYLE.get((text or '').lower(), 'muted')}]{shown}[/]"


def import_table(rows):
    """The table of an export's rows; the change column is left out when no row has a change to show."""
    changes = [output.trend(r["previous"], r["change"]) for r in rows]
    show_change = any(changes)
    t = output.table(
        "reason",
        "source",
        "validation",
        "pages",
        *(["change"] if show_change else []),
        right=("pages", "change"),
    )

    for r, change in zip(rows, changes, strict=True):
        t.add_row(
            output.safe(r["reason"]),
            output.safe(output.source_name(r["source"]) or "-"),
            validation_cell(r["validation"]),
            "[muted]-[/]" if r["pages"] is None else output.num(r["pages"]),
            *([change or "[muted]-[/]"] if show_change else []),
        )

    return t


def show_import(d):
    for i, x in enumerate(d["imported"]):
        what = (
            f"overview of {x['property']}"
            if x["kind"] == "overview"
            else f"{x['reason']}, {x['urls']} URLs of {x['property']}"
        )

        output.out.print(
            ("\n" if i else "")
            + f"Imported  {output.safe(x['file'])}  [muted](report {x['report']})[/]"
        )
        output.out.print(
            f"[muted]{output.safe(what)}, exported {x['exported']}"
            + (f", data to {output.safe(x['through'])}" if x["through"] else "")
            + "[/]\n"
        )
        output.out.print(import_table(x["rows"]))

    for x in d["already"]:
        output.out.print(
            f"{output.safe(x['file'])} was already imported on {x['imported']} (report {x['report']}). Nothing new."
        )

    if d["ignored"]:
        output.out.print(
            f"[muted]ignored files: {output.safe(', '.join(d['ignored']))}[/]"
        )

    if d["refresh"] is not None:
        show_refresh(d["refresh"])
    elif any(x["kind"] != "overview" for x in d["imported"]):
        output.out.print(
            output.next_line(output.cmd("indexwatch import --refresh"))
            + "\n[muted](inspects the imported URLs again; uses the Google URL inspection quota)[/]"
        )


def show_refresh(r):
    if not r["reports"]:
        output.out.print(
            "[muted]no drill-down export imported yet. Open a reason in Search Console, export it, then run: "
            + escape("indexwatch import PATH --refresh")
            + "[/]"
        )
        return

    t = output.table(
        "reason",
        "URLs",
        "inspected",
        "fixed",
        "changed",
        "still",
        "left",
        "validation",
        right=("URLs", "inspected", "fixed", "changed", "still", "left"),
    )

    for x in r["reports"]:
        t.add_row(
            output.safe(x["reason"]),
            str(x["urls"]),
            str(x["inspected"]),
            f"[good]{x['fixed']}[/]" if x["fixed"] else "0",
            str(x["changed"]),
            f"[bad]{x['still']}[/]" if x["still"] else "0",
            str(x["left"]),
            output.safe(x["validation"] or "-"),
        )
    output.out.print(t)

    for prop, p in r["properties"].items():
        output.out.print(
            f"{escape(prop)}: inspected {p['inspected']}"
            + (f", [bad]{p['failed']} failed[/]" if p["failed"] else "")
            + (f", {p['left']} left ({p['stopped']})" if p["left"] else "")
        )
