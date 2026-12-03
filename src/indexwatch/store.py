"""The history database: one SQLite file holding the snapshots that `sync` takes.

A leaf module: it imports no other module of the package. Plain functions and SQL; the caller decides
when to commit, except where a function says it commits.
"""

import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

BUSY_SECONDS = (
    30  # how long a second indexwatch waits for the writer before "database is locked"
)
STAMP = "%Y-%m-%dT%H:%M:%SZ"  # how every time in the history is written
RESUME_HOURS = 24  # an unfinished snapshot older than this is not continued

VERSION = 3  # PRAGMA user_version; when the tables change, bump it, add a line to MIGRATIONS and edit SCHEMA

# the page columns after the key: what a new page row copies from the URL's latest earlier row
VALUES = (
    "g_indexed",
    "g_state",
    "g_crawled",
    "g_canonical",
    "g_link",
    "g_checked",
    "b_known",
    "b_seen",
    "b_crawled",
    "b_checked",
    "g_clicks",
    "g_impressions",
    "b_clicks",
    "b_impressions",
    "status",
    "title",
    "description",
    "canonical",
    "h1",
    "words",
    "a_checked",
    "html_hash",
    "hreflang",
)
PAGE_COLS = ("snapshot_id", "url", "host", "lastmod", *VALUES)

TABLES = (
    "snapshot",
    "tracked",
    "site",
    "page",
    "finding",
    "inspect_calls",
    "inspection",
    "known_url",
    "report",
    "report_row",
    "report_url",
)
SINCE = {
    "inspect_calls": 2,
    "inspection": 3,
    "known_url": 3,
    "report": 3,
    "report_row": 3,
    "report_url": 3,
}  # the version that added a table; the others are there from version 1
DISCOVER_MAX = 10000  # known URLs kept per Search Console property
SOURCES = (
    "import",
    "search",
    "link",
)  # where a known URL came from, the most trusted first
LOCK_FILE = "sync.lock"

# what one Google lookup of a URL makes (its place is the URL without the scheme); the sitemap findings are not
URL_GOOGLE = "source='Google' AND code NOT LIKE 'google-sitemap-%'"

FINDING_COLS = "snapshot_id, code, severity, source, host, place, finding, action"
FINDING_KEYS = (
    "code",
    "severity",
    "source",
    "where",
    "finding",
    "action",
)  # what fnd() always makes

# the Google URL inspections made per day and Search Console property, whatever snapshot they were for
INSPECT_CALLS = """
CREATE TABLE IF NOT EXISTS inspect_calls(
    day      TEXT NOT NULL,   -- YYYY-MM-DD
    property TEXT NOT NULL,
    calls    INTEGER NOT NULL,
    PRIMARY KEY (day, property)
) WITHOUT ROWID;
"""

# version 3: the Google answers, the URLs Google knows outside the sitemaps, and the imported Search Console reports
V3 = """
CREATE TABLE IF NOT EXISTS inspection(
    url      TEXT NOT NULL,
    day      TEXT NOT NULL,   -- YYYY-MM-DD
    property TEXT NOT NULL,
    answer   TEXT NOT NULL,   -- JSON: indexStatusResult, richResultsResult, inspectionResultLink
    PRIMARY KEY (url, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS known_url(
    property    TEXT NOT NULL,
    url         TEXT NOT NULL,
    host        TEXT NOT NULL,
    source      TEXT NOT NULL,   -- import, search or link
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    impressions INTEGER,
    checked     TEXT,            -- the day of the last answer
    tried       TEXT,            -- the day of the last call, answered or failed
    PRIMARY KEY (property, url)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS known_url_host ON known_url(host);
CREATE TABLE IF NOT EXISTS report(
    id       INTEGER PRIMARY KEY,
    property TEXT NOT NULL,
    kind     TEXT NOT NULL,          -- overview or drilldown
    reason   TEXT,                   -- of a drilldown
    digest   TEXT NOT NULL UNIQUE,
    file     TEXT NOT NULL,
    exported TEXT NOT NULL,          -- YYYY-MM-DD
    through  TEXT,                   -- the newest day of the chart that has a value
    imported TEXT NOT NULL,          -- UTC timestamp
    chart    TEXT NOT NULL           -- JSON {"columns": [...], "rows": [[day, n, ...]]}
);
CREATE TABLE IF NOT EXISTS report_row(
    report_id  INTEGER NOT NULL,
    reason     TEXT NOT NULL,
    source     TEXT,
    validation TEXT,
    pages      INTEGER,
    critical   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS report_url(
    report_id    INTEGER NOT NULL,
    url          TEXT NOT NULL,
    last_crawled TEXT,
    PRIMARY KEY (report_id, url)
) WITHOUT ROWID;
"""

