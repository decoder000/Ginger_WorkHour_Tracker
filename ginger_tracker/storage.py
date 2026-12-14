"""SQLite persistence layer.

Durability choices
------------------
* WAL journal + ``synchronous=FULL``: every committed transaction survives a
  process crash or power loss.
* Every logical operation (a submission, an undo, a time flush together with
  its heartbeat snapshot) is a single ``BEGIN IMMEDIATE`` transaction, so the
  database is never left half-updated.
* Time is stored as per-(day, session, bucket) accumulators that are
  incremented with UPSERTs, so a flush is idempotent with respect to state:
  the in-memory state machine only drops credits after they are committed.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

from .config import Settings
from .ginger_telemetry import TaskHistoryMetrics
from .state_machine import Bucket, Credit

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY,
    started_at    REAL NOT NULL,
    ended_at      REAL,
    heartbeat_at  REAL,
    snapshot      TEXT,
    recovered     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS time_buckets (
    day        TEXT    NOT NULL,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    bucket     TEXT    NOT NULL CHECK (bucket IN ('active','idle','paused','unfocused')),
    seconds    REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (day, session_id, bucket)
);

CREATE TABLE IF NOT EXISTS tasks (
    id               INTEGER PRIMARY KEY,
    session_id       INTEGER REFERENCES sessions(id),
    started_at       REAL    NOT NULL,
    ended_at         REAL,
    status           TEXT    NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open','submitted','replaced')),
    source           TEXT    NOT NULL DEFAULT 'manual',
    topology_checks  INTEGER NOT NULL DEFAULT 0,
    topology_checked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS submissions (
    id               INTEGER PRIMARY KEY,
    session_id       INTEGER REFERENCES sessions(id),
    task_id          INTEGER REFERENCES tasks(id),
    day              TEXT    NOT NULL,
    submitted_at     REAL    NOT NULL,
    delta            INTEGER NOT NULL CHECK (delta IN (-1, 1)),
    kind             TEXT    NOT NULL CHECK (kind IN ('hotkey','manual')),
    topology_checked INTEGER NOT NULL DEFAULT 0,
    cycle_seconds    REAL,
    undone_at        REAL,
    rework           INTEGER NOT NULL DEFAULT 0,
    note             TEXT
);
CREATE INDEX IF NOT EXISTS idx_submissions_day ON submissions(day);

CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY,
    ts     REAL NOT NULL,
    type   TEXT NOT NULL,
    detail TEXT
);
"""

# v2: multi-window support. Each Ginger 2025 window has its own task cycle;
# tasks and submissions remember which window (key + slot label) they
# belong to.
MIGRATION_V2 = """
ALTER TABLE tasks ADD COLUMN window_key TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN window_label TEXT NOT NULL DEFAULT '';
ALTER TABLE submissions ADD COLUMN window_label TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_tasks_window ON tasks(window_key, status);
"""

# v3: purge deprecated map-target / minute-target keys so target_hours is the
# sole persisted goal setting.
MIGRATION_V3 = """
DELETE FROM settings WHERE key IN ('daily_target', 'daily_target_minutes');
"""

# v4: persist daily Ginger Task History counters (Submitted, Under Review, Approved).
MIGRATION_V4 = """
CREATE TABLE IF NOT EXISTS task_history (
    day          TEXT    PRIMARY KEY,
    submitted    INTEGER NOT NULL DEFAULT 0,
    under_review INTEGER NOT NULL DEFAULT 0,
    approved     INTEGER NOT NULL DEFAULT 0,
    source       TEXT    NOT NULL DEFAULT '',
    updated_at   REAL    NOT NULL DEFAULT 0
);
"""

MIGRATIONS = {1: SCHEMA, 2: MIGRATION_V2, 3: MIGRATION_V3, 4: MIGRATION_V4}


@dataclass
class TaskRow:
    id: int
    session_id: int | None
    started_at: float
    ended_at: float | None
    status: str
    source: str
    topology_checks: int
    topology_checked: bool
    window_key: str = ""
    window_label: str = ""


@dataclass
class SubmissionRow:
    id: int
    session_id: int | None
    task_id: int | None
    day: str
    submitted_at: float
    delta: int
    kind: str
    topology_checked: bool
    cycle_seconds: float | None
    undone_at: float | None
    rework: bool
    note: str | None
    window_label: str = ""


def _task(r: sqlite3.Row | None) -> TaskRow | None:
    if r is None:
        return None
    return TaskRow(r["id"], r["session_id"], r["started_at"], r["ended_at"], r["status"],
                   r["source"], r["topology_checks"], bool(r["topology_checked"]),
                   r["window_key"], r["window_label"])


