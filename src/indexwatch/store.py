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

# The page columns after the key. A new page row copies them from the URL's latest earlier row.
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
ANSWER_BATCH = 400  # keys of answers() in one query (two variables each; SQLite allows 999 in old versions)
SOURCES = (
    "import",
    "search",
    "link",
)  # where a known URL came from, the most trusted first
LOCK_FILE = "sync.lock"

FINDING_COLS = "snapshot_id, code, severity, source, host, place, finding, action"
FINDING_KEYS = (
    "code",
    "severity",
    "source",
    "where",
    "finding",
    "action",
)  # what fnd() always makes

# Counts the Google URL inspections per day and Search Console property, across all snapshots.
INSPECT_CALLS = """
CREATE TABLE IF NOT EXISTS inspect_calls(
    day      TEXT NOT NULL,   -- YYYY-MM-DD
    property TEXT NOT NULL,
    calls    INTEGER NOT NULL,
    PRIMARY KEY (day, property)
) WITHOUT ROWID;
"""

# The tables added in version 3: Google answers, known URLs outside the sitemaps, and imported reports.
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

# The script that takes a database from the given version to the next one.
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
ALTER TABLE page ADD COLUMN hreflang TEXT;    -- JSON {"lang": <html lang>, "links": [[code, url], ...], "sitemap": [[code, url], ...]}
ALTER TABLE finding ADD COLUMN data TEXT NOT NULL DEFAULT '{}';
"""
    + V3
    + """
PRAGMA user_version = 3;
COMMIT;
""",
}


class StoreError(Exception):
    """The database cannot be used: a file problem, or a newer schema version."""


def minute(stamp):
    """A stored time cut to the minute, as in `2026-11-14 09:30`."""
    return stamp[:16].replace("T", " ")


def private_dir(folder):
    """Make the folder and its missing parents with mode 0700."""
    folder, missing = Path(folder), []
    while not folder.exists():
        missing.append(folder)
        folder = folder.parent

    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        d.chmod(0o700)


def open_db(folder):
    """Open <folder>/history.db for writing, creating or migrating it when needed."""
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
    """Return the schema version of an open history.db, or raise StoreError when the file does not fit it.

    A file does not fit when its version is newer than VERSION, when version 0 has tables, or when a table is missing.
    """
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
    """Whether the history.db at `path` has a write-ahead log with data in it."""
    wal = path.with_name(f"{path.name}-wal")
    return wal.exists() and wal.stat().st_size > 0


def open_ro(folder):
    """Open <folder>/history.db for reading only, without creating or changing anything.

    A missing database, or one at version 0, reads as an empty database held in memory.
    With no write-ahead log beside it, it opens as immutable, so that no -wal or -shm file is made. Otherwise a plain
    read-only open joins the running writer's log; if that fails, it retries as immutable, unless the log holds data.
    A file of an older version is migrated in a memory copy, so the file itself stays as it is.
    """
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

    # With no -wal or -shm beside it, nobody is writing: immutable opens it without creating them, which an older
    # SQLite does for a plain read-only open of a WAL database. A running sync has them, so join its log instead.
    side = [path.with_name(f"{path.name}-{x}") for x in ("wal", "shm")]
    quiet = not any(f.exists() for f in side)
    error = None
    for options in (
        ("mode=ro&immutable=1",) if quiet else ("mode=ro", "mode=ro&immutable=1")
    ):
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
    """Take the sync lock of <folder>, or return None when another process holds it.

    The lock is a SQLite file lock, so the system drops it when the process ends. Close the returned connection to release it.
    With `shared`, the call only asks whether a sync holds the lock and does not keep out another sync.
    """
    folder = Path(folder)
    try:
        private_dir(folder)
        path = folder / LOCK_FILE
        conn = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            path.chmod(0o600)
            conn.execute("BEGIN" if shared else "BEGIN EXCLUSIVE")
            # A deferred BEGIN takes its lock only at the first read, so read once.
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
    """Whether another process is syncing into <folder>; False when that cannot be told."""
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
    """Replace the tracked hosts with `hosts`. An empty list means no choice was made: every discovered site is tracked. Commits."""
    conn.execute("DELETE FROM tracked")
    conn.executemany("INSERT OR IGNORE INTO tracked VALUES (?)", [(h,) for h in hosts])
    conn.commit()


# ---------------------------------------------------------------- snapshots
def open_snapshot(conn, now):
    """Return (id, resumed): the unfinished snapshot started within RESUME_HOURS, else a new one. Commits.

    Older unfinished snapshots are deleted with their rows.
    The check and the insert are one write transaction, so two processes starting together do not both insert.
    """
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
    """Drop the pages, site rows and findings of every host not in `hosts` from a snapshot. Commits.

    Findings with the host "" belong to no site and stay.
    """
    keep = ", ".join("?" for _ in hosts)
    for table in ("page", "site", "finding"):
        conn.execute(
            f"DELETE FROM {table} WHERE snapshot_id=? AND host != '' AND host NOT IN ({keep})",
            (snap, *hosts),
        )
    conn.commit()


def last_hosts(conn):
    """The hosts with a site row in the latest finished snapshot."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT host FROM site WHERE snapshot_id=(SELECT max(id) FROM snapshot WHERE finished IS NOT NULL) "
            "ORDER BY host"
        )
    ]