SCHEMA = (
    """
BEGIN;
CREATE TABLE IF NOT EXISTS snapshot(
    id       INTEGER PRIMARY KEY,
    started  TEXT NOT NULL,   -- UTC timestamp
    finished TEXT             -- NULL = interrupted
);
CREATE TABLE IF NOT EXISTS tracked(host TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS site(
    snapshot_id INTEGER NOT NULL,
    host        TEXT NOT NULL,
    data        TEXT NOT NULL,   -- JSON
    PRIMARY KEY (snapshot_id, host)
);
CREATE TABLE IF NOT EXISTS page(
    snapshot_id   INTEGER NOT NULL,
    url           TEXT NOT NULL,
    host          TEXT NOT NULL,
    lastmod       TEXT,
    g_indexed     INTEGER,
    g_state       TEXT,
    g_crawled     TEXT,
    g_canonical   TEXT,
    g_link        TEXT,
    g_checked     TEXT,   -- YYYY-MM-DD
    b_known       INTEGER,
    b_seen        TEXT,
    b_crawled     TEXT,
    b_checked     TEXT,
    g_clicks      INTEGER,
    g_impressions INTEGER,
    b_clicks      INTEGER,
    b_impressions INTEGER,
    status        INTEGER,
    title         TEXT,
    description   TEXT,
    canonical     TEXT,
    h1            INTEGER,
    words         INTEGER,
    a_checked     TEXT,
    html_hash     TEXT,
    hreflang      TEXT,
    PRIMARY KEY (snapshot_id, url)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS page_url ON page(url, snapshot_id);
CREATE TABLE IF NOT EXISTS finding(
    snapshot_id INTEGER NOT NULL,
    code        TEXT NOT NULL,
    severity    TEXT NOT NULL,
    source      TEXT NOT NULL,
    host        TEXT NOT NULL,
    place       TEXT NOT NULL,
    finding     TEXT NOT NULL,
    action      TEXT NOT NULL,
    data        TEXT NOT NULL DEFAULT '{}'   -- JSON: the keys of the finding beyond the six of fnd()
);
CREATE INDEX IF NOT EXISTS finding_snapshot ON finding(snapshot_id, host);
"""
    + INSPECT_CALLS
    + V3
    + """
PRAGMA user_version = 3;
COMMIT;
"""
)

# what takes a database at the given user_version one version up
MIGRATIONS = {
    1: """
BEGIN;
-- a site row with only the day's failed inspections (what version 1 kept meanwhile) is no site
DELETE FROM site WHERE data NOT LIKE '%"pages"%';
"""
    + INSPECT_CALLS
    + """
PRAGMA user_version = 2;
COMMIT;
""",
    2: """
BEGIN;
ALTER TABLE page ADD COLUMN html_hash TEXT;   -- sha256[:16] of the raw HTML of a 200 HTML page
ALTER TABLE page ADD COLUMN hreflang TEXT;    -- JSON {"lang": <html lang>, "links": [[code, url], ...]}
ALTER TABLE finding ADD COLUMN data TEXT NOT NULL DEFAULT '{}';
"""
    + V3
    + """
PRAGMA user_version = 3;
COMMIT;
""",
}


class StoreError(Exception):
    """The database cannot be used: a file problem, or written by a newer version."""


def minute(stamp):
    """A time of the history as it is shown: to the minute, `2026-11-14 09:30`."""
    return stamp[:16].replace("T", " ")


