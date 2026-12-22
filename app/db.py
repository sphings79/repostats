"""Storage for the collected numbers.

Everything lands in one SQLite file. Daily values are keyed by (repo, metric,
day) so a collection run can be repeated without creating duplicates — which
matters because the traffic endpoints always return the last fourteen days at
once, and re-writing them is how gaps heal after downtime.
"""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS repo (
    full_name     TEXT PRIMARY KEY,
    id            INTEGER,
    name          TEXT NOT NULL,
    description   TEXT,
    private       INTEGER NOT NULL DEFAULT 0,
    fork          INTEGER NOT NULL DEFAULT 0,
    archived      INTEGER NOT NULL DEFAULT 0,
    language      TEXT,
    license       TEXT,
    topics        TEXT,
    homepage      TEXT,
    created_at    TEXT,
    pushed_at     TEXT,
    tracked       INTEGER NOT NULL DEFAULT 0,
    ha_domain     TEXT,
    ha_former_domains TEXT,
    last_seen     TEXT
);

CREATE TABLE IF NOT EXISTS snapshot (
    full_name     TEXT NOT NULL,
    taken_at      TEXT NOT NULL,
    stars         INTEGER,
    forks         INTEGER,
    watchers      INTEGER,
    open_issues   INTEGER,
    open_prs      INTEGER,
    closed_issues INTEGER,
    merged_prs    INTEGER,
    size_kb       INTEGER,
    contributors  INTEGER,
    commits       INTEGER,
    releases      INTEGER,
    downloads     INTEGER,
    ha_installs   INTEGER,
    ci_runs       INTEGER,
    ci_success    INTEGER,
    ci_rate       INTEGER,
    ci_seconds    INTEGER,
    ci_last       TEXT,
    PRIMARY KEY (full_name, taken_at)
);

CREATE TABLE IF NOT EXISTS daily (
    full_name  TEXT NOT NULL,
    day        TEXT NOT NULL,
    metric     TEXT NOT NULL,
    value      INTEGER NOT NULL,
    PRIMARY KEY (full_name, day, metric)
);

CREATE TABLE IF NOT EXISTS referrer (
    full_name  TEXT NOT NULL,
    day        TEXT NOT NULL,
    source     TEXT NOT NULL,
    views      INTEGER NOT NULL,
    uniques    INTEGER NOT NULL,
    PRIMARY KEY (full_name, day, source)
);

CREATE TABLE IF NOT EXISTS popular_path (
    full_name  TEXT NOT NULL,
    day        TEXT NOT NULL,
    path       TEXT NOT NULL,
    title      TEXT,
    views      INTEGER NOT NULL,
    uniques    INTEGER NOT NULL,
    PRIMARY KEY (full_name, day, path)
);

CREATE TABLE IF NOT EXISTS release_asset (
    full_name  TEXT NOT NULL,
    tag        TEXT NOT NULL,
    asset      TEXT NOT NULL,
    downloads  INTEGER NOT NULL,
    published  TEXT,
    PRIMARY KEY (full_name, tag, asset)
);

-- One row whenever a file's download count changes, so a change can be
-- measured against any earlier moment without keeping a row per run.
CREATE TABLE IF NOT EXISTS release_asset_history (
    full_name  TEXT NOT NULL,
    tag        TEXT NOT NULL,
    asset      TEXT NOT NULL,
    taken_at   TEXT NOT NULL,
    downloads  INTEGER NOT NULL,
    PRIMARY KEY (full_name, tag, asset, taken_at)
);

CREATE TABLE IF NOT EXISTS issue (
    full_name  TEXT NOT NULL,
    number     INTEGER NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,
    author     TEXT,
    labels     TEXT,
    comments   INTEGER,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (full_name, number)
);

CREATE TABLE IF NOT EXISTS pull_request (
    full_name  TEXT NOT NULL,
    number     INTEGER NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,
    author     TEXT,
    labels     TEXT,
    draft      INTEGER NOT NULL DEFAULT 0,
    is_bot     INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT,
    PRIMARY KEY (full_name, number)
);

-- What was on screen when an item was last marked as seen, so the lists can
-- say what has changed since. comments is NULL for rows taken over from a
-- version that did not count them: the first count is adopted, not reported.
CREATE TABLE IF NOT EXISTS item_seen (
    kind      TEXT NOT NULL,
    full_name TEXT NOT NULL,
    number    INTEGER NOT NULL,
    seen_at   TEXT NOT NULL,
    comments  INTEGER,
    labels    TEXT,
    draft     INTEGER,
    PRIMARY KEY (kind, full_name, number)
);

-- Items put out of sight one by one. until_updated_at set means "until
-- something happens"; NULL means for good.
CREATE TABLE IF NOT EXISTS item_hidden (
    kind             TEXT NOT NULL,
    full_name        TEXT NOT NULL,
    number           INTEGER NOT NULL,
    until_updated_at TEXT,
    PRIMARY KEY (kind, full_name, number)
);

