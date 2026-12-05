"""Paired scan / weight records and the paired ledger.

A scan record and a weight record are both required before the pair is
written to the SQLite ledger.  The ledger holds at most one row per parcel
-- a parcel that already has a row is never written twice, even across a
restart.

Every staged row remembers the id of the simulated-upstream input it came
from (``input_id``).  That link is what lets a checkpoint confirm exactly
the inputs received when the save request was accepted, and nothing else.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass
class PendingPair:
    parcel_id: str
    scan: dict | None = None
    weight: dict | None = None
    scan_input_id: int | None = None
    weight_input_id: int | None = None

    @property
    def complete(self) -> bool:
        return self.scan is not None and self.weight is not None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def record_scan(conn: sqlite3.Connection, parcel_id: str, barcode: str,
                operator: str) -> bool:
    """Stage a scan record.  Returns True if a new pending row was created."""
    cur = conn.execute(
        """
        INSERT INTO scans (parcel_id, barcode, operator, received_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(parcel_id) DO NOTHING
        """,
        (parcel_id, barcode, operator, _now()),
    )
    return cur.rowcount > 0


def record_weight(conn: sqlite3.Connection, parcel_id: str, gross_grams: float,
                  operator: str) -> bool:
    cur = conn.execute(
        """
        INSERT INTO weights (parcel_id, gross_grams, operator, received_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(parcel_id) DO NOTHING
        """,
        (parcel_id, gross_grams, operator, _now()),
    )
    return cur.rowcount > 0


def pair_and_write(conn: sqlite3.Connection, parcel_ids: list[str],
                   allowed_input_ids: set[int] | None = None) -> list[str]:
    """Write completed pairs to the ledger, at most once per parcel.

    ``allowed_input_ids`` restricts what may enter the ledger: when a
    checkpoint drains the backlog it passes the input ids confirmed at
    acceptance, so a record that arrived during the wait can never sneak
    into the checkpoint through the ledger.
    """
    written: list[str] = []
    for parcel_id in parcel_ids:
        if conn.execute("SELECT 1 FROM ledger WHERE parcel_id = ?",
                        (parcel_id,)).fetchone():
            continue
        both = conn.execute(
            """
            SELECT s.barcode, s.operator, s.received_at, s.input_id,
                   w.gross_grams, w.operator, w.received_at, w.input_id
              FROM scans s JOIN weights w USING (parcel_id)
             WHERE s.parcel_id = ?
            """,
            (parcel_id,),
        ).fetchone()
        if both is None:
            continue
        barcode, scanned_by, scan_at, scan_in, grams, weighed_by, weight_at, weight_in = both
        if allowed_input_ids is not None and (
            scan_in not in allowed_input_ids or weight_in not in allowed_input_ids
        ):
            continue
        conn.execute(
            """
            INSERT INTO ledger
                (parcel_id, barcode, scanned_by, scan_at,
                 gross_grams, weighed_by, weight_at, written_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(parcel_id) DO NOTHING
            """,
            (parcel_id, barcode, scanned_by, scan_at,
             grams, weighed_by, weight_at, _now()),
        )
        # The staged halves are no longer needed once booked; dropping them
        # keeps "staged" a count of records still awaiting the ledger.
        conn.execute("DELETE FROM scans WHERE parcel_id = ?", (parcel_id,))
        conn.execute("DELETE FROM weights WHERE parcel_id = ?", (parcel_id,))
        written.append(parcel_id)
    return written


def pending_pairs(conn: sqlite3.Connection) -> list[PendingPair]:
    """Every parcel not yet in the ledger, with whatever halves it has."""
    rows = conn.execute(
        """
        SELECT p.parcel_id, s.barcode, s.operator, s.received_at, s.input_id,
               w.gross_grams, w.operator, w.received_at, w.input_id
          FROM (SELECT parcel_id FROM scans UNION SELECT parcel_id FROM weights) p
          LEFT JOIN scans s USING (parcel_id)
          LEFT JOIN weights w USING (parcel_id)
         WHERE NOT EXISTS (SELECT 1 FROM ledger l WHERE l.parcel_id = p.parcel_id)
         ORDER BY p.parcel_id
        """
    ).fetchall()
    result = []
    for (pid, barcode, s_op, s_at, s_in, grams, w_op, w_at, w_in) in rows:
        result.append(PendingPair(
            parcel_id=pid,
            scan={"barcode": barcode, "operator": s_op, "received_at": s_at}
            if barcode is not None else None,
            weight={"gross_grams": grams, "operator": w_op, "received_at": w_at}
            if grams is not None else None,
            scan_input_id=s_in,
            weight_input_id=w_in,
        ))
    return result


def ledger_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT parcel_id, barcode, scanned_by, scan_at, gross_grams, weighed_by,
               weight_at, written_at
          FROM ledger
         ORDER BY written_at DESC, parcel_id
        """
    ).fetchall()
    keys = ("parcel_id", "barcode", "scanned_by", "scan_at", "gross_grams",
            "weighed_by", "weight_at", "written_at")
    return [dict(zip(keys, row)) for row in rows]