def private_dir(folder):
    """Make folder, and any parent that is missing, with mode 0700 (the umask may remove bits, so chmod)."""
    folder, missing = Path(folder), []
    while not folder.exists():
        missing.append(folder)
        folder = folder.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        d.chmod(0o700)


def open_db(folder):
    """Open (and on first use create) <folder>/history.db. The folder is made with mode 0700."""
    folder = Path(folder)
    try:
        private_dir(folder)
        path = folder / "history.db"
        conn = sqlite3.connect(path, timeout=BUSY_SECONDS)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(
                "PRAGMA journal_mode=WAL"
            )  # a reader can read while a sync writes
            path.chmod(0o600)
            version = checked_version(conn, path)
            if version == 0:
                conn.executescript(SCHEMA)
            for old in range(version, VERSION) if version else ():
                conn.executescript(MIGRATIONS[old])
        except BaseException:
            conn.close()
            raise
    except (OSError, sqlite3.Error) as e:
        raise StoreError(f"cannot open the history database in {folder}: {e}") from e
    return conn


def checked_version(conn, path):
    """The PRAGMA user_version of an open history.db, once the file is known to fit it: not written by a newer
    version, no tables at version 0 (a new file), every table of its version. Else StoreError."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > VERSION:
        raise StoreError(
            f"{path} has schema version {version}; this indexwatch knows {VERSION}"
        )
    have = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    if version == 0 and have:
        raise StoreError(
            f"{path} is not an indexwatch history database. Move it aside to start a new one."
        )
    if version and (missing := {t for t in TABLES if SINCE.get(t, 1) <= version} - have):
        raise StoreError(
            f"{path} is damaged (no table {', '.join(sorted(missing))}). Move it aside to start a new one."
        )
    return version


def has_wal(path):
    """The history.db at `path` has a write-ahead log with commits in it (an immutable read would miss them)."""
    wal = path.with_name(f"{path.name}-wal")
    return wal.exists() and wal.stat().st_size > 0


def open_ro(folder):
    """Open <folder>/history.db for reading only: nothing is created or changed. A missing (or empty) database
    reads as one with no snapshot, held in memory. A folder that cannot be written to is read as it is
    (immutable) when SQLite cannot open the WAL files there. A file of an older version is copied into memory
    and the copy is migrated, so the file stays as it is and the readers still see the current tables."""
    path = Path(folder) / "history.db"

    def empty():
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        return conn

    try:
        if not path.exists():
            return empty()
    except (OSError, sqlite3.Error) as e:
        raise StoreError(f"cannot open the history database in {folder}: {e}") from e
    error = None
    for options in ("mode=ro", "mode=ro&immutable=1"):
        if "immutable" in options and has_wal(path):
            raise StoreError(
                f"{path} has changes that are only in {path.name}-wal, and its folder cannot be written to. "
                "Make the folder writable, then try again."
            )
        try:
            conn = sqlite3.connect(f"file:{quote(str(path))}?{options}", uri=True)
        except sqlite3.Error as e:
            error = e
            continue
        try:
            conn.row_factory = sqlite3.Row
            version = checked_version(conn, path)
            if version == 0:
                conn.close()
                return empty()
            if version < VERSION:
                mem = sqlite3.connect(":memory:")
                conn.backup(mem)
                conn.close()
                mem.row_factory = sqlite3.Row
                for old in range(version, VERSION):
                    mem.executescript(MIGRATIONS[old])
                return mem
            return conn
        except sqlite3.Error as e:
            error = e
            conn.close()
        except BaseException:
            conn.close()
            raise
    raise StoreError(f"cannot open the history database in {folder}: {error}")


# ---------------------------------------------------------------- one sync at a time
def lock_sync(folder, shared=False):
    """Take the sync lock of <folder>: a SQLite file held open with a lock the system drops when the process
    ends, however it ends. Returns the connection (close it to release the lock), or None when another process
    holds the lock. `shared` only asks whether a sync holds it, and does not keep out another one."""
    folder = Path(folder)
    try:
        private_dir(folder)
        path = folder / LOCK_FILE
        conn = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            path.chmod(0o600)
            conn.execute("BEGIN" if shared else "BEGIN EXCLUSIVE")
            # a deferred BEGIN (the shared lock) takes its lock only at the first read
            conn.execute("SELECT count(*) FROM sqlite_master").fetchall()
        except sqlite3.OperationalError as e:
            conn.close()
            if e.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return None
            raise
        except BaseException:
            conn.close()
            raise
    except (OSError, sqlite3.Error) as e:
        raise StoreError(f"cannot take the sync lock in {folder}: {e}") from e
    return conn


def sync_running(folder):
    """Another process is syncing into <folder> right now. False when it cannot be told (nothing is created)."""
    if not (Path(folder) / LOCK_FILE).exists():
        return False
    try:
        probe = lock_sync(folder, shared=True)
    except StoreError:
        return False
    if probe is None:
        return True
    probe.close()
    return False


# ---------------------------------------------------------------- tracked sites
def tracked(conn):
    return [r[0] for r in conn.execute("SELECT host FROM tracked ORDER BY host")]


def set_tracked(conn, hosts):
    """Replace the choice; no hosts = every discovered site is tracked. Commits."""
    conn.execute("DELETE FROM tracked")
    conn.executemany("INSERT OR IGNORE INTO tracked VALUES (?)", [(h,) for h in hosts])
    conn.commit()


# ---------------------------------------------------------------- snapshots
def open_snapshot(conn, now):
    """(id, resumed): the unfinished snapshot if there is one that started less than RESUME_HOURS ago, else a new
    one; older unfinished snapshots are deleted with their rows. The check and the insert are one write
    transaction, so two processes starting together do not both insert. Commits."""
    conn.commit()
    cutoff = conn.execute(
        "SELECT strftime(?, ?, ?)", (STAMP, now, f"-{RESUME_HOURS} hours")
    ).fetchone()[0]
    conn.execute("BEGIN IMMEDIATE")
    try:
        for (old,) in conn.execute(
            "SELECT id FROM snapshot WHERE finished IS NULL AND started < ?",
            (cutoff or "",),
        ).fetchall():
            for table in ("page", "site", "finding"):
                conn.execute(f"DELETE FROM {table} WHERE snapshot_id=?", (old,))
            conn.execute("DELETE FROM snapshot WHERE id=?", (old,))
        (open_id,) = conn.execute(
            "SELECT max(id) FROM snapshot WHERE finished IS NULL"
        ).fetchone()
        if open_id:
            conn.commit()
            return open_id, True
        cur = conn.execute("INSERT INTO snapshot(started) VALUES (?)", (now,))
        conn.commit()
        return cur.lastrowid, False
    except BaseException:
        conn.rollback()
        raise


def keep_hosts(conn, snap, hosts):
    """Drop the pages, site rows and findings of every host not in `hosts` from a snapshot (the host "" of the
    cross-site findings stays). Commits."""
    keep = ", ".join("?" for _ in hosts)
    for table in ("page", "site", "finding"):
        conn.execute(
            f"DELETE FROM {table} WHERE snapshot_id=? AND host != '' AND host NOT IN ({keep})",
            (snap, *hosts),
        )
    conn.commit()


def last_hosts(conn):
    """The hosts that have a site row in the latest finished snapshot; empty when there is none."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT host FROM site WHERE snapshot_id=(SELECT max(id) FROM snapshot WHERE finished IS NOT NULL) "
            "ORDER BY host"
        )
    ]


