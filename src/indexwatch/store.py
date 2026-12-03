"""The history database: one SQLite file holding the snapshots that `sync` takes.

A leaf module: it knows nothing of cli. Plain functions and SQL; the caller decides
when to commit, except where a function says it commits.
"""

import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

BUSY_SECONDS = (
    30  # how long a second indexwatch waits for the writer before "database is locked"
)
RESUME_HOURS = 24  # an unfinished snapshot older than this is not continued

VERSION = (
    1  # PRAGMA user_version; when the tables change, bump it and migrate in open_db
)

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
)
PAGE_COLS = ("snapshot_id", "url", "host", "lastmod", *VALUES)

# what one Google lookup of a URL makes (its place is the URL without the scheme); the sitemap findings are not
URL_GOOGLE = "source='Google' AND code NOT LIKE 'google-sitemap-%'"

SCHEMA = """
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
    action      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS finding_snapshot ON finding(snapshot_id, host);
PRAGMA user_version = 1;
COMMIT;
"""


class StoreError(Exception):
    """The database cannot be used: a file problem, or written by a newer version."""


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
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise StoreError(
                    f"{path} has schema version {version}; this indexwatch knows {VERSION}"
                )
            if version == 0:
                conn.executescript(SCHEMA)
        except BaseException:
            conn.close()
            raise
    except (OSError, sqlite3.Error) as e:
        raise StoreError(f"cannot open the history database in {folder}: {e}") from e
    return conn


def open_ro(folder):
    """Open <folder>/history.db for reading only: nothing is created or changed. A missing (or empty) database
    reads as one with no snapshot, held in memory. A folder that cannot be written to is read as it is
    (immutable) when SQLite cannot open the WAL files there."""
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
        try:
            conn = sqlite3.connect(f"file:{quote(str(path))}?{options}", uri=True)
        except sqlite3.Error as e:
            error = e
            continue
        try:
            conn.row_factory = sqlite3.Row
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise StoreError(
                    f"{path} has schema version {version}; this indexwatch knows {VERSION}"
                )
            if version == 0:
                conn.close()
                return empty()
            conn.execute("SELECT 1 FROM snapshot LIMIT 1")
            return conn
        except sqlite3.Error as e:
            error = e
            conn.close()
        except BaseException:
            conn.close()
            raise
    raise StoreError(f"cannot open the history database in {folder}: {error}")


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
        "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ?, ?)", (now, f"-{RESUME_HOURS} hours")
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


def inspected_by_host(conn, day):
    """{host: number of different URLs with a Google inspection dated `day`}, in any snapshot (the Search Console
    daily limit is per property, and a property covers hosts)."""
    return dict(
        conn.execute(
            "SELECT host, count(DISTINCT url) FROM page WHERE g_checked=? GROUP BY host",
            (day,),
        ).fetchall()
    )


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
    for url, lastmod in urls.items():
        copied = conn.execute(
            f"INSERT OR IGNORE INTO page(snapshot_id, url, host, lastmod, {cols}) "
            f"SELECT ?, url, ?, ?, {cols} FROM page WHERE url=? AND snapshot_id<? "
            "ORDER BY snapshot_id DESC LIMIT 1",
            (snap, host, lastmod, url, snap),
        ).rowcount
        if copied:
            conn.execute(
                "INSERT INTO finding SELECT ?, code, severity, source, ?, place, finding, action FROM finding "
                "WHERE snapshot_id=(SELECT max(snapshot_id) FROM page WHERE url=? AND snapshot_id<?) "
                f"AND place=? AND {URL_GOOGLE}",
                (snap, host, url, snap, url.split("://", 1)[-1]),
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
    return bool(
        conn.execute(
            "SELECT 1 FROM site WHERE snapshot_id=? AND host=?", (snap, host)
        ).fetchone()
    )


def get_findings(conn, snap, host=None, source=None):
    """Findings of a snapshot as dicts with the keys fnd() makes (code, severity, source, where, finding, action)."""
    rows = conn.execute(
        "SELECT code, severity, source, place AS 'where', finding, action FROM finding "
        "WHERE snapshot_id=? AND host=coalesce(?, host) AND source=coalesce(?, source) ORDER BY rowid",
        (snap, host, source),
    )
    return [dict(r) for r in rows]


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
    conn.executemany(
        "INSERT INTO finding VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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