def inspect_calls(conn, day, prop):
    """How many Google URL inspections the property had on `day`, answered or failed, in any snapshot."""
    row = conn.execute(
        "SELECT calls FROM inspect_calls WHERE day=? AND property=?", (day, prop)
    ).fetchone()
    return row[0] if row else 0


def count_inspect_call(conn, day, prop):
    """Count one more inspection call of the property on `day`. The caller commits."""
    conn.execute(
        "INSERT INTO inspect_calls VALUES (?, ?, 1) "
        "ON CONFLICT(day, property) DO UPDATE SET calls=calls+1",
        (day, prop),
    )


def calls_left(conn, day, prop, budget):
    """The inspection calls left of `budget` for the property on `day`, never below 0."""
    return max(budget - inspect_calls(conn, day, prop), 0)


def finish_snapshot(conn, snap, now):
    conn.execute("UPDATE snapshot SET finished=? WHERE id=?", (now, snap))
    conn.commit()


def site_snapshot(conn, host, before):
    """The id of the latest snapshot before `before` that has a site row for the host, else None."""
    return conn.execute(
        "SELECT max(snapshot_id) FROM site WHERE host=? AND snapshot_id<?",
        (host, before),
    ).fetchone()[0]


# ---------------------------------------------------------------- pages
def set_pages(conn, snap, host, urls):
    """Set the pages of a host in a snapshot from `urls`, {url: lastmod}, and return the ones the host owns.

    A new page copies the values of the URL's latest earlier row. A page already in the snapshot keeps its values.
    A page no longer in `urls` is dropped, and a URL that another host already has stays with that host.
    """
    taken = {
        r[0]
        for r in conn.execute(
            "SELECT url FROM page WHERE snapshot_id=? AND host!=?", (snap, host)
        )
    }
    urls = {u: lm for u, lm in urls.items() if u not in taken}

    cols = ", ".join(VALUES)
    for url, lastmod in urls.items():
        conn.execute(
            f"INSERT OR IGNORE INTO page(snapshot_id, url, host, lastmod, {cols}) "
            f"SELECT ?, url, ?, ?, {cols} FROM page WHERE url=? AND snapshot_id<? "
            "ORDER BY snapshot_id DESC LIMIT 1",
            (snap, host, lastmod, url, snap),
        )

        conn.execute(
            "INSERT OR IGNORE INTO page(snapshot_id, url, host, lastmod) VALUES (?, ?, ?, ?)",
            (snap, url, host, lastmod),
        )
        conn.execute(
            "UPDATE page SET host=?, lastmod=? WHERE snapshot_id=? AND url=?",
            (host, lastmod, snap, url),
        )

    for (url,) in conn.execute(
        "SELECT url FROM page WHERE snapshot_id=? AND host=?", (snap, host)
    ).fetchall():
        if url not in urls:
            conn.execute("DELETE FROM page WHERE snapshot_id=? AND url=?", (snap, url))

    return urls