def inspect_calls(conn, day, prop):
    """How many Google URL inspections the property had on `day`, answered or failed, in any snapshot (the Search
    Console daily limit is per property, and a property covers hosts)."""
    row = conn.execute(
        "SELECT calls FROM inspect_calls WHERE day=? AND property=?", (day, prop)
    ).fetchone()
    return row[0] if row else 0


def count_inspect_call(conn, day, prop):
    """Count one more inspection call of the property on `day`. The caller commits it with the page row."""
    conn.execute(
        "INSERT INTO inspect_calls VALUES (?, ?, 1) "
        "ON CONFLICT(day, property) DO UPDATE SET calls=calls+1",
        (day, prop),
    )


def calls_left(conn, day, prop, budget):
    """The inspection calls the budget still allows the property on `day` (never below 0)."""
    return max(budget - inspect_calls(conn, day, prop), 0)


def finish_snapshot(conn, snap, now):
    conn.execute("UPDATE snapshot SET finished=? WHERE id=?", (now, snap))
    conn.commit()


def site_snapshot(conn, host, before):
    """Id of the latest snapshot older than `before` that has a site row for the host, else None."""
    return conn.execute(
        "SELECT max(snapshot_id) FROM site WHERE host=? AND snapshot_id<?",
        (host, before),
    ).fetchone()[0]


