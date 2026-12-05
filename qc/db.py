"""SQLite persistence for the QC checkpoint drill.

Three kinds of state live in the database:

* **Domain state** -- ``scans``, ``weights`` and the ``ledger``.  This is
  what a checkpoint snapshots and what recovery restores.
* **Simulated upstream** -- ``upstream_inputs``.  Ingesting an upstream row
  stages it; the row itself is deleted only after a checkpoint confirms it.
  Rows that survive a crash, a failed save or a rollback are "inputs still
  upstream" and may be ingested again.
* **Drill metadata** -- ``checkpoints``, ``save_attempts``, ``audit_log``
  and ``settings``.  Not part of the domain snapshot.

Every connection runs in autocommit mode and callers open explicit
``BEGIN IMMEDIATE`` transactions, so a save either commits the snapshot,
the checkpoint row and the upstream deletions together or commits nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upstream_inputs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL CHECK (kind IN ('scan', 'weight')),
    parcel_id   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    received_at TEXT NOT NULL,
    ingested_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_upstream_parcel ON upstream_inputs (parcel_id);

CREATE TABLE IF NOT EXISTS scans (
    parcel_id   TEXT PRIMARY KEY,
    barcode     TEXT NOT NULL,
    operator    TEXT NOT NULL,
    received_at TEXT NOT NULL,
    input_id    INTEGER
);

CREATE TABLE IF NOT EXISTS weights (
    parcel_id   TEXT PRIMARY KEY,
    gross_grams REAL NOT NULL,
    operator    TEXT NOT NULL,
    received_at TEXT NOT NULL,
    input_id    INTEGER
);

CREATE TABLE IF NOT EXISTS ledger (
    parcel_id   TEXT PRIMARY KEY,
    barcode     TEXT NOT NULL,
    scanned_by  TEXT NOT NULL,
    scan_at     TEXT NOT NULL,
    gross_grams REAL NOT NULL,
    weighed_by  TEXT NOT NULL,
    weight_at   TEXT NOT NULL,
    written_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL,
    mode                 TEXT NOT NULL,
    duration_ms          REAL NOT NULL,
    byte_size            INTEGER NOT NULL,
    confirmed_input_ids  TEXT NOT NULL,
    ledger_count         INTEGER NOT NULL,
    staged_count         INTEGER NOT NULL,
    payload              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS save_attempts (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at             TEXT NOT NULL,
    finished_at            TEXT,
    mode                   TEXT NOT NULL,
    simulate_failure       INTEGER NOT NULL DEFAULT 0,
    status                 TEXT NOT NULL,
    duration_ms            REAL,
    byte_size              INTEGER,
    confirmed_count        INTEGER,
    checkpoint_id          INTEGER,
    reverted_checkpoint_id INTEGER,
    error                  TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     TEXT NOT NULL,
    event  TEXT NOT NULL,
    detail TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_id ON audit_log (id DESC);
CREATE INDEX IF NOT EXISTS idx_attempt_id ON save_attempts (id DESC);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def connect(db_path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    # Autocommit; callers open explicit transactions.
    conn.isolation_level = None
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def immediate(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# settings


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def is_paused(conn: sqlite3.Connection) -> bool:
    return get_setting(conn, "writing_paused", "0") == "1"


# ---------------------------------------------------------------------------
# audit


def add_audit(conn: sqlite3.Connection, event: str, detail: str) -> None:
    conn.execute(
        "INSERT INTO audit_log (at, event, detail) VALUES (?, ?, ?)",
        (now_iso(), event, detail),
    )


def recent_audit(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, event, detail FROM audit_log ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# domain snapshots


def domain_snapshot(conn: sqlite3.Connection,
                    include_input_ids: set[int] | None = None) -> dict:
    """Snapshot the ledger and the staged (not yet paired) records.

    ``include_input_ids`` limits which staged rows enter the snapshot.  The
    save passes the inputs confirmed at acceptance plus the "carried" input
    ids (already accepted by an earlier checkpoint, whose upstream rows were
    therefore deleted then).  A record accepted while the save waited is in
    neither set and stays for the next checkpoint.
    """
    ledger = [dict(row) for row in conn.execute(
        "SELECT parcel_id, barcode, scanned_by, scan_at, gross_grams, "
        "weighed_by, weight_at, written_at FROM ledger "
        "ORDER BY written_at, parcel_id"
    )]
    scans = []
    weights = []
    for kind, table in (("scan", "scans"), ("weight", "weights")):
        cols = ("parcel_id, barcode, operator, received_at, input_id"
                if kind == "scan" else
                "parcel_id, gross_grams, operator, received_at, input_id")
        for row in conn.execute(f"SELECT {cols} FROM {table} ORDER BY parcel_id"):
            item = dict(row)
            if include_input_ids is None or item["input_id"] in include_input_ids:
                (scans if kind == "scan" else weights).append(item)
    return {"version": 1, "ledger": ledger, "scans": scans, "weights": weights}


def carried_input_ids(conn: sqlite3.Connection) -> set[int]:
    """Staged input ids whose upstream original is already gone.

    Their upstream row was deleted by an earlier checkpoint, so they must
    be carried into every later snapshot until they are paired.
    """
    rows = conn.execute(
        "SELECT s.input_id AS id FROM scans s WHERE s.input_id IS NOT NULL "
        " AND NOT EXISTS (SELECT 1 FROM upstream_inputs u WHERE u.id = s.input_id) "
        "UNION "
        "SELECT w.input_id AS id FROM weights w WHERE w.input_id IS NOT NULL "
        " AND NOT EXISTS (SELECT 1 FROM upstream_inputs u WHERE u.id = w.input_id)"
    ).fetchall()
    return {int(r["id"]) for r in rows}


EMPTY_DOMAIN = {"version": 1, "ledger": [], "scans": [], "weights": []}


def snapshot_json(snapshot: dict) -> str:
    return json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def snapshot_bytes(snapshot: dict) -> int:
    return len(snapshot_json(snapshot).encode("utf-8"))


def restore_domain(conn: sqlite3.Connection, snapshot: dict | None) -> None:
    if not snapshot:
        snapshot = EMPTY_DOMAIN
    conn.execute("DELETE FROM ledger")
    conn.execute("DELETE FROM scans")
    conn.execute("DELETE FROM weights")

    for row in snapshot.get("ledger", []):
        conn.execute(
            "INSERT OR REPLACE INTO ledger (parcel_id, barcode, scanned_by, "
            "scan_at, gross_grams, weighed_by, weight_at, written_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (row["parcel_id"], row["barcode"], row["scanned_by"],
             row["scan_at"], row["gross_grams"], row["weighed_by"],
             row["weight_at"], row["written_at"]),
        )
    for row in snapshot.get("scans", []):
        conn.execute(
            "INSERT INTO scans (parcel_id, barcode, operator, received_at, input_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (row["parcel_id"], row["barcode"], row["operator"],
             row["received_at"], row.get("input_id")),
        )
    for row in snapshot.get("weights", []):
        conn.execute(
            "INSERT INTO weights (parcel_id, gross_grams, operator, received_at, input_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (row["parcel_id"], row["gross_grams"], row["operator"],
             row["received_at"], row.get("input_id")),
        )


# ---------------------------------------------------------------------------
# checkpoint & attempt metadata


def insert_checkpoint(conn: sqlite3.Connection, *, mode: str, duration_ms: float,
                      confirmed_ids: list[int], snapshot: dict) -> dict:
    payload = snapshot_json(snapshot)
    byte_size = len(payload.encode("utf-8"))
    cur = conn.execute(
        "INSERT INTO checkpoints (created_at, mode, duration_ms, byte_size, "
        "confirmed_input_ids, ledger_count, staged_count, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now_iso(), mode, duration_ms, byte_size,
            json.dumps(confirmed_ids, separators=(",", ":")),
            len(snapshot.get("ledger", [])),
            len(snapshot.get("scans", [])) + len(snapshot.get("weights", [])),
            payload,
        ),
    )
    return {"id": int(cur.lastrowid), "byte_size": byte_size}


def latest_checkpoint(conn: sqlite3.Connection, include_payload: bool = False) -> dict | None:
    row = conn.execute(
        "SELECT id, created_at, mode, duration_ms, byte_size, confirmed_input_ids, "
        "ledger_count, staged_count"
        + (", payload" if include_payload else "")
        + " FROM checkpoints ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["confirmed_input_ids"] = json.loads(result["confirmed_input_ids"])
    if include_payload:
        result["payload"] = json.loads(result["payload"])
    return result


def recent_checkpoints(conn: sqlite3.Connection, limit: int = 6) -> list[dict]:
    rows = conn.execute(
        "SELECT id, created_at, mode, duration_ms, byte_size, ledger_count, "
        "staged_count, confirmed_input_ids FROM checkpoints "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["confirmed_count"] = len(json.loads(item.pop("confirmed_input_ids")))
        result.append(item)
    return result


def insert_attempt(conn: sqlite3.Connection, *, mode: str,
                   simulate_failure: bool, accepted_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO save_attempts (started_at, mode, simulate_failure, status) "
        "VALUES (?, ?, ?, 'accepted')",
        (accepted_at or now_iso(), mode, 1 if simulate_failure else 0),
    )
    return int(cur.lastrowid)


def finish_attempt(conn: sqlite3.Connection, attempt_id: int, *, status: str,
                   duration_ms: float, byte_size: int | None = None,
                   confirmed_count: int | None = None,
                   checkpoint_id: int | None = None,
                   reverted_checkpoint_id: int | None = None,
                   error: str | None = None) -> None:
    conn.execute(
        "UPDATE save_attempts SET finished_at = ?, status = ?, duration_ms = ?, "
        "byte_size = ?, confirmed_count = ?, checkpoint_id = ?, "
        "reverted_checkpoint_id = ?, error = ? WHERE id = ?",
        (now_iso(), status, duration_ms, byte_size, confirmed_count,
         checkpoint_id, reverted_checkpoint_id, error, attempt_id),
    )


_ATTEMPT_COLS = (
    "id, started_at, finished_at, mode, simulate_failure, status, "
    "duration_ms, byte_size, confirmed_count, checkpoint_id, "
    "reverted_checkpoint_id, error"
)


def recent_attempts(conn: sqlite3.Connection, limit: int = 6) -> list[dict]:
    rows = conn.execute(
        f"SELECT {_ATTEMPT_COLS} FROM save_attempts ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def last_attempt(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute(
        f"SELECT {_ATTEMPT_COLS} FROM save_attempts ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def find_attempt(conn: sqlite3.Connection, attempt_id: int) -> dict | None:
    row = conn.execute(
        f"SELECT {_ATTEMPT_COLS} FROM save_attempts WHERE id = ?", (attempt_id,)
    ).fetchone()
    return dict(row) if row else None


def interrupt_open_attempts(conn: sqlite3.Connection) -> int:
    open_ids = [int(r["id"]) for r in conn.execute(
        "SELECT id FROM save_attempts WHERE status IN ('accepted', 'running')"
    )]
    for attempt_id in open_ids:
        conn.execute(
            "UPDATE save_attempts SET finished_at = ?, status = 'interrupted', "
            "error = '服务重启时保存请求尚未完成；已按最近成功检查点恢复' "
            "WHERE id = ?",
            (now_iso(), attempt_id),
        )
    return len(open_ids)


# ---------------------------------------------------------------------------
# simulated upstream


def add_upstream_input(conn: sqlite3.Connection, kind: str, parcel_id: str,
                       payload: dict, received_at: str | None = None,
                       ingested_at: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO upstream_inputs (kind, parcel_id, payload, received_at, ingested_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (kind, parcel_id,
         json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
         received_at or now_iso(), ingested_at),
    )
    return int(cur.lastrowid)


def upstream_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, kind, parcel_id, payload, received_at, ingested_at "
        "FROM upstream_inputs ORDER BY id"
    ).fetchall()
    staged = staged_input_ids(conn)
    result = []
    for row in rows:
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        item["staged"] = item["id"] in staged
        result.append(item)
    return result


def upstream_row(conn: sqlite3.Connection, input_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, kind, parcel_id, payload, received_at, ingested_at "
        "FROM upstream_inputs WHERE id = ?",
        (input_id,),
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["payload"] = json.loads(item["payload"])
    return item


def staged_input_ids(conn: sqlite3.Connection) -> set[int]:
    rows = conn.execute(
        "SELECT input_id FROM scans WHERE input_id IS NOT NULL "
        "UNION SELECT input_id FROM weights WHERE input_id IS NOT NULL"
    ).fetchall()
    return {int(r["input_id"]) for r in rows}


def reset_orphan_ingested(conn: sqlite3.Connection) -> int:
    """Mark upstream rows whose staged record is no longer in the domain.

    After a rollback or a restart restore, an upstream row may carry an
    ``ingested_at`` from work the checkpoint did not keep.  Such a row must
    be offered again, so clear the marker.  Rows whose staged record is
    still present keep it.
    """
    staged = staged_input_ids(conn)
    rows = conn.execute(
        "SELECT id FROM upstream_inputs WHERE ingested_at IS NOT NULL"
    ).fetchall()
    cleared = 0
    for row in rows:
        if int(row["id"]) not in staged:
            conn.execute(
                "UPDATE upstream_inputs SET ingested_at = NULL WHERE id = ?",
                (int(row["id"]),),
            )
            cleared += 1
    return cleared


def delete_upstream_inputs(conn: sqlite3.Connection, input_ids: list[int]) -> int:
    if not input_ids:
        return 0
    placeholders = ",".join("?" for _ in input_ids)
    cur = conn.execute(
        f"DELETE FROM upstream_inputs WHERE id IN ({placeholders})", input_ids
    )
    return int(cur.rowcount)


def upstream_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM upstream_inputs").fetchone()[0])


def staged_count(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
        + conn.execute("SELECT COUNT(*) FROM weights").fetchone()[0]
    )


def ledger_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0])
