"""`indexwatch import`: the Search Console Page indexing exports (the overview and the drill-down of one reason)
into the history, and --refresh, which asks Google again about the URLs of the drill-downs."""

import csv
import datetime
import hashlib
import io
import itertools
import re
import urllib.parse
import zipfile
from pathlib import Path

from rich.markup import escape

from indexwatch import config, engines, gather, output, snapshots, store, urltools

MAX_BYTES = 50 * 1024 * 1024  # the most one export may hold, in all its files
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
    of CSV files, or one CSV file (the files next to it). Only the top level is read, 50 MB in all, as UTF-8 with
    a BOM allowed and bad bytes replaced."""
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
                    if not info.is_dir() and info.filename.lower().endswith(".csv"):
                        with z.open(info) as f:
                            got[Path(info.filename).name] = read_limited(
                                f, MAX_BYTES - sum(map(len, got.values()))
                            )
        else:
            for file in sorted((path if path.is_dir() else path.parent).glob("*.csv")):
                with file.open("rb") as f:
                    got[file.name] = read_limited(
                        f, MAX_BYTES - sum(map(len, got.values()))
                    )
    except (zipfile.BadZipFile, OSError) as e:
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
    return int(t) if t.isdigit() else None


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


def read_rows(text):
    """The rows of a CSV text as dicts: [{key: cell}]. A column Google names in one of the ways of HEADERS has its
    key (reason, source, validation, pages, url, last_crawled, date); any other has its header, as
    plain(header).lower(). A cell is plain() text, None when it is empty."""
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows:
        return []
    keys = [HEADERS.get(k := output.plain(h).lower(), k) for h in rows[0]]
    return [
        {k: output.plain(c) or None for k, c in zip(keys, row, strict=False)}
        for row in rows[1:]
        if any(c.strip() for c in row)
    ]


def read_chart(text):
    """({"columns": [header, ...], "rows": [[day, number, ...]]}, the newest day with a value in the first column
    after the date or None). A day Google writes in another way than ISO is kept as it is."""
    table = list(csv.reader(io.StringIO(text, newline="")))
    columns = [output.plain(h) for h in table[0]] if table else []
    rows = [
        [day(r[0]) or output.plain(r[0]), *(number(c) for c in r[1:])]
        for r in table[1:]
        if r and r[0].strip()
    ]
    through = max((r[0] for r in rows if len(r) > 1 and r[1] is not None), default=None)
    return {"columns": columns, "rows": rows}, through


def read_overview(texts):
    """[{reason, source, validation, pages, critical}] of the issue files of an overview, the critical ones first."""
    return [
        {
            "reason": engines.state_label(r.get("reason")),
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
        engines.state_label(reason) if reason else None,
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
            if not k.startswith("sc-domain:") and urllib.parse.urlsplit(k).netloc == name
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


def import_one(conn, path, override=None):
    """Read one export into the history. Returns {"imported": {...}} (the JSON item of the import), or
    {"already": {...}} when the same files were imported before; dies with exit 2 when it is no export or its
    property is not known. The caller commits."""
    path = Path(path)
    texts, ignored = read_export(path)
    if not (texts.keys() & {"critical", "non-critical", "table"}):
        output.die(
            f"{path} is not a Search Console Page indexing export: no Critical issues.csv and no Table.csv in it"
        )
    digest = hashlib.sha256(
        repr(sorted(texts.items())).encode("utf-8", errors="replace")
    ).hexdigest()
    if report := store.report_by_digest(conn, digest):
        return {
            "already": {
                "file": path.name,
                "report": report["id"],
                "imported": report["imported"][:10],
            }
        }
    folder = path.parent if path.suffix.lower() == ".csv" else path
    prop = export_property(
        (re.match(r"(?i)(.*?)-Coverage", folder.name) or [None, None])[1],
        known_properties(conn),
        override,
    )
    if prop is None:
        output.die(
            f"cannot tell the property of {folder.name}; run with --property sc-domain:example.com"
        )
    overview = bool(texts.keys() & {"critical", "non-critical"})
    chart, through = read_chart(texts.get("chart", ""))
    if overview:
        rows, reason, urls = read_overview(texts), None, []
    else:
        reason, validation, urls = read_drilldown(texts)
        if not reason:
            output.die(
                f"{path} names no issue in its Metadata.csv (a row Issue,<reason>)"
            )
        wanted = next(
            (r for r in latest_rows(conn, prop) if r["reason"] == reason),
            {},
        )
        rows = [
            {
                "reason": reason,
                "source": wanted.get("source"),
                "validation": validation or wanted.get("validation"),
                "pages": next(
                    (r[1] for r in reversed(chart["rows"]) if r[1] is not None),
                    len(urls),
                ),
                "critical": wanted.get("critical", 1),
            }
        ]
    meta = {
        "property": prop,
        "kind": "overview" if overview else "drilldown",
        "reason": reason,
        "digest": digest,
        "file": path.name,
        "exported": exported_on(path),
        "through": through,
        "imported": config.utc_now(),
        "chart": chart,
    }
    before = latest_rows(conn, prop) if overview else []
    rid = store.add_report(conn, meta, rows, urls)
    store.note_urls(
        conn,
        prop,
        [(u, urllib.parse.urlsplit(u).netloc.lower(), "import", None) for u, _ in urls],
        str(config.TODAY),
    )
    past = {r["reason"]: r["pages"] for r in before}
    return {
        "imported": {
            "file": path.name,
            "report": rid,
            "property": prop,
            "kind": meta["kind"],
            "reason": reason,
            "exported": meta["exported"],
            "through": through,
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
            "urls": len(urls),
            "ignored": ignored,
        }
    }


def latest_rows(conn, prop):
    """The reason rows of the newest overview of the property, [] when it has none."""
    found = store.reports(conn, prop, "overview")
    return store.report_rows(conn, found[0]["id"]) if found else []


# ---------------------------------------------------------------- finding exports
def looks_like_export(path):
    """A folder or ZIP in a scanned folder that is a Search Console export: its name has -Coverage, or it holds
    a Chart.csv."""
    if re.search(r"(?i)-coverage", path.name):
        return True
    try:
        if path.is_dir():
            return (path / "Chart.csv").is_file()
        if path.suffix.lower() == ".zip" and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                return any(Path(n).name.lower() == "chart.csv" for n in z.namelist())
    except OSError:
        pass
    return False


def find_exports(dirs):
    """The exports in the top level of the folders `dirs`, the oldest first: ZIP files and folders that
    look_like_export. A folder that does not exist is skipped."""
    found = []
    for d in dirs:
        try:
            found += [
                p
                for p in Path(d).iterdir()
                if (p.is_dir() or p.suffix.lower() == ".zip") and looks_like_export(p)
            ]
        except OSError:
            continue
    return sorted(dict.fromkeys(found), key=lambda p: (p.stat().st_mtime, p.name))


def with_tilde(path):
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home) :] if text.startswith(home) else text


# ---------------------------------------------------------------- --refresh
def since_import(conn, report, rows):
    """{reason, ..., urls, inspected, fixed, changed, still, left} of a drill-down: how its URLs answered since its
    import. Fixed is indexed now, still is the same reason, changed is another state."""
    urls = store.report_urls(conn, report["id"])
    known = {k["url"]: k for k in store.known_urls(conn, report["property"])}
    since = report["imported"][:10]
    seen = {
        u["url"]: known[u["url"]]["checked"]
        for u in urls
        if u["url"] in known and (known[u["url"]]["checked"] or "") >= since
    }
    answers = store.answers(conn, list(seen.items()))
    n = {"fixed": 0, "changed": 0, "still": 0}
    for a in answers.values():
        idx = a.get("indexStatusResult") or {}
        state = engines.state_label(idx.get("coverageState"))
        n[
            "fixed"
            if idx.get("verdict") == "PASS" or state in engines.INDEXED
            else "still"
            if state == report["reason"]
            else "changed"
        ] += 1
    return {
        "property": report["property"],
        "reason": report["reason"],
        "urls": len(urls),
        "inspected": len(answers),
        **n,
        "left": len(urls) - len(answers),
        "validation": rows[0]["validation"] if rows else None,
    }


def refresh(conn):
    """Ask Google again about the URLs of the newest drill-down of each property and reason that have not been
    inspected since the import, as many as the day's budget of the property has left, the reasons in turns.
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
        since = r["imported"][:10]
        todo.setdefault(prop, []).append(
            [
                u["url"]
                for u in store.report_urls(conn, r["id"])
                if (known[prop].get(u["url"], {}).get("checked") or "") < since
            ]
        )
    done = {}
    for prop, lists in todo.items():
        urls = [u for group in itertools.zip_longest(*lists) for u in group if u]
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
            since_import(conn, r, store.report_rows(conn, r["id"]))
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
    lock = config.lock_sync()
    try:
        conn = config.open_store()
        try:
            d, code = run_import(a, conn, scan)
        finally:
            conn.commit()
            conn.close()
    finally:
        lock.close()
    return output.finish(a, d, show_import, code)


def run_import(a, conn, scan):
    """(the document of `import`, its exit code): the exports in `scan` read in, then, with --refresh, the URLs
    of the drill-downs inspected again."""
    d = {"imported": [], "already": [], "ignored": [], "refresh": None}
    refused = None
    for path in scan:
        try:
            got = import_one(conn, path, a.property)
        except (
            output.Die
        ) as e:  # said on stderr already; a scan goes on with the next one
            if a.path:
                raise
            refused = e
            continue
        d["imported" if "imported" in got else "already"].append(
            got.get("imported") or got["already"]
        )
        conn.commit()
    if refused and not (d["imported"] or d["already"] or a.refresh):
        raise refused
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
            f"imported {escape(x['file'])} as report {x['report']}: {escape(what)}, exported {x['exported']}"
            + (f", data to {x['through']}" if x["through"] else "")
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
                "-" if r["change"] is None else f"{r['change']:+d}",
            )
        output.out.print(t)
    for x in d["already"]:
        output.out.print(
            f"{escape(x['file'])}: already imported on {x['imported']} (report {x['report']}): nothing new"
        )
    if d["ignored"]:
        output.out.print(f"[muted]ignored files: {escape(', '.join(d['ignored']))}[/]")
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