# ---------------------------------------------------------------- pages
def set_pages(conn, snap, host, urls):
    """The pages of a site in a snapshot, from its sitemaps: {url: lastmod}. A new page starts as a copy of the
    URL's latest earlier row (values and checked dates); a page already in the snapshot keeps its values; a page
    no longer listed is dropped from this snapshot. A URL that another host already has in the snapshot stays
    with that host. A new page also copies the Google findings of that same earlier row, so the findings of a
    source stay with the values of that source. Returns the pages this host owns, {url: lastmod}."""
    taken = {
        r[0]
        for r in conn.execute(
            "SELECT url FROM page WHERE snapshot_id=? AND host!=?", (snap, host)
        )
    }
    urls = {u: lm for u, lm in urls.items() if u not in taken}
    cols = ", ".join(VALUES)
    copied = []
    for url, lastmod in urls.items():
        if conn.execute(
            f"INSERT OR IGNORE INTO page(snapshot_id, url, host, lastmod, {cols}) "
            f"SELECT ?, url, ?, ?, {cols} FROM page WHERE url=? AND snapshot_id<? "
            "ORDER BY snapshot_id DESC LIMIT 1",
            (snap, host, lastmod, url, snap),
        ).rowcount:
            copied.append(url)
        conn.execute(
            "INSERT OR IGNORE INTO page(snapshot_id, url, host, lastmod) VALUES (?, ?, ?, ?)",
            (snap, url, host, lastmod),
        )
        conn.execute(
            "UPDATE page SET host=?, lastmod=? WHERE snapshot_id=? AND url=?",
            (host, lastmod, snap, url),
        )
    copy_url_findings(conn, snap, host, copied)
    for (url,) in conn.execute(
        "SELECT url FROM page WHERE snapshot_id=? AND host=?", (snap, host)
    ).fetchall():
        if url not in urls:
            conn.execute("DELETE FROM page WHERE snapshot_id=? AND url=?", (snap, url))
    return urls


def copy_url_findings(conn, snap, host, urls):
    """Give each URL the Google findings of the earlier snapshot its page row was copied from. Each source
    snapshot is read once, whatever the number of URLs."""
    source = {
        url: conn.execute(
            "SELECT max(snapshot_id) FROM page WHERE url=? AND snapshot_id<?",
            (url, snap),
        ).fetchone()[0]
        for url in urls
    }
    found = {}  # source snapshot -> {place: its findings}
    for src in set(source.values()):
        found[src] = by_place = {}
        for row in conn.execute(
            "SELECT code, severity, source, place, finding, action, data FROM finding "
            f"WHERE snapshot_id=? AND {URL_GOOGLE}",
            (src,),
        ):
            by_place.setdefault(row["place"], []).append(row)
    conn.executemany(
        f"INSERT INTO finding({FINDING_COLS}, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                snap,
                r["code"],
                r["severity"],
                r["source"],
                host,
                r["place"],
                r["finding"],
                r["action"],
                r["data"],
            )
            for url, src in source.items()
            for r in found[src].get(url.split("://", 1)[-1], [])
        ],
    )