-- What was last reported about an item, so one reply or one long wait is
-- told once: marker is the moment of the reply, or the start of the wait.
CREATE TABLE IF NOT EXISTS notify_item (
    event     TEXT NOT NULL,
    full_name TEXT NOT NULL,
    number    INTEGER NOT NULL,
    marker    TEXT NOT NULL,
    PRIMARY KEY (event, full_name, number)
);

-- What the notifications have already looked at: kind is 'issue' or 'pull'
-- (one row per open item), or 'repo' (number 0) for a repository whose
-- items have been taken in, so a newly followed one does not flood.
CREATE TABLE IF NOT EXISTS notify_seen (
    kind      TEXT NOT NULL,
    full_name TEXT NOT NULL,
    number    INTEGER NOT NULL,
    PRIMARY KEY (kind, full_name, number)
);

CREATE TABLE IF NOT EXISTS ha_version (
    full_name TEXT NOT NULL,
    version   TEXT NOT NULL,
    installs  INTEGER NOT NULL,
    mine      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (full_name, version)
);

CREATE TABLE IF NOT EXISTS run (
    started_at  TEXT PRIMARY KEY,
    finished_at TEXT,
    kind        TEXT,
    repos       INTEGER,
    ok          INTEGER,
    note        TEXT
);

CREATE TABLE IF NOT EXISTS account (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    name       TEXT NOT NULL,
    secret     TEXT NOT NULL,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS baseline (
    scope      TEXT NOT NULL,
    metric     TEXT NOT NULL,
    base_value REAL NOT NULL,
    last_value REAL NOT NULL,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (scope, metric)
);

CREATE TABLE IF NOT EXISTS setting (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS daily_lookup ON daily (full_name, metric, day);
CREATE INDEX IF NOT EXISTS snapshot_lookup ON snapshot (full_name, taken_at);
"""

_TABLES = {"issue": "issue", "pull": "pull_request"}

_local = threading.local()


class Database:
    """A thin wrapper; one connection per thread, WAL so reads never block."""

    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.executescript(SCHEMA)
        self._migrate()
        self._seed_seen()

    def _seed_seen(self) -> None:
        """Take what is listed today as already seen, once.

        Without it the first run after an update would flag every open item
        as new.
        """
        if self.setting("items_seeded"):
            return
        with self.connect() as con:
            now = _now()
            con.execute(
                """INSERT OR IGNORE INTO item_seen
                   SELECT 'issue', full_name, number, ?, comments, labels, NULL
                   FROM issue""", (now,))
            con.execute(
                """INSERT OR IGNORE INTO item_seen
                   SELECT 'pull', full_name, number, ?, NULL, labels, draft
                   FROM pull_request""", (now,))
        self.set_setting("items_seeded", "1")

    def _migrate(self) -> None:
        """Add columns that newer versions introduced.

        The file outlives the code, so a column added later has to reach an
        existing database as well.
        """
        wanted = {
            "repo": {"id": "INTEGER", "ha_former_domains": "TEXT"},
            "baseline": {"base_at": "TEXT"},
            "issue": {
                "last_comment_at": "TEXT", "last_comment_by": "TEXT",
                "activity_at": "TEXT", "state": "TEXT DEFAULT 'open'",
                "closed_at": "TEXT",
            },
            "pull_request": {
                "ci_state": "TEXT", "review_state": "TEXT",
                "mergeable_state": "TEXT", "detail_at": "TEXT",
                "comments": "INTEGER",
                "last_comment_at": "TEXT", "last_comment_by": "TEXT",
                "activity_at": "TEXT", "state": "TEXT DEFAULT 'open'",
                "closed_at": "TEXT",
            },
            "snapshot": {
                "ci_runs": "INTEGER", "ci_success": "INTEGER", "ci_rate": "INTEGER",
                "ci_seconds": "INTEGER", "ci_last": "TEXT",
                "ha_installs_total": "INTEGER",
            },
        }
        with self.connect() as con:
            for table, columns in wanted.items():
                have = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in have:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            # GitHub's id outlives a rename, the name does not. NULLs may repeat,
            # so repositories not matched to an id yet do not collide.
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS repo_github_id ON repo (id)")

    def _conn(self) -> sqlite3.Connection:
        con = getattr(_local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            _local.con = con
        return con

    @contextmanager
    def connect(self):
        con = self._conn()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise

    # ---- the one account -------------------------------------------------

    def account(self):
        with self.connect() as con:
            return con.execute("SELECT * FROM account WHERE id = 1").fetchone()

    def write_account(self, name: str, secret: str) -> None:
        with self.connect() as con:
            con.execute("INSERT INTO account (id, name, secret, changed_at)"
                        " VALUES (1, ?, ?, ?)"
                        " ON CONFLICT (id) DO UPDATE SET"
                        " name = excluded.name, secret = excluded.secret,"
                        " changed_at = excluded.changed_at",
                        (name, secret, _now()))

    # ---- what a tile looked like last time -------------------------------

    def baselines(self, scope: str) -> dict[str, sqlite3.Row]:
        """The marks for one page: the overview, or a single repository."""
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM baseline WHERE scope = ?", (scope,)).fetchall()
        return {row["metric"]: row for row in rows}

    def write_baselines(self, scope: str, marks: dict[str, tuple[float, float]]) -> None:
        """Move the marks on: metric -> (value to compare against, value now).

        base_at is the moment the comparison value stood: when the mark moves
        on, that is when the previous value was recorded.
        """
        now = _now()
        with self.connect() as con:
            con.executemany(
                "INSERT INTO baseline (scope, metric, base_value, last_value, changed_at, base_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (scope, metric) DO UPDATE SET"
                " base_at = CASE WHEN excluded.base_value != excluded.last_value"
                "                THEN baseline.changed_at ELSE excluded.changed_at END,"
                " base_value = excluded.base_value,"
                " last_value = excluded.last_value,"
                " changed_at = excluded.changed_at",
                [(scope, metric, base, last, now, now)
                 for metric, (base, last) in marks.items()])

    def setting(self, name: str, default: str = "") -> str:
        with self.connect() as con:
            row = con.execute(
                "SELECT value FROM setting WHERE name = ?", (name,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, name: str, value: str) -> None:
        with self.connect() as con:
            con.execute("INSERT INTO setting (name, value) VALUES (?, ?)"
                        " ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                        (name, value))

    # ---- writes ----------------------------------------------------------

    def upsert_repo(self, repo: dict) -> None:
        """Store a repository, following it if it was renamed.

        The row is matched on GitHub's id first. Only a repository whose id is
        not known yet is matched on its name, which is how rows from before
        the id was stored pick it up.
        """
        with self.connect() as con:
            known = con.execute(
                "SELECT full_name FROM repo WHERE id = ?", (repo["id"],)).fetchone()
            if known and known["full_name"] != repo["full_name"]:
                self._rename(con, known["full_name"], repo["full_name"])

            con.execute(
                """
                INSERT INTO repo (full_name, id, name, description, private, fork,
                                  archived, language, license, topics, homepage,
                                  created_at, pushed_at, last_seen)
                VALUES (:full_name, :id, :name, :description, :private, :fork,
                        :archived, :language, :license, :topics, :homepage,
                        :created_at, :pushed_at, :last_seen)
                ON CONFLICT(full_name) DO UPDATE SET
                    id=excluded.id,
                    name=excluded.name,
                    description=excluded.description,
                    private=excluded.private,
                    fork=excluded.fork,
                    archived=excluded.archived,
                    language=excluded.language,
                    license=excluded.license,
                    topics=excluded.topics,
                    homepage=excluded.homepage,
                    pushed_at=excluded.pushed_at,
                    last_seen=excluded.last_seen
                """,
                {**repo, "last_seen": _now()},
            )

    _BY_NAME = ("snapshot", "daily", "referrer", "popular_path", "release_asset",
                "issue", "pull_request", "ha_version", "release_asset_history",
                "notify_seen")

    def _rename(self, con, old: str, new: str) -> None:
        """Carry everything stored under the old name over to the new one.

        A row already sitting under the new name is a placeholder that an
        earlier run created when it met the repository as a stranger; the
        history being moved wins over it.
        """
        con.execute("DELETE FROM repo WHERE full_name = ?", (new,))
        for table in self._BY_NAME:
            con.execute(f"DELETE FROM {table} WHERE full_name = ?", (new,))
            con.execute(f"UPDATE {table} SET full_name = ? WHERE full_name = ?", (new, old))
        con.execute("DELETE FROM baseline WHERE scope = ?", (new,))
        con.execute("UPDATE baseline SET scope = ? WHERE scope = ?", (new, old))
        con.execute("UPDATE repo SET full_name = ? WHERE full_name = ?", (new, old))

    def without_id(self) -> list[str]:
        """Names of the repositories GitHub's id is not known for yet."""
        with self.connect() as con:
            return [row["full_name"] for row in con.execute(
                "SELECT full_name FROM repo WHERE id IS NULL")]

    def set_repo_id(self, full_name: str, github_id: int) -> None:
        with self.connect() as con:
            con.execute("UPDATE repo SET id = ? WHERE full_name = ?", (github_id, full_name))

    def set_tracked(self, full_names: list[str]) -> None:
        with self.connect() as con:
            con.execute("UPDATE repo SET tracked = 0")
            for name in full_names:
                con.execute("UPDATE repo SET tracked = 1 WHERE full_name = ?", (name,))

    def set_tracked_one(self, full_name: str, tracked: bool) -> None:
        """Follow or stop following one repository, leaving the rest alone."""
        with self.connect() as con:
            con.execute("UPDATE repo SET tracked = ? WHERE full_name = ?",
                        (1 if tracked else 0, full_name))

    def set_ha_domain(self, full_name: str, domain: str | None) -> None:
        """Store the integration domain, remembering the ones it replaces.

        Installations that have not updated yet still report the old domain.
        """
        with self.connect() as con:
            row = con.execute(
                "SELECT ha_domain, ha_former_domains FROM repo WHERE full_name = ?",
                (full_name,)).fetchone()
            if not row:
                return
            former = [d for d in (row["ha_former_domains"] or "").split(",") if d]
            if row["ha_domain"] and row["ha_domain"] not in former:
                former.append(row["ha_domain"])
            former = [d for d in former if d != domain]
            con.execute(
                "UPDATE repo SET ha_domain = ?, ha_former_domains = ? WHERE full_name = ?",
                (domain or None, ",".join(former) or None, full_name))

    def write_snapshot(self, full_name: str, values: dict) -> None:
        cols = ["stars", "forks", "watchers", "open_issues", "open_prs",
                "closed_issues", "merged_prs", "size_kb", "contributors",
                "commits", "releases", "downloads", "ha_installs",
                "ha_installs_total",
                "ci_runs", "ci_success", "ci_rate", "ci_seconds", "ci_last"]
        row = {c: values.get(c) for c in cols}
        row["full_name"] = full_name
        row["taken_at"] = _now()
        with self.connect() as con:
            con.execute(
                f"""INSERT OR REPLACE INTO snapshot
                    (full_name, taken_at, {', '.join(cols)})
                    VALUES (:full_name, :taken_at, {', '.join(':' + c for c in cols)})""",
                row,
            )

    def write_daily(self, full_name: str, metric: str, points: list[tuple[str, int]]) -> None:
        with self.connect() as con:
            con.executemany(
                """INSERT INTO daily (full_name, day, metric, value)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(full_name, day, metric) DO UPDATE SET
                       value = MAX(excluded.value, daily.value)""",
                [(full_name, day, metric, value) for day, value in points],
            )

    def write_referrers(self, full_name: str, rows: list[dict]) -> None:
        today = date.today().isoformat()
        with self.connect() as con:
            con.executemany(
                """INSERT OR REPLACE INTO referrer (full_name, day, source, views, uniques)
                   VALUES (?, ?, ?, ?, ?)""",
                [(full_name, today, r["referrer"], r["count"], r["uniques"]) for r in rows],
            )

    def write_paths(self, full_name: str, rows: list[dict]) -> None:
        today = date.today().isoformat()
        with self.connect() as con:
            con.executemany(
                """INSERT OR REPLACE INTO popular_path
                   (full_name, day, path, title, views, uniques)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(full_name, today, r["path"], r.get("title"), r["count"], r["uniques"])
                 for r in rows],
            )

    def write_assets(self, full_name: str, rows: list[tuple]) -> None:
        with self.connect() as con:
            # The value stored before this run is what the history starts from
            # for files that predate it, stamped with when it was last seen.
            seen = con.execute(
                "SELECT MAX(taken_at) AS t FROM snapshot WHERE full_name = ?",
                (full_name,)).fetchone()["t"] or _now()
            before = {(r["tag"], r["asset"]): r["downloads"] for r in con.execute(
                "SELECT tag, asset, downloads FROM release_asset WHERE full_name = ?",
                (full_name,))}
            last = {(r["tag"], r["asset"]): r["downloads"] for r in con.execute(
                """SELECT h.tag, h.asset, h.downloads FROM release_asset_history h
                   JOIN (SELECT tag, asset, MAX(taken_at) AS t FROM release_asset_history
                         WHERE full_name = ? GROUP BY tag, asset) m
                     ON m.tag = h.tag AND m.asset = h.asset AND m.t = h.taken_at
                   WHERE h.full_name = ?""", (full_name, full_name))}
            now = _now()
            history = []
            for tag, asset, downloads, _published in rows:
                key = (tag, asset)
                if key not in last and key in before:
                    history.append((full_name, tag, asset, seen, before[key]))
                    last[key] = before[key]
                if last.get(key) != downloads:
                    history.append((full_name, tag, asset, now, downloads))
            con.executemany(
                "INSERT OR REPLACE INTO release_asset_history VALUES (?, ?, ?, ?, ?)",
                history)
            con.executemany(
                """INSERT OR REPLACE INTO release_asset
                   (full_name, tag, asset, downloads, published)
                   VALUES (?, ?, ?, ?, ?)""",
                [(full_name, *r) for r in rows],
            )

    def assets_first(self, full_name: str | None = None) -> dict[tuple, tuple[str, int]]:
        """The oldest recorded download count of every release file, with when.

        What a comparison falls back on when the history does not reach as
        far back as the moment asked for."""
        sql = """SELECT h.full_name, h.tag, h.asset, h.taken_at, h.downloads
                 FROM release_asset_history h
                 JOIN (SELECT full_name, tag, asset, MIN(taken_at) AS t
                       FROM release_asset_history{where}
                       GROUP BY full_name, tag, asset) m
                   ON m.full_name = h.full_name AND m.tag = h.tag
                  AND m.asset = h.asset AND m.t = h.taken_at"""
        where, params = ("", ()) if not full_name else (" WHERE full_name = ?", (full_name,))
        with self.connect() as con:
            rows = con.execute(sql.format(where=where), params).fetchall()
        return {(r["full_name"], r["tag"], r["asset"]): (r["taken_at"], r["downloads"])
                for r in rows}

    def assets_at(self, moment: str, full_name: str | None = None) -> dict[tuple, int]:
        """Download count of every release file as it stood at a moment.

        Files without a recorded value at or before it are missing from the
        result; the history only goes back as far as it has been kept.
        """
        sql = """SELECT h.full_name, h.tag, h.asset, h.downloads
                 FROM release_asset_history h
                 JOIN (SELECT full_name, tag, asset, MAX(taken_at) AS t
                       FROM release_asset_history WHERE taken_at <= ?{where}
                       GROUP BY full_name, tag, asset) m
                   ON m.full_name = h.full_name AND m.tag = h.tag
                  AND m.asset = h.asset AND m.t = h.taken_at"""
        params: tuple = (moment,)
        where = ""
        if full_name:
            where, params = " AND full_name = ?", (moment, full_name)
        with self.connect() as con:
            rows = con.execute(sql.format(where=where), params).fetchall()
        return {(r["full_name"], r["tag"], r["asset"]): r["downloads"] for r in rows}

    def write_ha_versions(self, full_name: str, rows: list[tuple[str, int, bool]]) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM ha_version WHERE full_name = ?", (full_name,))
            con.executemany(
                """INSERT OR REPLACE INTO ha_version (full_name, version, installs, mine)
                   VALUES (?, ?, ?, ?)""",
                [(full_name, v, n, 1 if mine else 0) for v, n, mine in rows])

    def ha_versions(self, full_name: str) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT version, installs, mine FROM ha_version
                   WHERE full_name = ? ORDER BY mine DESC, installs DESC""",
                (full_name,)).fetchall()

    # ---- open issues and pull requests -----------------------------------

    def items_to_check(self, kind: str, full_name: str, rows: list[dict]) -> list[int]:
        """Numbers whose comments have to be read again.

        An item is worth the extra calls only when it was touched since they
        were last read; GitHub moves updated_at on every comment and label.
        """
        table = _TABLES[kind]
        with self.connect() as con:
            known = {r["number"]: r["activity_at"] for r in con.execute(
                f"SELECT number, activity_at FROM {table}"
                " WHERE full_name = ? AND state = 'open'",
                (full_name,))}
        return [r["number"] for r in rows
                if known.get(r["number"]) != r.get("updated_at")]

    def sync_items(self, kind: str, full_name: str, rows: list[dict],
                   activity: dict[int, dict]) -> list[int]:
        """Bring the stored open items in line with what GitHub lists.

        Items that vanished are kept for a while as closed, so the page can
        say so until they are marked as seen. Returns their numbers.
        activity maps a number to what its comments say; an item without an
        entry keeps what it had.
        """
        table = _TABLES[kind]
        now = _now()
        with self.connect() as con:
            before = {r["number"]: r for r in con.execute(
                f"SELECT * FROM {table} WHERE full_name = ? AND state = 'open'",
                (full_name,))}
            listed = set()
            for row in rows:
                number = row["number"]
                listed.add(number)
                old = before.get(number)
                found = activity.get(number)
                keep = (old["ci_state"], old["review_state"], old["mergeable_state"],
                        old["detail_at"]) if old is not None and kind == "pull" \
                    else (None, None, None, None)
                if found is not None and kind == "pull" and "review" in found:
                    keep = (keep[0], found["review"], keep[2], keep[3])
                if found is not None:
                    comments, at, by, checked = (found["count"], found["last_at"],
                                                 found["last_by"], row.get("updated_at"))
                elif old is not None:
                    comments, at, by, checked = (old["comments"], old["last_comment_at"],
                                                 old["last_comment_by"], old["activity_at"])
                else:
                    comments, at, by, checked = row.get("comments", 0), None, None, None
                if kind == "issue":
                    comments = row.get("comments", comments)
                user = row.get("user") or {}
                labels = ",".join(l["name"] for l in row.get("labels", []))
                if kind == "issue":
                    con.execute(
                        """INSERT OR REPLACE INTO issue
                           (full_name, number, title, url, author, labels, comments,
                            created_at, updated_at, last_comment_at, last_comment_by,
                            activity_at, state, closed_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL)""",
                        (full_name, number, row["title"], row["html_url"],
                         user.get("login"), labels, comments, row.get("created_at"),
                         row.get("updated_at"), at, by, checked))
                else:
                    con.execute(
                        """INSERT OR REPLACE INTO pull_request
                           (full_name, number, title, url, author, labels, draft, is_bot,
                            created_at, updated_at, comments, last_comment_at,
                            last_comment_by, activity_at, state, closed_at,
                            ci_state, review_state, mergeable_state, detail_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL,
                                   ?, ?, ?, ?)""",
                        (full_name, number, row["title"], row["html_url"],
                         user.get("login"), labels, 1 if row.get("draft") else 0,
                         1 if user.get("type") == "Bot" else 0,
                         row.get("created_at"), row.get("updated_at"),
                         comments, at, by, checked, *keep))
            gone = sorted(set(before) - listed)
            for number in gone:
                con.execute(
                    f"""UPDATE {table} SET state = 'closed', closed_at = ?
                        WHERE full_name = ? AND number = ?""", (now, full_name, number))
            # a closed item is only worth a month of screen space
            con.execute(
                f"""DELETE FROM {table} WHERE state != 'open' AND closed_at < ?""",
                (_days_ago(30),))
        return gone

    def pulls_to_detail(self, full_name: str, rows: list[dict]) -> list[int]:
        """Pull requests whose checks and mergeability have to be read again.

        Finishing a check does not move updated_at, so a pull request with
        checks still running, or with a mergeability GitHub had not worked
        out yet, is asked about again on the next run.
        """
        with self.connect() as con:
            known = {r["number"]: r for r in con.execute(
                "SELECT number, detail_at, ci_state, mergeable_state FROM pull_request"
                " WHERE full_name = ? AND state = 'open'", (full_name,))}
        due = []
        for row in rows:
            old = known.get(row["number"])
            if (old is None or old["detail_at"] != row.get("updated_at")
                    or old["ci_state"] in (None, "pending")
                    or old["mergeable_state"] in (None, "unknown")):
                due.append(row["number"])
        return due

    def set_pull_details(self, full_name: str, number: int, ci: str,
                         mergeable_state: str, updated_at: str | None) -> None:
        with self.connect() as con:
            con.execute(
                """UPDATE pull_request SET ci_state = ?, mergeable_state = ?, detail_at = ?
                   WHERE full_name = ? AND number = ? AND state = 'open'""",
                (ci, mergeable_state, updated_at, full_name, number))

    def item_marks(self, event: str) -> dict[tuple[str, int], str]:
        with self.connect() as con:
            return {(r["full_name"], r["number"]): r["marker"] for r in con.execute(
                "SELECT * FROM notify_item WHERE event = ?", (event,))}

    def set_item_marks(self, event: str, marks: dict[tuple[str, int], str]) -> None:
        with self.connect() as con:
            con.executemany(
                "INSERT OR REPLACE INTO notify_item VALUES (?, ?, ?, ?)",
                [(event, name, number, marker) for (name, number), marker in marks.items()])

    def mark_ended(self, kind: str, full_name: str, number: int,
                   state: str, when: str | None) -> None:
        """Say how a vanished item ended: closed, or for a pull request merged."""
        table = _TABLES[kind]
        with self.connect() as con:
            con.execute(
                f"""UPDATE {table} SET state = ?, closed_at = COALESCE(?, closed_at)
                    WHERE full_name = ? AND number = ? AND state != 'open'""",
                (state, when, full_name, number))

    def issues(self, full_name: str | None = None, ended: bool = False) -> list[sqlite3.Row]:
        return self._items("issue", full_name, ended)

    def pulls(self, full_name: str | None = None, ended: bool = False) -> list[sqlite3.Row]:
        return self._items("pull", full_name, ended)

    def _items(self, kind: str, full_name: str | None, ended: bool) -> list[sqlite3.Row]:
        table = _TABLES[kind]
        sql = f"""SELECT i.* FROM {table} i
                  JOIN repo r ON r.full_name = i.full_name AND r.tracked = 1
                  WHERE COALESCE(i.state, 'open') {'!=' if ended else '='} 'open'"""
        params: tuple = ()
        if full_name:
            sql += " AND i.full_name = ?"
            params = (full_name,)
        sql += " ORDER BY i.updated_at DESC"
        with self.connect() as con:
            return con.execute(sql, params).fetchall()

    def seen_items(self, kind: str) -> dict[tuple[str, int], sqlite3.Row]:
        with self.connect() as con:
            return {(r["full_name"], r["number"]): r for r in con.execute(
                "SELECT * FROM item_seen WHERE kind = ?", (kind,))}

    def mark_seen(self, kind: str, full_name: str | None = None,
                  number: int | None = None) -> None:
        """Take the current state of one item, a repository or everything as seen.

        A closed item has nothing left to compare against and simply goes.
        """
        table = _TABLES[kind]
        where, params = "", []
        if full_name:
            where += " AND full_name = ?"
            params.append(full_name)
        if number is not None:
            where += " AND number = ?"
            params.append(number)
        draft = "draft" if kind == "pull" else "NULL"
        with self.connect() as con:
            con.execute(
                f"""INSERT OR REPLACE INTO item_seen
                    SELECT ?, full_name, number, ?, comments, labels, {draft}
                    FROM {table} WHERE COALESCE(state, 'open') = 'open'{where}""",
                (kind, _now(), *params))
            con.execute(f"DELETE FROM {table} WHERE state != 'open'{where}", params)

    def hidden_items(self, kind: str) -> dict[tuple[str, int], str | None]:
        with self.connect() as con:
            return {(r["full_name"], r["number"]): r["until_updated_at"]
                    for r in con.execute(
                        "SELECT * FROM item_hidden WHERE kind = ?", (kind,))}

    def hide_item(self, kind: str, full_name: str, number: int, until_activity: bool) -> None:
        table = _TABLES[kind]
        with self.connect() as con:
            until = None
            if until_activity:
                row = con.execute(
                    f"SELECT updated_at FROM {table} WHERE full_name = ? AND number = ?",
                    (full_name, number)).fetchone()
                until = row["updated_at"] if row else None
            con.execute("INSERT OR REPLACE INTO item_hidden VALUES (?, ?, ?, ?)",
                        (kind, full_name, number, until))

    def unhide_item(self, kind: str, full_name: str, number: int) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM item_hidden WHERE kind = ? AND full_name = ?"
                        " AND number = ?", (kind, full_name, number))

    def close_stale_runs(self) -> int:
        """Mark runs that never finished as interrupted.

        A container restart takes a running collection with it. Leaving the
        row open makes it look like a failure afterwards, which it is not.
        """
        with self.connect() as con:
            cursor = con.execute(
                """UPDATE run SET finished_at = started_at, ok = 0,
                                  note = 'interrupted'
                   WHERE finished_at IS NULL""")
            return cursor.rowcount

    def start_run(self, kind: str) -> str:
        started = _now()
        with self.connect() as con:
            con.execute("INSERT INTO run (started_at, kind) VALUES (?, ?)", (started, kind))
        return started

    def finish_run(self, started: str, repos: int, ok: bool, note: str = "") -> None:
        with self.connect() as con:
            con.execute(
                "UPDATE run SET finished_at = ?, repos = ?, ok = ?, note = ? WHERE started_at = ?",
                (_now(), repos, 1 if ok else 0, note[:500], started),
            )

    # ---- reads -----------------------------------------------------------

    def repos(self, tracked_only: bool = True) -> list[sqlite3.Row]:
        sql = "SELECT * FROM repo"
        if tracked_only:
            sql += " WHERE tracked = 1"
        sql += " ORDER BY full_name COLLATE NOCASE"
        with self.connect() as con:
            return con.execute(sql).fetchall()

    def repo(self, full_name: str) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute("SELECT * FROM repo WHERE full_name = ?", (full_name,)).fetchone()

    def latest_snapshot(self, full_name: str) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                "SELECT * FROM snapshot WHERE full_name = ? ORDER BY taken_at DESC LIMIT 1",
                (full_name,)).fetchone()

    def snapshot_at(self, full_name: str, moment: str) -> sqlite3.Row | None:
        """The last snapshot at or before a moment, or the first one there is."""
        with self.connect() as con:
            return (con.execute(
                "SELECT * FROM snapshot WHERE full_name = ? AND taken_at <= ?"
                " ORDER BY taken_at DESC LIMIT 1", (full_name, moment)).fetchone()
                or con.execute(
                "SELECT * FROM snapshot WHERE full_name = ? ORDER BY taken_at LIMIT 1",
                (full_name,)).fetchone())

    def snapshots_at(self, moment: str) -> dict[str, sqlite3.Row]:
        """snapshot_at() for every repository at once."""
        with self.connect() as con:
            rows = con.execute("""
                SELECT s.* FROM snapshot s
                JOIN (SELECT full_name,
                             COALESCE(MAX(CASE WHEN taken_at <= :m THEN taken_at END),
                                      MIN(taken_at)) AS t
                      FROM snapshot GROUP BY full_name) m
                  ON s.full_name = m.full_name AND s.taken_at = m.t
            """, {"m": moment}).fetchall()
        return {r["full_name"]: r for r in rows}

    def latest_snapshots(self) -> dict[str, sqlite3.Row]:
        with self.connect() as con:
            rows = con.execute("""
                SELECT s.* FROM snapshot s
                JOIN (SELECT full_name, MAX(taken_at) AS t FROM snapshot GROUP BY full_name) m
                  ON s.full_name = m.full_name AND s.taken_at = m.t
            """).fetchall()
        return {r["full_name"]: r for r in rows}

    def series(self, full_name: str, metric: str, days: int = 90) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT day, value FROM daily
                   WHERE full_name = ? AND metric = ?
                     AND day >= date('now', ?)
                   ORDER BY day""",
                (full_name, metric, f"-{days} day")).fetchall()

    def totals_series(self, metric: str, days: int = 90) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT day, SUM(value) AS value FROM daily
                   WHERE metric = ? AND day >= date('now', ?)
                     AND full_name IN (SELECT full_name FROM repo WHERE tracked = 1)
                   GROUP BY day ORDER BY day""",
                (metric, f"-{days} day")).fetchall()

    def snapshot_series(self, column: str, days: int = 90) -> list[sqlite3.Row]:
        """One point per day for a counter, taken from the last run of that day."""
        if not column.isidentifier():
            raise ValueError(column)
        with self.connect() as con:
            return con.execute(
                f"""SELECT substr(taken_at, 1, 10) AS day, SUM(value) AS value FROM (
                        SELECT full_name, taken_at, {column} AS value,
                               ROW_NUMBER() OVER (
                                   PARTITION BY full_name, substr(taken_at, 1, 10)
                                   ORDER BY taken_at DESC) AS rn
                        FROM snapshot
                        WHERE full_name IN (SELECT full_name FROM repo WHERE tracked = 1)
                          AND taken_at >= datetime('now', ?)
                    ) WHERE rn = 1
                    GROUP BY day ORDER BY day""",
                (f"-{days} day",)).fetchall()

    def repo_snapshot_series(self, full_name: str, column: str, days: int = 90):
        if not column.isidentifier():
            raise ValueError(column)
        with self.connect() as con:
            return con.execute(
                f"""SELECT substr(taken_at, 1, 10) AS day, {column} AS value FROM (
                        SELECT taken_at, {column},
                               ROW_NUMBER() OVER (
                                   PARTITION BY substr(taken_at, 1, 10)
                                   ORDER BY taken_at DESC) AS rn
                        FROM snapshot
                        WHERE full_name = ? AND taken_at >= datetime('now', ?)
                    ) WHERE rn = 1 ORDER BY day""",
                (full_name, f"-{days} day")).fetchall()

    def referrers(self, full_name: str, limit: int = 10) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT source, views, uniques FROM referrer
                   WHERE full_name = ? AND day = (SELECT MAX(day) FROM referrer WHERE full_name = ?)
                   ORDER BY views DESC LIMIT ?""",
                (full_name, full_name, limit)).fetchall()

    def paths(self, full_name: str, limit: int = 10) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT path, title, views, uniques FROM popular_path
                   WHERE full_name = ? AND day = (SELECT MAX(day) FROM popular_path WHERE full_name = ?)
                   ORDER BY views DESC LIMIT ?""",
                (full_name, full_name, limit)).fetchall()

    def assets(self, full_name: str | None = None) -> list[sqlite3.Row]:
        """Release files of one repository, or of all followed ones."""
        if full_name:
            sql = """SELECT full_name, tag, asset, downloads, published
                     FROM release_asset WHERE full_name = ?
                     ORDER BY published DESC, asset"""
            params: tuple = (full_name,)
        else:
            sql = """SELECT a.full_name, a.tag, a.asset, a.downloads, a.published
                     FROM release_asset a
                     JOIN repo r ON r.full_name = a.full_name AND r.tracked = 1
                     WHERE a.downloads > 0
                     ORDER BY a.downloads DESC LIMIT 60"""
            params = ()
        with self.connect() as con:
            return con.execute(sql, params).fetchall()

    def top_referrers(self, limit: int = 12) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                """SELECT source, SUM(views) AS views, SUM(uniques) AS uniques
                   FROM referrer r
                   WHERE day = (SELECT MAX(day) FROM referrer)
                     AND full_name IN (SELECT full_name FROM repo WHERE tracked = 1)
                   GROUP BY source ORDER BY views DESC LIMIT ?""",
                (limit,)).fetchall()

    def last_run(self) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                "SELECT * FROM run ORDER BY started_at DESC LIMIT 1").fetchone()

    def seen(self, kind: str) -> set[tuple[str, int]]:
        with self.connect() as con:
            return {(r["full_name"], r["number"]) for r in con.execute(
                "SELECT full_name, number FROM notify_seen WHERE kind = ?", (kind,))}

    def replace_seen(self, issues, pulls, repos) -> None:
        """Make what is open right now the new 'already seen'."""
        with self.connect() as con:
            con.execute("DELETE FROM notify_seen")
            con.executemany("INSERT OR IGNORE INTO notify_seen VALUES ('issue', ?, ?)",
                            [(r["full_name"], r["number"]) for r in issues])
            con.executemany("INSERT OR IGNORE INTO notify_seen VALUES ('pull', ?, ?)",
                            [(r["full_name"], r["number"]) for r in pulls])
            con.executemany("INSERT OR IGNORE INTO notify_seen VALUES ('repo', ?, 0)",
                            [(name,) for name in repos])

    def last_run_of(self, kinds: tuple[str, ...]) -> str | None:
        """When the newest finished run of these kinds started."""
        marks = ",".join("?" * len(kinds))
        with self.connect() as con:
            row = con.execute(
                f"SELECT MAX(started_at) AS t FROM run WHERE kind IN ({marks})"
                " AND finished_at IS NOT NULL AND ok = 1", kinds).fetchone()
        return row["t"]

    def last_finished_run(self) -> sqlite3.Row | None:
        """The newest run that has ended, so a run in progress hides nothing."""
        with self.connect() as con:
            return con.execute(
                "SELECT * FROM run WHERE finished_at IS NOT NULL"
                " AND COALESCE(note, '') != 'interrupted'"
                " ORDER BY started_at DESC LIMIT 1").fetchone()

    def runs(self, limit: int = 20) -> list[sqlite3.Row]:
        with self.connect() as con:
            return con.execute(
                "SELECT * FROM run ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
