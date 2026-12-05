"""Checkpoint semantics for the QC drill.

Drill rules implemented here:

* While ledger writing is paused, incoming scan/weight records are still
  accepted and staged, but never paired into the ledger.
* A save request freezes the set of inputs that had been received at the
  moment the request was accepted.  Nothing accepted after that moment can
  enter this checkpoint, even if it arrives while the save is waiting.
* ``wait`` mode drains the backlog: it ingests confirmed inputs that were
  not yet received internally, pairs completed parcels and writes them to
  the ledger, then snapshots.
* ``pending`` mode snapshots the ledger plus the staged-but-unwritten
  records ("save the pending records along with it"), leaving pairing to
  happen after the checkpoint.
* A saved checkpoint is a byte-counted JSON snapshot of the domain tables.
  The snapshot, the checkpoint row and the simulated upstream deletions
  commit in a single SQLite transaction, so a crash can never half-confirm
  an input.
* A simulated save failure rolls the transaction back and restores the
  domain state to the previous successful checkpoint.  The unconfirmed
  upstream inputs were never deleted, so they can be resent.
* On service restart the latest successful checkpoint is restored and its
  confirmed-but-unpaired / unbooked records are processed again.  The
  ledger's ``parcel_id`` primary key keeps one row per parcel.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
import traceback
from datetime import UTC, datetime

from . import db, txn


class DrillError(Exception):
    """A user-facing drill error."""


# ---------------------------------------------------------------------------
# Process-interruption drill hooks
#
# The chaos experiment (``qc.chaos`` / ``qc.experiment_worker``) spawns a
# real child process per trial with ``QC_KILL_POINT`` set.  When the save
# reaches the named point the hook writes a marker (so the orchestrator can
# prove the point was reached) and SIGKILLs the process -- a sudden exit with
# no Python cleanup, exactly the failure the drill page wants to recover
# from.  The hooks are inert in the normal web service because that process
# never has ``QC_KILL_POINT`` set.
# ---------------------------------------------------------------------------

KILL_POINT_AFTER_DELETE_BEFORE_COMMIT = "after_delete_before_commit"
KILL_POINT_AFTER_COMMIT_BEFORE_REPORT = "after_commit_before_report"

KILL_POINTS = (
    KILL_POINT_AFTER_DELETE_BEFORE_COMMIT,
    KILL_POINT_AFTER_COMMIT_BEFORE_REPORT,
)


def drill_kill_hook(point: str) -> None:
    """Force-kill the process at ``point`` when the drill asks for it."""
    if os.environ.get("QC_KILL_POINT") != point:
        return
    marker = os.environ.get("QC_KILL_MARKER")
    payload = {
        "point": point,
        "pid": os.getpid(),
        "at": db.now_iso(),
        "kill": "SIGKILL",
    }
    if marker:
        try:
            marker_path = os.path.abspath(marker)
            os.makedirs(os.path.dirname(marker_path), exist_ok=True)
            with open(marker_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            traceback.print_exc()
    # Immediate, uncatchable termination.  An open SQLite transaction is
    # rolled back by SQLite on the next open; a committed one stays durable.
    os.kill(os.getpid(), signal.SIGKILL)
    os._exit(137)  # pragma: no cover - SIGKILL is delivered first


class CheckpointManager:
    def __init__(self, db_path: str):
        self.db_path = db_path
        # Serialises every intake, ledger write, checkpoint and restore.
        self.lock = threading.RLock()
        # Gate closed only for the short final commit window of a save.
        self._gate = threading.Lock()
        self._save_in_progress = False
        # True from save acceptance until its transaction ends.  While set,
        # intake only stages records: a ledger row built from a record that
        # arrived after acceptance must never enter this checkpoint.
        self._save_active = False
        self._bg: threading.Thread | None = None
        self._progress: dict | None = None
        self._progress_lock = threading.Lock()

    # -- plumbing --------------------------------------------------------

    def _conn(self):
        return db.connect(self.db_path)

    def _enter_writes(self):
        """Wait for any in-flight save commit, then take the write lock."""
        while True:
            with self._gate:
                if not self._save_in_progress:
                    break
            time.sleep(0.01)
        return self.lock

    def _set_progress(self, **kw) -> None:
        with self._progress_lock:
            if self._progress is None:
                self._progress = {}
            self._progress.update(kw)

    def active_save(self) -> dict | None:
        with self._progress_lock:
            if self._progress is None:
                return None
            return dict(self._progress)

    def save_in_flight(self) -> bool:
        with self._progress_lock:
            return bool(self._progress and self._progress.get("status") in
                        ("accepted", "waiting", "draining", "committing"))

    # -- startup recovery ------------------------------------------------

    def recover_on_startup(self) -> dict:
        with self.lock:
            conn = self._conn()
            try:
                db.init_db(self.db_path)
                interrupted = db.interrupt_open_attempts(conn)
                latest = db.latest_checkpoint(conn, include_payload=True)
                if latest is None:
                    db.restore_domain(conn, db.EMPTY_DOMAIN)
                    checkpoint_id = None
                    source = "empty domain (no checkpoint yet)"
                else:
                    db.restore_domain(conn, latest["payload"])
                    checkpoint_id = latest["id"]
                    source = f"checkpoint #{latest['id']}"

                # Continue processing confirmed records that were not yet
                # paired/booked when the checkpoint was taken, and resume
                # normal writing.
                resumed_pairs = txn.pair_and_write(
                    conn, [p.parcel_id for p in txn.pending_pairs(conn)]
                )
                # Inputs whose staged work did not survive the restore must
                # be offered again upstream.
                reoffered = db.reset_orphan_ingested(conn)
                db.set_setting(conn, "writing_paused", "0")
                db.add_audit(
                    conn,
                    "startup_recovery",
                    f"restored {source}; continued pairing {len(resumed_pairs)} "
                    f"parcel(s); re-offered upstream inputs={reoffered}; "
                    f"interrupted save attempts={interrupted}; writing resumed",
                )
                conn.commit()
                return {
                    "source": source,
                    "checkpoint_id": checkpoint_id,
                    "interrupted_attempts": interrupted,
                    "continued_pairs": resumed_pairs,
                    "reoffered_inputs": reoffered,
                    "ledger_count": db.ledger_count(conn),
                    "staged_count": db.staged_count(conn),
                    "upstream_count": db.upstream_count(conn),
                }
            finally:
                conn.close()

    # -- intake ----------------------------------------------------------

    def submit_scan(self, parcel_id: str, barcode: str, operator: str = "operator") -> dict:
        parcel_id = (parcel_id or "").strip()
        barcode = (barcode or "").strip()
        operator = (operator or "").strip() or "operator"
        if not parcel_id or not barcode:
            raise DrillError("包裹号和条码都不能为空")
        return self._intake("scan", parcel_id,
                            {"barcode": barcode, "operator": operator})

    def submit_weight(self, parcel_id: str, gross_grams: float,
                      operator: str = "operator") -> dict:
        parcel_id = (parcel_id or "").strip()
        operator = (operator or "").strip() or "operator"
        if not parcel_id:
            raise DrillError("包裹号不能为空")
        try:
            grams = float(gross_grams)
        except (TypeError, ValueError):
            raise DrillError("称重必须是数字")
        if grams <= 0:
            raise DrillError("称重必须大于 0")
        return self._intake("weight", parcel_id,
                            {"gross_grams": grams, "operator": operator})

    def _intake(self, kind: str, parcel_id: str, payload: dict) -> dict:
        with self._enter_writes():
            conn = self._conn()
            try:
                now = db.now_iso()
                input_id = db.add_upstream_input(
                    conn, kind, parcel_id, payload, received_at=now
                )
                paused = db.is_paused(conn)
                if kind == "scan":
                    created = txn.record_scan(conn, parcel_id, payload["barcode"],
                                              payload["operator"])
                else:
                    created = txn.record_weight(conn, parcel_id,
                                                payload["gross_grams"],
                                                payload["operator"])
                conn.execute(
                    f"UPDATE {kind}s SET input_id = ? "
                    "WHERE parcel_id = ? AND input_id IS NULL",
                    (input_id, parcel_id),
                )
                if paused:
                    db.add_audit(
                        conn, "intake_staged",
                        f"{kind} parcel={parcel_id} "
                        f"{'staged' if created else 'duplicate (already staged)'}"
                        f" while paused (upstream input #{input_id})",
                    )
                elif self._save_active:
                    db.add_audit(
                        conn, "intake_staged",
                        f"{kind} parcel={parcel_id} "
                        f"{'staged' if created else 'duplicate'}"
                        f" while a save was in progress (upstream input #{input_id})",
                    )
                else:
                    db.add_audit(
                        conn, "intake",
                        f"{kind} parcel={parcel_id}"
                        f"{'' if created else ' (duplicate)'}"
                        f" (upstream input #{input_id})",
                    )
                    written = txn.pair_and_write(conn, [parcel_id])
                    if written:
                        db.add_audit(conn, "ledger_write",
                                     f"parcel={parcel_id} paired and booked")
                conn.commit()
                return {
                    "kind": kind,
                    "parcel_id": parcel_id,
                    "input_id": input_id,
                    "paused": paused,
                    "staged": paused or self._save_active,
                    "duplicate": not created,
                    "booked": db.ledger_count(conn),
                }
            finally:
                conn.close()

    # -- pause / resume --------------------------------------------------

    def set_paused(self, paused: bool, operator: str = "duty") -> dict:
        with self.lock:
            conn = self._conn()
            try:
                db.init_db(self.db_path)  # idempotent; supports direct-manager use
                db.set_setting(conn, "writing_paused", "1" if paused else "0")
                db.add_audit(
                    conn, "pause" if paused else "resume",
                    f"{operator} {'paused' if paused else 'resumed'} ledger writing",
                )
                conn.commit()
                return {"paused": paused}
            finally:
                conn.close()

    # -- save ------------------------------------------------------------

    def start_save(self, *, mode: str, simulate_failure: bool = False,
                   operator: str = "duty", delay_seconds: float = 0.0) -> dict:
        """Accept a save request and run it in the background."""
        if mode not in ("wait", "pending"):
            raise DrillError("保存模式必须是 wait 或 pending")
        try:
            delay = float(delay_seconds or 0.0)
        except (TypeError, ValueError):
            raise DrillError("等待秒数必须是数字")
        delay = max(0.0, min(delay, 60.0))

        with self.lock:
            if self.save_in_flight():
                raise DrillError("已有保存请求正在处理")
            conn = self._conn()
            try:
                accepted_at = db.now_iso()
                # Freeze the confirmed set: every upstream input received
                # before this instant, and nothing after it.
                confirmed_ids = [
                    int(r["id"]) for r in conn.execute(
                        "SELECT id FROM upstream_inputs ORDER BY id"
                    ).fetchall()
                ]
                attempt_id = db.insert_attempt(
                    conn, mode=mode, simulate_failure=simulate_failure,
                    accepted_at=accepted_at,
                )
                db.add_audit(
                    conn, "save_accepted",
                    f"attempt #{attempt_id} mode={mode} accepted {len(confirmed_ids)} "
                    f"input(s) as confirmed; simulate_failure={simulate_failure}; "
                    f"delay={delay}s",
                )
                conn.commit()
                accepted_monotonic = time.monotonic()
                accepted_at_dt = datetime.fromisoformat(accepted_at)
                self._save_active = True
            finally:
                conn.close()

            self._set_progress(
                status="accepted", attempt_id=attempt_id, mode=mode,
                confirmed_count=len(confirmed_ids), simulate_failure=simulate_failure,
                accepted_at=accepted_at, delay_seconds=delay,
            )
            self._bg = threading.Thread(
                target=self._run_save,
                args=(attempt_id, mode, simulate_failure, confirmed_ids,
                      delay, accepted_monotonic, accepted_at_dt, operator),
                daemon=True,
            )
            self._bg.start()
            return {
                "accepted": True,
                "attempt_id": attempt_id,
                "mode": mode,
                "confirmed_count": len(confirmed_ids),
                "simulate_failure": simulate_failure,
                "delay_seconds": delay,
            }

    def _run_save(self, attempt_id: int, mode: str, simulate_failure: bool,
                  confirmed_ids: list[int], delay: float, started_monotonic: float,
                  accepted_at_dt: datetime, operator: str) -> None:
        confirmed_set = set(confirmed_ids)
        conn = None
        try:
            if delay > 0:
                self._set_progress(status="waiting")
                time.sleep(delay)

            # Phase 1: bring the confirmed upstream inputs into the staged
            # tables (they were received upstream but may not be ingested).
            # Each ingestion is its own small transaction, so new records
            # accepted from the web can interleave freely.
            self._set_progress(status="draining")
            ingested = self._ingest_confirmed(confirmed_ids, confirmed_set)
            self._set_progress(status="committing")
            with self._gate:
                self._save_in_progress = True
            try:
                with self.lock:
                    conn = self._conn()
                    conn.execute("BEGIN IMMEDIATE")
                    carried = db.carried_input_ids(conn)
                    included = confirmed_set | carried
                    written = []
                    if mode == "wait":
                        # Drain the backlog: pair every parcel that has both
                        # halves, repeatedly, until no progress.  Only
                        # confirmed or carried inputs may be written.
                        for _ in range(3):
                            pairs = [p for p in txn.pending_pairs(conn)
                                     if p.complete]
                            written = txn.pair_and_write(
                                conn,
                                [p.parcel_id for p in pairs],
                                allowed_input_ids=included,
                            )
                            if not written:
                                break

                    snapshot = db.domain_snapshot(
                        conn, include_input_ids=included
                    )
                    duration_ms = (time.monotonic() - started_monotonic) * 1000.0

                    if simulate_failure:
                        # Discard everything this save did to the domain and
                        # fall back to the previous successful checkpoint.
                        conn.rollback()
                        conn.execute("BEGIN IMMEDIATE")
                        previous = db.latest_checkpoint(conn, include_payload=True)
                        db.restore_domain(
                            conn, previous["payload"] if previous else db.EMPTY_DOMAIN
                        )
                        reoffered = db.reset_orphan_ingested(conn)
                        db.finish_attempt(
                            conn, attempt_id, status="failed",
                            duration_ms=duration_ms,
                            confirmed_count=len(confirmed_ids),
                            reverted_checkpoint_id=previous["id"] if previous else None,
                            error="模拟保存失败；事务已回滚，沿用上一个检查点",
                        )
                        db.add_audit(
                            conn, "save_failed",
                            f"attempt #{attempt_id} rolled back; reverted to "
                            f"checkpoint #{previous['id'] if previous else None}; "
                            f"{len(confirmed_ids)} confirmed input(s) left upstream, "
                            f"re-offered={reoffered}",
                        )
                        conn.commit()
                        self._set_progress(
                            status="failed", duration_ms=round(duration_ms, 2),
                            reverted_checkpoint_id=previous["id"] if previous else None,
                            reoffered_count=reoffered,
                            error="模拟保存失败；沿用上一个检查点",
                        )
                        return

                    checkpoint = db.insert_checkpoint(
                        conn, mode=mode, duration_ms=duration_ms,
                        confirmed_ids=confirmed_ids, snapshot=snapshot,
                    )
                    deleted = db.delete_upstream_inputs(conn, confirmed_ids)
                    db.finish_attempt(
                        conn, attempt_id, status="succeeded",
                        duration_ms=duration_ms,
                        byte_size=checkpoint["byte_size"],
                        confirmed_count=len(confirmed_ids),
                        checkpoint_id=checkpoint["id"],
                    )
                    db.add_audit(
                        conn, "save_succeeded",
                        f"attempt #{attempt_id} checkpoint #{checkpoint['id']} "
                        f"{checkpoint['byte_size']} bytes in {duration_ms:.1f}ms; "
                        f"ledger={len(snapshot['ledger'])} "
                        f"staged={len(snapshot['scans']) + len(snapshot['weights'])}; "
                        f"deleted upstream inputs={deleted}; "
                        f"paired during save={len(written)}",
                    )
                    # Interruption trial point A: originals deleted and the
                    # checkpoint row written inside this transaction, but the
                    # commit has not happened yet.  SIGKILL here rolls the
                    # whole transaction back -> the old checkpoint survives
                    # and the upstream originals are still there.
                    drill_kill_hook(
                        KILL_POINT_AFTER_DELETE_BEFORE_COMMIT
                    )
                    conn.commit()
                    # Interruption trial point B: the transaction (checkpoint
                    # + upstream deletions + attempt result) is durable, but
                    # the worker has not yet reported success / published
                    # terminal progress.  SIGKILL here -> recovery must see the
                    # new checkpoint and the deleted originals.
                    drill_kill_hook(
                        KILL_POINT_AFTER_COMMIT_BEFORE_REPORT
                    )
                    self._set_progress(
                        status="succeeded",
                        checkpoint_id=checkpoint["id"],
                        byte_size=checkpoint["byte_size"],
                        duration_ms=round(duration_ms, 2),
                        deleted_count=deleted,
                        paired_during_save=len(written),
                        ledger_count=len(snapshot["ledger"]),
                        staged_count=len(snapshot["scans"]) + len(snapshot["weights"]),
                        ingested_count=ingested,
                    )
            finally:
                with self._gate:
                    self._save_in_progress = False
                    self._save_active = False
        except Exception as exc:  # noqa: BLE001 - background worker must not die
            text = f"{exc}"
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            try:
                c2 = self._conn()
                try:
                    db.finish_attempt(c2, attempt_id, status="error",
                                      duration_ms=(time.monotonic() - started_monotonic) * 1000.0,
                                      error=text)
                    db.add_audit(c2, "save_error",
                                 f"attempt #{attempt_id} failed unexpectedly: {text}")
                    c2.commit()
                finally:
                    c2.close()
            except Exception:  # noqa: BLE001 - best effort bookkeeping
                traceback.print_exc()
            self._set_progress(status="error", error=text, duration_ms=round(
                (time.monotonic() - started_monotonic) * 1000.0, 2))
        finally:
            if conn is not None:
                conn.close()
            # Records that arrived while writing was merely held back (not
            # deliberately paused) are booked once the save is done.
            try:
                self._flush_if_live()
            except Exception:  # noqa: BLE001 - flush must not mask save result
                traceback.print_exc()

    def _flush_if_live(self) -> None:
        with self._enter_writes():
            conn = self._conn()
            try:
                if db.is_paused(conn):
                    return
                written = txn.pair_and_write(
                    conn, [p.parcel_id for p in txn.pending_pairs(conn) if p.complete]
                )
                if written:
                    db.add_audit(
                        conn, "ledger_write",
                        f"post-save flush booked {len(written)} parcel(s)",
                    )
                    conn.commit()
            finally:
                conn.close()

    def _ingest_confirmed(self, confirmed_ids: list[int],
                          confirmed_set: set[int]) -> int:
        """Ingest confirmed upstream rows that were not received internally."""
        ingested = 0
        for input_id in confirmed_ids:
            with self._enter_writes():
                conn = self._conn()
                try:
                    row = db.upstream_row(conn, input_id)
                    if row is None or row["ingested_at"] is not None:
                        continue
                    if row["kind"] == "scan":
                        txn.record_scan(conn, row["parcel_id"],
                                        row["payload"]["barcode"],
                                        row["payload"]["operator"])
                    else:
                        txn.record_weight(conn, row["parcel_id"],
                                          row["payload"]["gross_grams"],
                                          row["payload"]["operator"])
                    conn.execute(
                        "UPDATE scans SET input_id = ? "
                        "WHERE parcel_id = ? AND input_id IS NULL",
                        (input_id, row["parcel_id"]),
                    )
                    conn.execute(
                        "UPDATE weights SET input_id = ? "
                        "WHERE parcel_id = ? AND input_id IS NULL",
                        (input_id, row["parcel_id"]),
                    )
                    conn.execute(
                        "UPDATE upstream_inputs SET ingested_at = ? WHERE id = ?",
                        (db.now_iso(), input_id),
                    )
                    db.add_audit(
                        conn, "save_ingest",
                        f"attempt ingested upstream input #{input_id} "
                        f"({row['kind']} parcel={row['parcel_id']})",
                    )
                    conn.commit()
                    ingested += 1
                finally:
                    conn.close()
        return ingested

    def save_elapsed_ms(self) -> float | None:
        progress = self.active_save()
        if not progress or "accepted_at" not in progress:
            return None
        try:
            accepted = datetime.fromisoformat(progress["accepted_at"])
        except ValueError:
            return None
        return (datetime.now(UTC) - accepted).total_seconds() * 1000.0

    # -- demo helpers ----------------------------------------------------

    def seed_upstream(self, count: int = 6) -> dict:
        """Put inputs in the simulated upstream without receiving them.

        Half of the parcels have both halves, half have only a scan, so the
        backlog needs pairing (and possibly a second input) later.
        """
        count = max(1, min(int(count or 6), 30))
        with self.lock:
            conn = self._conn()
            try:
                stamp = datetime.now(UTC).strftime("%H%M%S")
                base = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS n FROM upstream_inputs"
                ).fetchone()["n"]
                for i in range(count):
                    pid = f"SEED-{stamp}-{base + i * 3 + 1}"
                    now = db.now_iso()
                    db.add_upstream_input(
                        conn, "scan", pid,
                        {"barcode": f"BC{pid[-6:]}", "operator": "seed"},
                        received_at=now,
                    )
                    if i % 2 == 0:
                        db.add_upstream_input(
                            conn, "weight", pid,
                            {"gross_grams": round(118.0 + i * 26.5, 1),
                             "operator": "seed"},
                            received_at=now,
                        )
                db.add_audit(conn, "seed", f"seeded {count} parcel(s) upstream")
                conn.commit()
                return {"seeded": count, "upstream_count": db.upstream_count(conn)}
            finally:
                conn.close()

    def add_upstream_pair(self, parcel_id: str, barcode: str,
                          gross_grams: float,
                          operator: str = "scene-prep") -> dict:
        """Put one complete scan+weight pair of *raw* originals upstream.

        Unlike ``submit_scan/weight`` this does not ingest the halves into
        the staged tables: the two ``upstream_inputs`` rows are exactly the
        "两路原件都还在上游、包裹尚未入账" shape the interruption baseline
        needs.  The next ``wait`` save is what ingests, pairs, checkpoints
        and deletes them.
        """
        parcel_id = (parcel_id or "").strip()
        barcode = (barcode or "").strip()
        if not parcel_id or not barcode:
            raise DrillError("包裹号和条码都不能为空")
        grams = float(gross_grams)
        if grams <= 0:
            raise DrillError("称重必须大于 0")
        with self.lock:
            conn = self._conn()
            try:
                now = db.now_iso()
                scan_id = db.add_upstream_input(
                    conn, "scan", parcel_id,
                    {"barcode": barcode, "operator": operator},
                    received_at=now,
                )
                weight_id = db.add_upstream_input(
                    conn, "weight", parcel_id,
                    {"gross_grams": grams, "operator": operator},
                    received_at=now,
                )
                db.add_audit(
                    conn, "experiment_scene",
                    f"baseline target parcel={parcel_id} placed upstream with "
                    f"both originals (#{scan_id} scan, #{weight_id} weight); "
                    f"not ingested, not booked",
                )
                conn.commit()
                return {
                    "parcel_id": parcel_id,
                    "scan_input_id": scan_id,
                    "weight_input_id": weight_id,
                    "upstream_count": db.upstream_count(conn),
                }
            finally:
                conn.close()

    def reset(self) -> dict:
        with self.lock:
            conn = self._conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for table in ("ledger", "scans", "weights", "upstream_inputs",
                              "checkpoints", "save_attempts", "audit_log",
                              "settings"):
                    conn.execute(f"DELETE FROM {table}")
                db.add_audit(conn, "reset", "all drill state cleared")
                conn.commit()
                with self._progress_lock:
                    self._progress = None
                return {"reset": True}
            finally:
                conn.close()

    # -- read side -------------------------------------------------------

    def state(self) -> dict:
        conn = self._conn()
        try:
            latest = db.latest_checkpoint(conn)
            attempt = db.last_attempt(conn)
            pending = txn.pending_pairs(conn)
            return {
                "paused": db.is_paused(conn),
                "ledger": txn.ledger_rows(conn),
                "pending": [
                    {"parcel_id": p.parcel_id,
                     "has_scan": p.scan is not None,
                     "has_weight": p.weight is not None,
                     "scan": p.scan, "weight": p.weight}
                    for p in pending
                ],
                "upstream": db.upstream_rows(conn),
                "checkpoint": latest,
                "checkpoints": db.recent_checkpoints(conn),
                "attempt": attempt,
                "attempts": db.recent_attempts(conn),
                "audit": db.recent_audit(conn),
                "counts": {
                    "ledger": db.ledger_count(conn),
                    "staged": db.staged_count(conn),
                    "upstream": db.upstream_count(conn),
                },
                "active_save": self.active_save(),
                "save_elapsed_ms": self.save_elapsed_ms(),
                "save_in_flight": self.save_in_flight(),
            }
        finally:
            conn.close()