def update_page(conn, snap, url, **values):
    """Set value columns of one page row (names from VALUES, plus lastmod)."""
    bad = set(values) - set(VALUES) - {"lastmod"}
    if bad:
        raise ValueError(f"not page columns: {', '.join(sorted(bad))}")
    conn.execute(
        f"UPDATE page SET {', '.join(k + '=?' for k in values)} WHERE snapshot_id=? AND url=?",
        (*values.values(), snap, url),
    )


def snapshots(conn):
    """Every snapshot as {id, started, finished}, newest first."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT id, started, finished FROM snapshot ORDER BY id DESC"
        )
    ]


def pages(conn, snap, hosts=None):
    """The page rows of a snapshot (of the given hosts), as dicts, by URL."""
    rows = conn.execute("SELECT * FROM page WHERE snapshot_id=? ORDER BY url", (snap,))
    return [dict(r) for r in rows if hosts is None or r["host"] in hosts]


def page_history(conn, url):
    """(the page rows of the URL by snapshot id, its findings by snapshot id), every snapshot that has any. The
    findings are those whose place is the URL, with the actions in their current spelling."""
    rows = {
        r["snapshot_id"]: dict(r)
        for r in conn.execute("SELECT * FROM page WHERE url=?", (url,))
    }
    found = {}
    for r in conn.execute(
        "SELECT snapshot_id, code, severity, source, place AS 'where', finding, action "
        "FROM finding WHERE place=? ORDER BY rowid",
        (re.sub(r"^https?://", "", url),),
    ):
        f = dict(r)
        f["action"] = current_action(f["action"])
        found.setdefault(f["snapshot_id"], []).append(f)
    return rows, found


def page_counts(conn):
    """{host: pages} of the latest finished snapshot; empty when there is none."""
    (snap,) = conn.execute(
        "SELECT max(id) FROM snapshot WHERE finished IS NOT NULL"
    ).fetchone()
    return dict(
        conn.execute(
            "SELECT host, count(*) FROM page WHERE snapshot_id=? GROUP BY host", (snap,)
        )
    )


# ---------------------------------------------------------------- sites and findings
def put_site(conn, snap, host, data):
    conn.execute(
        "INSERT OR REPLACE INTO site VALUES (?, ?, ?)",
        (snap, host, json.dumps(data, default=str)),
    )


def sites(conn, snap):
    """{host: data} of the site rows of a snapshot."""
    return {
        r[0]: json.loads(r[1])
        for r in conn.execute(
            "SELECT host, data FROM site WHERE snapshot_id=? ORDER BY host", (snap,)
        )
    }


def get_site(conn, snap, host):
    row = conn.execute(
        "SELECT data FROM site WHERE snapshot_id=? AND host=?", (snap, host)
    ).fetchone()
    return json.loads(row[0]) if row else None


def has_site(conn, snap, host):
    """The snapshot has a site row for the host. Page rows alone do not count: they are what an interrupted run
    leaves before the site is finished."""
    return get_site(conn, snap, host) is not None


# How stored actions named a command that has been renamed or removed: (old, current), whole words, applied in
# this order whenever findings are read. When a command or flag changes, add a line here; tests/test_cli.py checks
# that each current form is in the parser and each old indexwatch command is not.
OLD_COMMANDS = (
    ("searchvis", "indexwatch"),  # the tool's first name
    (
        "indexwatch google index",
        "indexwatch sync",
    ),  # the commands of the old script
    ("indexwatch visibility", "indexwatch status"),
    ("indexwatch report", "indexwatch issues"),
    ("indexwatch audit", "indexwatch check"),
    ("indexwatch lastmod", "indexwatch check"),
)


def current_action(text):
    """An action with the commands it names in their current spelling."""
    for old, current in OLD_COMMANDS:
        text = re.sub(rf"\b{re.escape(old)}\b", current, text)
    return text


def get_findings(conn, snap, host=None, source=None):
    """Findings of a snapshot as dicts with the keys fnd() makes (code, severity, source, where, finding, action),
    and after them any extra keys the finding was stored with (detail, link, count, examples, under).
    The action names its commands in their current spelling, also in a snapshot taken under an older one."""
    rows = conn.execute(
        "SELECT code, severity, source, place AS 'where', finding, action, data FROM finding "
        "WHERE snapshot_id=? AND host=coalesce(?, host) AND source=coalesce(?, source) ORDER BY rowid",
        (snap, host, source),
    )
    found = []
    for r in map(dict, rows):
        extra = json.loads(r.pop("data"))
        found.append({**r, "action": current_action(r["action"]), **extra})
    return found


def replace_findings(conn, snap, host, findings):
    """The findings of one host in a snapshot (host "" = not tied to a site), replacing what was there."""
    conn.execute("DELETE FROM finding WHERE snapshot_id=? AND host=?", (snap, host))
    add_findings(conn, snap, host, findings)


def replace_url_findings(conn, snap, host, place, findings):
    """The Google findings of one URL (`place`) in a snapshot, replacing what was there. Called in the same
    transaction as the URL's new values."""
    conn.execute(
        f"DELETE FROM finding WHERE snapshot_id=? AND place=? AND {URL_GOOGLE}",
        (snap, place),
    )
    add_findings(conn, snap, host, findings)


