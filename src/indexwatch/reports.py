"""`indexwatch import`: the Search Console Page indexing exports (the overview and the drill-down of one reason)
into the history, and --refresh, which asks Google again about the URLs of the drill-downs."""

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
    urltools,
)

MAX_BYTES = (
    5 * 1024 * 1024
)  # the most one export may hold, in all its files (a real overview is under 1 KB)
MAX_ROWS = (
    20000  # the most rows one of its files may have (a drill-down lists 1000 URLs)
)
ROLES = (  # (the part of a file name, the role), in the order they are tried: "non-critical" holds "critical"
    ("non-critical issues", "non-critical"),
    ("critical issues", "critical"),
    ("chart", "chart"),
    ("metadata", "metadata"),
    ("table", "table"),
)
HEADERS = {  # the names a column goes by, as plain(header).lower(), -> its key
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
DAY_FORMATS = ("%b %d, %Y", "%d %b %Y")  # besides ISO dates
NO_EXPORT = (
    "no Search Console export found in {dirs}. Download one in Search Console "
    "(Indexing > Pages > Export > Download CSV), or give its path: indexwatch import PATH"
)


# ---------------------------------------------------------------- reading an export
def role_of(name):
    """The role of a file of an export by its name, or None."""
    key = output.plain(name).lower()
    return next((role for part, role in ROLES if part in key), None)


def read_limited(stream, left):
    """The bytes of a file, dying when they are more than `left`."""
    data = stream.read(left + 1)
    if len(data) > left:
        output.die(f"the export is larger than {MAX_BYTES // 1024 // 1024} MB")
    return data


def read_export(path):
    """({role: the text of its file}, [the names of the files that have no role]) of an export: a ZIP, a folder
    of CSV files, or one CSV file (the files next to it). The files are read as UTF-8 with a BOM allowed and bad
    bytes replaced, MAX_BYTES in all; a hidden file (._Critical issues.csv) and anything in __MACOSX/ is no part
    of the export."""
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
    """A whole number from a cell, "1,234" and spaces included; None for an empty or other cell."""
    t = (text or "").replace(",", "").replace(" ", "")
    return int(t) if re.fullmatch(r"[0-9]+", t) else None


def day(text):
    """The ISO date of a cell: ISO dates, `Nov 21, 2026` and `21 Nov 2026` are read. Anything else is None."""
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
    """A cell as text for the person: plain() and without terminal control characters. "" when it is empty."""
    return output.printable(output.plain(text))


def read_table(text):
    """The rows of a CSV text, each a list of cells. Dies with exit 2 when there are more than MAX_ROWS."""
    rows = list(
        itertools.islice(csv.reader(io.StringIO(text, newline="")), MAX_ROWS + 1)
    )
    if len(rows) > MAX_ROWS:
        output.die(f"a file of the export has more than {MAX_ROWS} rows")
    return rows


def read_rows(text):
    """The rows of a CSV text as dicts: [{key: cell}]. A column Google names in one of the ways of HEADERS has its
    key (reason, source, validation, pages, url, last_crawled, date); any other has its header, as
    plain(header).lower(). A cell is cell() text, None when it is empty."""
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
    """({"columns": [header, ...], "rows": [[day, number, ...]]}, the newest day with a value in the first column
    after the date or None). A row whose first cell is no day is left out."""
    table = read_table(text)
    columns = [cell(h) for h in table[0]] if table else []
    rows = [
        [d, *(number(c) for c in r[1:])] for r in table[1:] if r and (d := day(r[0]))
    ]
    through = max((r[0] for r in rows if len(r) > 1 and r[1] is not None), default=None)

    return {"columns": columns, "rows": rows}, through


def read_overview(texts):
    """[{reason, source, validation, pages, critical}] of the issue files of an overview, the critical ones first."""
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
    """(the reason from the metadata, the validation it names or None, [(url, last crawled)])."""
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
    """The Search Console property of an export, from `name` (what the file name has before "-Coverage"), the
    properties `known` and the property the user names (`override`, which wins). A domain property of that name,
    then a URL-prefix property with that host, then the name read as a URL (https___example.com_ is
    https://example.com/) are tried among `known`; a name that looks like a domain is taken as a domain property
    when none matches. None when the property cannot be told."""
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
    """The properties the latest snapshot and the config name."""
    snap = snapshots.latest_snapshot(conn)[0]
    props = {
        (s.get("google") or {}).get("property")
        for s in (store.sites(conn, snap["id"]) if snap else {}).values()
    }
    return sorted({*props, config.CFG["property"]} - {None})


def exported_on(path):
    """The date of an export: in its file name, else when the file or folder last changed."""
    m = re.search(r"\d{4}-\d{2}-\d{2}", Path(path).name)
    if m and day(m[0]):
        return m[0]
    return datetime.date.fromtimestamp(Path(path).stat().st_mtime).isoformat()


PROPERTY = re.compile(r"sc-domain:[A-Za-z0-9.-]+|https?://\S+")  # what --property may be


def digest_of(prop, texts):
    """The identity of an export: its property and the text of each file, without line endings and the blank
    lines around it, so that the same export saved again is the same report."""
    same = sorted(
        (role, "\n".join(x.rstrip() for x in text.strip().splitlines()))
        for role, text in texts.items()
    )

    return hashlib.sha256(
        repr((prop, same)).encode("utf-8", errors="replace")
    ).hexdigest()


def parse_export(path, known, override=None):
    """What an export says, read without touching the history: {path, ignored, digest, prop, kind, reason,
    validation, rows (the overview's reasons, [] for a drill-down), urls ([(url, last crawled)] of the property),
    chart, through}. `known` are the properties the history and the config name. Dies with exit 2 when `path`
    is no export, cannot be read, names no property or no reason, or has no rows."""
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
    except (csv.Error, ValueError) as e:  # a field csv cannot hold
        output.die(f"cannot read {path}: {e}")

    inside = [x for x in urls if google_api.property_for(x[0], [prop]) == prop]
    if len(inside) < len(urls):
        output.progress(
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
    """The one reason row of a drill-down: its source and critical flag from the newest overview of the
    property, its validation, its pages from its chart (else its URLs)."""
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
    """Write one parsed export (parse_export) into the history. Returns {"imported": {...}} (the JSON item of the
    import), or {"already": {...}} when the same files were imported before. The caller commits."""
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
    """A folder or ZIP in a scanned folder that is a Search Console Page indexing export: its name has -Coverage
    and it holds a Critical issues, Non-critical issues or Table CSV file. A code coverage report, or a Performance
    export, is none."""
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
    """The exports in the top level of the folders `dirs`, the oldest first: ZIP files and folders that
    look_like_export. A folder that does not exist, and an entry that cannot be examined (a link to nothing), is
    skipped."""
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


def with_tilde(path):
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home) else text


# ---------------------------------------------------------------- --refresh
def refresh(conn):
    """Ask Google again about the URLs of the newest drill-down of each property and reason: the person's own
    "Validate fix". A URL is asked when its reason has not been seen as fixed (no answer since the import says
    it is indexed now) and its last inspection is older than max_age_days or there is none, so a URL that is
    still bad is asked about again every max_age_days (every day by default). In the order of
    gather.known_order, so that a URL that keeps failing goes last and cannot starve the rest: the ones whose
    last call failed last, never inspected first, then the oldest inspection, the reasons in turns among equals;
    as many as the day's budget of the property has left.
    Returns {"properties": {property: {inspected, failed, left, stopped}}, "reports": [...]}."""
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
        output.die(
            NO_EXPORT.format(
                dirs=", ".join(with_tilde(x) for x in config.CFG["import_dirs"])
            )
        )

    parsed = parse_scan(a, scan)  # an exit 2 above this line has created nothing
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


def parse_scan(a, scan):
    """The parsed exports (parse_export) of the paths in `scan`, read before the history is opened for writing. An
    export of a scan that is refused is said on stderr and the scan goes on with the next one; with a PATH, or
    when nothing else was read and there is no --refresh, it ends the command."""
    conn = config.open_store_ro()
    try:
        known = known_properties(conn)
    finally:
        conn.close()

    parsed, refused = [], None
    for path in scan:
        try:
            parsed.append(parse_export(path, known, a.property))
        except output.Die as e:  # said on stderr already
            if a.path:
                raise
            refused = e

    if refused and not (parsed or a.refresh):
        raise refused

    return parsed


def run_import(a, conn, parsed):
    """(the document of `import`, its exit code): the parsed exports written into the history, then, with
    --refresh, the URLs of the drill-downs inspected again."""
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


def show_import(d):
    for x in d["imported"]:
        what = (
            f"overview of {x['property']}"
            if x["kind"] == "overview"
            else f"{x['reason']}, {x['urls']} URLs of {x['property']}"
        )

        output.out.print(
            f"imported {escape(output.printable(x['file']))} as report {x['report']}: "
            f"{escape(output.printable(what))}, exported {x['exported']}"
            + (
                f", data to {escape(output.printable(x['through']))}"
                if x["through"]
                else ""
            )
        )

        t = output.table(
            "reason",
            "source",
            "validation",
            "pages",
            "change",
            right=("pages", "change"),
        )

        for r in x["rows"]:
            t.add_row(
                escape(output.printable(r["reason"])),
                escape(output.printable(r["source"] or "-")),
                escape(output.printable(r["validation"] or "-")),
                "-" if r["pages"] is None else str(r["pages"]),
                output.trend(r["previous"], r["change"]) or "-",
            )
        output.out.print(t)

    for x in d["already"]:
        output.out.print(
            f"{escape(output.printable(x['file']))}: already imported on {x['imported']} (report {x['report']}): nothing new"
        )

    if d["ignored"]:
        output.out.print(
            f"[muted]ignored files: {escape(output.printable(', '.join(d['ignored'])))}[/]"
        )

    if d["refresh"] is not None:
        show_refresh(d["refresh"])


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
            escape(output.printable(x["reason"])),
            str(x["urls"]),
            str(x["inspected"]),
            f"[good]{x['fixed']}[/]" if x["fixed"] else "0",
            str(x["changed"]),
            f"[bad]{x['still']}[/]" if x["still"] else "0",
            str(x["left"]),
            escape(output.printable(x["validation"] or "-")),
        )
    output.out.print(t)

    for prop, p in r["properties"].items():
        output.out.print(
            f"{escape(prop)}: inspected {p['inspected']}"
            + (f", [bad]{p['failed']} failed[/]" if p["failed"] else "")
            + (f", {p['left']} left ({p['stopped']})" if p["left"] else "")
        )