def _sub(r: sqlite3.Row | None) -> SubmissionRow | None:
    if r is None:
        return None
    return SubmissionRow(r["id"], r["session_id"], r["task_id"], r["day"], r["submitted_at"],
                         r["delta"], r["kind"], bool(r["topology_checked"]), r["cycle_seconds"],
                         r["undone_at"], bool(r["rework"]), r["note"], r["window_label"])


class Storage:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        self.write_gen: int = 0
        self._day_cache: dict[str, tuple[int, dict[Bucket, float], list[SubmissionRow]]] = {}
        self.conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    # ------------------------------------------------------------------
    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for target in sorted(MIGRATIONS):
            if version < target:
                with self.transaction() as c:
                    c.executescript_safe(MIGRATIONS[target])
                    c.execute(f"PRAGMA user_version={target}")
                version = target

    @contextmanager
    def transaction(self) -> Iterator["_Tx"]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield _Tx(self.conn)
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")
            self.write_gen += 1

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        self.conn.close()

    def integrity_ok(self) -> bool:
        try:
            row = self.conn.execute("PRAGMA integrity_check").fetchone()
            return row is not None and row[0] == "ok"
        except sqlite3.DatabaseError:
            return False

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def load_settings(self) -> Settings:
        rows = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM settings")}
        return Settings.from_rows(rows)

    def save_settings(self, settings: Settings) -> None:
        settings.validate()
        rows = settings.to_rows()
        with self.transaction() as c:
            c.execute("DELETE FROM settings WHERE key IN ('daily_target', 'daily_target_minutes')")
            for k, v in rows.items():
                c.execute("INSERT INTO settings(key, value) VALUES(?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

    # ------------------------------------------------------------------
    # Events (audit log)
    # ------------------------------------------------------------------
    def log_event(self, ts: float, type_: str, detail: dict[str, Any] | None = None,
                  tx: "_Tx | None" = None) -> None:
        sql = "INSERT INTO events(ts, type, detail) VALUES(?, ?, ?)"
        args = (ts, type_, json.dumps(detail) if detail else None)
        if tx is not None:
            tx.execute(sql, args)
        else:
            with self.transaction() as c:
                c.execute(sql, args)

    # ------------------------------------------------------------------
    # Sessions & time
    # ------------------------------------------------------------------
    def create_session(self, ts: float, snapshot: dict[str, Any]) -> int:
        with self.transaction() as c:
            cur = c.execute("INSERT INTO sessions(started_at, heartbeat_at, snapshot) VALUES(?, ?, ?)",
                            (ts, ts, json.dumps(snapshot)))
            sid = int(cur.lastrowid)
            self.log_event(ts, "session_start", {"session_id": sid}, tx=c)
        return sid

    @staticmethod
    def _apply_credits(c: "_Tx", session_id: int, credits: Iterable[Credit]) -> None:
        for cr in credits:
            c.execute(
                "INSERT INTO time_buckets(day, session_id, bucket, seconds) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(day, session_id, bucket) DO UPDATE SET seconds = seconds + excluded.seconds",
                (cr.day, session_id, cr.bucket.value, cr.seconds))

    def flush(self, session_id: int, ts: float, credits: list[Credit], snapshot: dict[str, Any]) -> None:
        """Atomically persist time credits together with the state snapshot."""
        with self.transaction() as c:
            self._apply_credits(c, session_id, credits)
            c.execute("UPDATE sessions SET heartbeat_at=?, snapshot=? WHERE id=?",
                      (ts, json.dumps(snapshot), session_id))

    def end_session(self, session_id: int, ts: float, credits: list[Credit],
                    snapshot: dict[str, Any], recovered: bool = False) -> None:
        with self.transaction() as c:
            self._apply_credits(c, session_id, credits)
            c.execute("UPDATE sessions SET ended_at=?, heartbeat_at=?, snapshot=?, recovered=? WHERE id=?",
                      (ts, ts, json.dumps(snapshot), int(recovered), session_id))
            self.log_event(ts, "session_recovered" if recovered else "session_end",
                           {"session_id": session_id}, tx=c)

    def unfinished_sessions(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY id"))

    def day_bucket_totals(self, day: str) -> dict[Bucket, float]:
        out = {b: 0.0 for b in Bucket}
        for r in self.conn.execute(
                "SELECT bucket, SUM(seconds) AS s FROM time_buckets WHERE day=? GROUP BY bucket", (day,)):
            out[Bucket(r["bucket"])] = float(r["s"] or 0.0)
        return out

    def cached_day_snapshot(self, day: str) -> tuple[dict[Bucket, float], list[SubmissionRow]]:
        """Return ``(bucket_totals_copy, submissions_list)`` for ``day``,
        avoiding redundant SQLite reads when no write occurred since last query."""
        cached = self._day_cache.get(day)
        if cached is not None and cached[0] == self.write_gen:
            return dict(cached[1]), list(cached[2])
        buckets = self.day_bucket_totals(day)
        subs = self.submissions_for_day(day)
        if len(self._day_cache) > 16:
            self._day_cache.clear()
        self._day_cache[day] = (self.write_gen, buckets, subs)
        return dict(buckets), list(subs)

    def days_with_data(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT day FROM time_buckets UNION SELECT day FROM submissions ORDER BY day")
        return [r["day"] for r in rows]

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def open_tasks(self) -> list[TaskRow]:
        """All open task cycles (at most one per Ginger window)."""
        rows = self.conn.execute("SELECT * FROM tasks WHERE status='open' ORDER BY id")
        return [t for t in (_task(r) for r in rows) if t is not None]

    def open_task(self, window_key: str = "") -> TaskRow | None:
        return _task(self.conn.execute(
            "SELECT * FROM tasks WHERE status='open' AND window_key=? ORDER BY id DESC LIMIT 1",
            (window_key,)).fetchone())

    def get_task(self, task_id: int) -> TaskRow | None:
        return _task(self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def start_task(self, session_id: int | None, ts: float, source: str,
                   window_key: str = "", window_label: str = "") -> TaskRow:
        with self.transaction() as c:
            # One open task per window: an unsubmitted open task in the same
            # window is closed as 'replaced' (skipped / re-downloaded).
            c.execute("UPDATE tasks SET status='replaced', ended_at=? "
                      "WHERE status='open' AND window_key=?", (ts, window_key))
            cur = c.execute("INSERT INTO tasks(session_id, started_at, source, window_key, window_label) "
                            "VALUES(?, ?, ?, ?, ?)", (session_id, ts, source, window_key, window_label))
            tid = int(cur.lastrowid)
            self.log_event(ts, "task_start", {"task_id": tid, "source": source,
                                              "window": window_label}, tx=c)
        task = self.get_task(tid)
        assert task is not None
        return task

    def close_task(self, task_id: int, ts: float, reason: str = "window_closed") -> None:
        with self.transaction() as c:
            c.execute("UPDATE tasks SET status='replaced', ended_at=? WHERE id=? AND status='open'",
                      (ts, task_id))
            self.log_event(ts, "task_closed", {"task_id": task_id, "reason": reason}, tx=c)

    def mark_topology(self, task_id: int, ts: float) -> TaskRow:
        with self.transaction() as c:
            c.execute("UPDATE tasks SET topology_checks = topology_checks + 1, topology_checked = 1 "
                      "WHERE id=?", (task_id,))
            self.log_event(ts, "topology_check", {"task_id": task_id}, tx=c)
        task = self.get_task(task_id)
        assert task is not None
        return task

    # ------------------------------------------------------------------
    # Submissions
    # ------------------------------------------------------------------
    def record_submission(self, *, session_id: int | None, task: TaskRow | None, ts: float, day: str,
                          delta: int, kind: str, topology_checked: bool,
                          cycle_seconds: float | None, window_label: str = "") -> SubmissionRow:
        with self.transaction() as c:
            cur = c.execute(
                "INSERT INTO submissions(session_id, task_id, day, submitted_at, delta, kind, "
                "topology_checked, cycle_seconds, window_label) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, task.id if task else None, day, ts, delta, kind,
                 int(topology_checked), cycle_seconds, window_label))
            sid = int(cur.lastrowid)
            if task is not None and kind == "hotkey":
                c.execute("UPDATE tasks SET status='submitted', ended_at=? WHERE id=?", (ts, task.id))
            self.log_event(ts, "submission", {"id": sid, "delta": delta, "kind": kind}, tx=c)
        row = self.get_submission(sid)
        assert row is not None
        return row

    def get_submission(self, sub_id: int) -> SubmissionRow | None:
        return _sub(self.conn.execute("SELECT * FROM submissions WHERE id=?", (sub_id,)).fetchone())

    def last_live_submission(self) -> SubmissionRow | None:
        """Most recent positive submission that has not been undone."""
        return _sub(self.conn.execute(
            "SELECT * FROM submissions WHERE undone_at IS NULL AND delta = 1 "
            "ORDER BY submitted_at DESC, id DESC LIMIT 1").fetchone())

    def undo_submission(self, sub: SubmissionRow, ts: float, reopen_task: bool,
                        discard_task_id: int | None = None) -> None:
        with self.transaction() as c:
            c.execute("UPDATE submissions SET undone_at=? WHERE id=? AND undone_at IS NULL", (ts, sub.id))
            if discard_task_id is not None:
                c.execute("UPDATE tasks SET status='replaced', ended_at=? WHERE id=?",
                          (ts, discard_task_id))
            if reopen_task and sub.task_id is not None:
                c.execute("UPDATE tasks SET status='open', ended_at=NULL WHERE id=?", (sub.task_id,))
            self.log_event(ts, "undo_submission", {"id": sub.id, "reopened": reopen_task,
                                                    "discarded_task": discard_task_id}, tx=c)

    def set_rework(self, sub_id: int, flag: bool, ts: float) -> None:
        with self.transaction() as c:
            c.execute("UPDATE submissions SET rework=? WHERE id=?", (int(flag), sub_id))
            self.log_event(ts, "rework_flag", {"id": sub_id, "flag": flag}, tx=c)

    def set_note(self, sub_id: int, note: str, ts: float) -> None:
        with self.transaction() as c:
            c.execute("UPDATE submissions SET note=? WHERE id=?", (note, sub_id))
            self.log_event(ts, "note", {"id": sub_id}, tx=c)

    def submissions_for_day(self, day: str) -> list[SubmissionRow]:
        rows = self.conn.execute(
            "SELECT * FROM submissions WHERE day=? ORDER BY submitted_at, id", (day,))
        return [s for s in (_sub(r) for r in rows) if s is not None]

    def load_task_history(self, day: str) -> TaskHistoryMetrics:
        row = self.conn.execute(
            "SELECT submitted, under_review, approved, source, updated_at FROM task_history WHERE day=?",
            (day,),
        ).fetchone()
        if row is None:
            return TaskHistoryMetrics()
        return TaskHistoryMetrics(
            submitted=max(0, int(row["submitted"] or 0)),
            under_review=max(0, int(row["under_review"] or 0)),
            approved=max(0, int(row["approved"] or 0)),
            source=str(row["source"] or ""),
            updated_at=float(row["updated_at"] or 0.0),
        )

    def save_task_history(self, day: str, metrics: TaskHistoryMetrics) -> None:
        with self.transaction() as c:
            c.execute(
                "INSERT INTO task_history(day, submitted, under_review, approved, source, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET "
                "submitted=excluded.submitted, under_review=excluded.under_review, "
                "approved=excluded.approved, source=excluded.source, updated_at=excluded.updated_at",
                (
                    day,
                    max(0, int(metrics.submitted)),
                    max(0, int(metrics.under_review)),
                    max(0, int(metrics.approved)),
                    str(metrics.source or ""),
                    float(metrics.updated_at or 0.0),
                ),
            )

    def reset_day(
        self,
        day: str,
        ts: float,
        session_id: int | None = None,
        snapshot: dict[str, Any] | None = None,
        backup_name: str | None = None,
    ) -> None:
        """Atomically clear ``day``'s time buckets, submissions, and open task
        cycles (called after taking a pre-reset backup snapshot)."""
        with self.transaction() as c:
            task_ids = [
                int(r["task_id"])
                for r in self.conn.execute(
                    "SELECT task_id FROM submissions WHERE day=? AND task_id IS NOT NULL", (day,)
                )
            ]
            c.execute("DELETE FROM submissions WHERE day=?", (day,))
            c.execute("DELETE FROM time_buckets WHERE day=?", (day,))
            c.execute("DELETE FROM task_history WHERE day=?", (day,))
            c.execute("UPDATE tasks SET status='replaced', ended_at=? WHERE status='open'", (ts,))
            for tid in task_ids:
                still_ref = self.conn.execute(
                    "SELECT 1 FROM submissions WHERE task_id=? LIMIT 1", (tid,)
                ).fetchone()
                if still_ref is None:
                    c.execute("DELETE FROM tasks WHERE id=?", (tid,))
            if session_id is not None and snapshot is not None:
                c.execute(
                    "UPDATE sessions SET heartbeat_at=?, snapshot=? WHERE id=?",
                    (ts, json.dumps(snapshot), session_id),
                )
            self.log_event(
                ts, "shift_reset", {"day": day, "backup": backup_name}, tx=c
            )
        self._day_cache.pop(day, None)


class _Tx:
    """Thin wrapper exposing execute() inside an open transaction."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def execute(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, args)

    def executescript_safe(self, script: str) -> None:
        # executescript() would COMMIT implicitly; run statements one by one
        # so the schema creation stays inside our transaction.
        for stmt in script.split(";"):
            if stmt.strip():
                self._conn.execute(stmt)