def update_page(conn, snap, url, **values):
    """Set columns of one page row; the names must be in VALUES or be lastmod."""
    bad = set(values) - set(VALUES) - {"lastmod"}
    if bad:
        raise ValueError(f"not page columns: {', '.join(sorted(bad))}")

    conn.execute(
        f"UPDATE page SET {', '.join(k + '=?' for k in values)} WHERE snapshot_id=? AND url=?",
        (*values.values(), snap, url),
    )


def snapshots(conn):
    """Every snapshot as a dict with id, started and finished, newest first."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT id, started, finished FROM snapshot ORDER BY id DESC"
        )
    ]


def finished_snapshots(conn):
    """The finished snapshots as dicts, newest first."""
    return [x for x in snapshots(conn) if x["finished"]]


def pages(conn, snap, hosts=None):
    """The page rows of a snapshot as dicts ordered by URL, limited to `hosts` when given."""
    rows = conn.execute("SELECT * FROM page WHERE snapshot_id=? ORDER BY url", (snap,))
    return [dict(r) for r in rows if hosts is None or r["host"] in hosts]


def page_history(conn, url):
    """Return the page rows and the findings of a URL, each as a dict by snapshot id.

    The findings are those whose place is the URL, with their actions in the current spelling.
    """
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
    """The page count of each host in the latest finished snapshot."""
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
    """The data of each site row of a snapshot, by host."""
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
    """Whether the snapshot has a site row for the host; page rows alone do not count."""
    return get_site(conn, snap, host) is not None


# Renamed commands as (old, current) pairs. Stored actions are rewritten from old to current, as whole words
# and in this order, whenever findings are read. Add a pair when a command is renamed; tests/test_cli.py checks the pairs.
OLD_COMMANDS = (
    ("searchvis", "indexwatch"),
    (
        "indexwatch google index",
        "indexwatch sync",
    ),
    ("indexwatch visibility", "indexwatch status"),
    ("indexwatch report", "indexwatch issues"),
    ("indexwatch audit", "indexwatch check"),
    ("indexwatch lastmod", "indexwatch check"),
)


def current_action(text):
    """The action text with renamed commands in their current spelling."""
    for old, current in OLD_COMMANDS:
        text = re.sub(rf"\b{re.escape(old)}\b", current, text)
    return text


def get_findings(conn, snap, host=None, source=None):
    """The findings of a snapshot as dicts: the keys of FINDING_KEYS plus any extra keys stored with the finding.

    The action text is returned with renamed commands in their current spelling.
    """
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
    """Replace the findings of one host in a snapshot; the host "" holds findings tied to no site."""
    conn.execute("DELETE FROM finding WHERE snapshot_id=? AND host=?", (snap, host))
    add_findings(conn, snap, host, findings)


def add_findings(conn, snap, host, findings):
    """Store findings. Keys beyond FINDING_KEYS, except `members`, are stored in `data` as JSON."""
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
    """Copy a site from the latest earlier snapshot that has it, and return that snapshot's id or None. Commits.

    The copy holds its pages, its data and its findings. The data gets `note` under "carried" and a fresh "pages" count.
    Pages the snapshot already had for the host are replaced.
    """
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
    """Keep the answer Google gave for the URL on `day`. A second answer on the same day replaces the first.

    The caller commits.
    """
    conn.execute(
        "INSERT OR REPLACE INTO inspection VALUES (?, ?, ?, ?)",
        (url, day, prop, json.dumps(answer, default=str)),
    )


def answers(conn, keys):
    """The stored answers for the (url, day) keys, by URL; keys with no answer are left out.

    When two keys share a URL, the later one wins.
    """
    keys, found = list(keys), {}
    for i in range(0, len(keys), ANSWER_BATCH):
        chunk = keys[i : i + ANSWER_BATCH]
        rows = conn.execute(
            "SELECT url, day, answer FROM inspection WHERE (url, day) IN (VALUES "
            + ", ".join(["(?, ?)"] * len(chunk))
            + ")",
            [x for key in chunk for x in key],
        )

        stored = {(url, day): answer for url, day, answer in rows}
        for key in chunk:
            if key in stored:
                found[key[0]] = json.loads(stored[key])

    return found


# ---------------------------------------------------------------- URLs Google knows outside the sitemaps
def note_urls(conn, prop, rows, day):
    """Remember URLs of the property from `rows`, (url, host, source, impressions) tuples. The caller commits.

    A known URL gets last_seen set to `day`, keeps the most trusted source, and takes the impressions when the row has them.
    A new URL is ignored once the property has DISCOVER_MAX of them, unless its source is an import.
    Import rows are exempt: a person's own export is bounded by its size, and a URL not kept could never be marked as asked.
    """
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
        elif n < DISCOVER_MAX or source == "import":
            conn.execute(
                "INSERT INTO known_url(property, url, host, source, first_seen, last_seen, impressions) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (prop, url, host, source, day, day, impressions),
            )
            n += 1


def known_urls(conn, prop=None, hosts=None):
    """The known URLs as dicts ordered by property and URL, limited to `prop` and `hosts` when given."""
    rows = conn.execute(
        "SELECT * FROM known_url WHERE property=coalesce(?, property) ORDER BY property, url",
        (prop,),
    )
    return [dict(r) for r in rows if hosts is None or r["host"] in hosts]


def url_checked(conn, prop, url, day):
    """Mark the known URL as answered by Google on `day`. The caller commits."""
    conn.execute(
        "UPDATE known_url SET checked=?, tried=? WHERE property=? AND url=?",
        (day, day, prop, url),
    )


def url_tried(conn, prop, url, day):
    """Mark the known URL as tried, without an answer, on `day`. The caller commits."""
    conn.execute(
        "UPDATE known_url SET tried=? WHERE property=? AND url=?", (day, prop, url)
    )


# ---------------------------------------------------------------- Search Console reports
def report_dict(row):
    d = dict(row)
    d["chart"] = json.loads(d["chart"])
    return d


def add_report(conn, meta, rows, urls):
    """Store an imported report and return its id, or None when a report with the same digest exists. The caller commits.

    `meta` has the columns of the report table, `rows` are dicts for report_row, and `urls` are (url, last_crawled) pairs.
    """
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
    """The stored report with this digest as a dict, or None."""
    row = conn.execute("SELECT * FROM report WHERE digest=?", (digest,)).fetchone()
    return report_dict(row) if row else None


def reports(conn, prop=None, kind=None):
    """The stored reports as dicts, newest export first, limited to `prop` and `kind` when given."""
    rows = conn.execute(
        "SELECT * FROM report WHERE property=coalesce(?, property) AND kind=coalesce(?, kind) "
        "ORDER BY exported DESC, id DESC",
        (prop, kind),
    )
    return [report_dict(r) for r in rows]


def report_rows(conn, rid):
    """The reason rows of a report, in file order."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT reason, source, validation, pages, critical FROM report_row "
            "WHERE report_id=? ORDER BY rowid",
            (rid,),
        )
    ]


def report_urls(conn, rid):
    """The example URLs of a report as dicts with url and last_crawled, ordered by URL."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT url, last_crawled FROM report_url WHERE report_id=? ORDER BY url",
            (rid,),
        )
    ]