def add_findings(conn, snap, host, findings):
    """Store findings. The keys beyond the six of fnd() (but not the transient `members`) go into `data` as JSON."""
    conn.executemany(
        f"INSERT INTO finding({FINDING_COLS}, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                snap,
                f["code"],
                f["severity"],
                f["source"],
                host,
                f["where"],
                f["finding"],
                f["action"],
                json.dumps(
                    {
                        k: v
                        for k, v in f.items()
                        if k not in FINDING_KEYS and k != "members"
                    },
                    default=str,
                ),
            )
            for f in findings
        ],
    )


def carry_site(conn, snap, host, note):
    """Copy a site unchanged from the latest earlier snapshot that has it: its pages, its data (with `note`
    added under "carried"; "pages" is what the host owns now) and its findings. Pages the snapshot already had for
    the host are replaced. Returns that snapshot's id, or None when there is none. Commits."""
    conn.execute("DELETE FROM page WHERE snapshot_id=? AND host=?", (snap, host))
    src = site_snapshot(conn, host, snap)
    if src is None:
        return None
    cols = ", ".join(("url", "host", "lastmod", *VALUES))
    conn.execute(
        f"INSERT OR IGNORE INTO page(snapshot_id, {cols}) "
        f"SELECT ?, {cols} FROM page WHERE snapshot_id=? AND host=?",
        (snap, src, host),
    )
    (n,) = conn.execute(
        "SELECT count(*) FROM page WHERE snapshot_id=? AND host=?", (snap, host)
    ).fetchone()
    put_site(
        conn,
        snap,
        host,
        {**get_site(conn, src, host), "pages": n, "carried": {"from": src, **note}},
    )
    replace_findings(conn, snap, host, get_findings(conn, src, host))
    conn.commit()
    return src


# ---------------------------------------------------------------- Google answers
def save_answer(conn, url, day, prop, answer):
    """Keep what Google answered for the URL on `day`: {indexStatusResult, richResultsResult,
    inspectionResultLink}, as the API gave it. A second answer on the same day replaces the first. The caller
    commits it with the page row."""
    conn.execute(
        "INSERT OR REPLACE INTO inspection VALUES (?, ?, ?, ?)",
        (url, day, prop, json.dumps(answer, default=str)),
    )


def answers(conn, keys):
    """{url: answer} for the keys [(url, day)] that have an answer; a key with no answer is left out."""
    found = {}
    for url, day in keys:
        row = conn.execute(
            "SELECT answer FROM inspection WHERE url=? AND day=?", (url, day)
        ).fetchone()
        if row:
            found[url] = json.loads(row[0])
    return found


# ---------------------------------------------------------------- URLs Google knows outside the sitemaps
def note_urls(conn, prop, rows, day):
    """Remember URLs of the property: rows = [(url, host, source, impressions)] with the source one of SOURCES.
    A URL already known has its last_seen set to `day`, keeps its first_seen and the most trusted source it was
    seen from, and takes the impressions when the row has them. A new URL is ignored once the property has
    DISCOVER_MAX of them. The caller commits."""
    (n,) = conn.execute(
        "SELECT count(*) FROM known_url WHERE property=?", (prop,)
    ).fetchone()
    for url, host, source, impressions in rows:
        old = conn.execute(
            "SELECT source FROM known_url WHERE property=? AND url=?", (prop, url)
        ).fetchone()
        if old:
            best = min(old[0], source, key=SOURCES.index)
            conn.execute(
                "UPDATE known_url SET source=?, last_seen=?, impressions=coalesce(?, impressions) "
                "WHERE property=? AND url=?",
                (best, day, impressions, prop, url),
            )
        elif n < DISCOVER_MAX:
            conn.execute(
                "INSERT INTO known_url(property, url, host, source, first_seen, last_seen, impressions) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (prop, url, host, source, day, day, impressions),
            )
            n += 1


def known_urls(conn, prop=None, hosts=None):
    """The known URLs (of the property, of the hosts) as dicts, by property and URL."""
    rows = conn.execute(
        "SELECT * FROM known_url WHERE property=coalesce(?, property) ORDER BY property, url",
        (prop,),
    )
    return [dict(r) for r in rows if hosts is None or r["host"] in hosts]


def url_checked(conn, prop, url, day):
    """Google answered for the known URL on `day`. The caller commits."""
    conn.execute(
        "UPDATE known_url SET checked=?, tried=? WHERE property=? AND url=?",
        (day, day, prop, url),
    )


def url_tried(conn, prop, url, day):
    """A call for the known URL failed on `day` (it used quota, and there is no new answer). The caller commits."""
    conn.execute(
        "UPDATE known_url SET tried=? WHERE property=? AND url=?", (day, prop, url)
    )


# ---------------------------------------------------------------- Search Console reports
def report_dict(row):
    d = dict(row)
    d["chart"] = json.loads(d["chart"])
    return d


def add_report(conn, meta, rows, urls):
    """Store an imported report: meta = {property, kind, reason, digest, file, exported, through, imported,
    chart}, rows = [{reason, source, validation, pages, critical}], urls = [(url, last_crawled)]. Returns its id,
    or None when a report with the same digest is stored already (nothing is written then). The caller commits."""
    if report_by_digest(conn, meta["digest"]):
        return None
    cur = conn.execute(
        "INSERT INTO report(property, kind, reason, digest, file, exported, through, imported, chart) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            meta["property"],
            meta["kind"],
            meta.get("reason"),
            meta["digest"],
            meta["file"],
            meta["exported"],
            meta.get("through"),
            meta["imported"],
            json.dumps(meta["chart"], default=str),
        ),
    )
    conn.executemany(
        "INSERT INTO report_row VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                cur.lastrowid,
                x["reason"],
                x.get("source"),
                x.get("validation"),
                x.get("pages"),
                int(bool(x["critical"])),
            )
            for x in rows
        ],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO report_url VALUES (?, ?, ?)",
        [(cur.lastrowid, url, crawled) for url, crawled in urls],
    )
    return cur.lastrowid


def report_by_digest(conn, digest):
    """The stored report with this digest as a dict (chart parsed), or None."""
    row = conn.execute("SELECT * FROM report WHERE digest=?", (digest,)).fetchone()
    return report_dict(row) if row else None


def reports(conn, prop=None, kind=None):
    """The stored reports (of the property, of the kind) as dicts, the newest export first."""
    rows = conn.execute(
        "SELECT * FROM report WHERE property=coalesce(?, property) AND kind=coalesce(?, kind) "
        "ORDER BY exported DESC, id DESC",
        (prop, kind),
    )
    return [report_dict(r) for r in rows]


def report_rows(conn, rid):
    """The reason rows of a report, in the order of the file."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT reason, source, validation, pages, critical FROM report_row "
            "WHERE report_id=? ORDER BY rowid",
            (rid,),
        )
    ]


def report_urls(conn, rid):
    """The example URLs of a drill-down report, by URL: [{url, last_crawled}]."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT url, last_crawled FROM report_url WHERE report_id=? ORDER BY url",
            (rid,),
        )
    ]
