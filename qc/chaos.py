"""Process-interruption experiment orchestration for the drill page.

The experiment answers one question: *does a checkpoint survive a sudden
process exit, and does recovery pick the right point?*

A round works like this::

    live scene DB (the running QC service keeps using it)
        |  online backup (consistent committed copy)
        v
    <run>/baseline/scene.db            <- the one committed scene both cases start from
        |  backup
        +--> <run>/cases/pre_commit/qc.db   (kill after upstream delete, before commit)
        +--> <run>/cases/post_commit/qc.db  (kill after commit, before report)

For every case the orchestrator:

1. spawns a **real child process** (``python -m qc.experiment_worker save``)
   that runs the unchanged ``wait`` save flow against the case database;
   the process is SIGKILLed at the designated hook point and writes a
   marker first;
2. spawns a **second, fresh process** (``... recover``) that opens the case
   database and runs the same startup recovery as the web service;
3. evaluates the recovered checkpoint / resend-able originals / ledger and
   classifies the case as ``match`` / ``mismatch`` / ``missed_point`` /
   ``error`` -- "did not reach the designated interruption point" is kept
   strictly separate from "reached it but the recovered state is wrong";
4. optionally proves the resend path with another normal ``wait`` save in a
   fresh worker plus another fresh recovery read.

Every trial writes only inside its own case directory; the live service
database is only read (via the SQLite online backup API) and keeps receiving
and booking records while the round runs.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path

from . import db
from .checkpoint import (
    KILL_POINT_AFTER_COMMIT_BEFORE_REPORT,
    KILL_POINT_AFTER_DELETE_BEFORE_COMMIT,
    CheckpointManager,
    DrillError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXP_DIR = PROJECT_ROOT / "data" / "experiments"

#: The two interruption trials, in display order.
CASES: list[dict] = [
    {
        "key": "pre_commit",
        "index": "A",
        "title": "删原件后 · 提交事务前强杀",
        "kill_point": KILL_POINT_AFTER_DELETE_BEFORE_COMMIT,
        "expectation": (
            "恢复到旧检查点；删除随事务回滚，两路原件仍在上游、可重送；"
            "目标包裹未入账"
        ),
        "expect_new_checkpoint": False,
        "expect_target_booked": False,
        "expect_target_upstream": True,
    },
    {
        "key": "post_commit",
        "index": "B",
        "title": "事务提交后 · 报告成功前强杀",
        "kill_point": KILL_POINT_AFTER_COMMIT_BEFORE_REPORT,
        "expectation": (
            "恢复到新检查点；已确认原件已从上游删除；配齐的包裹只入账一次"
        ),
        "expect_new_checkpoint": True,
        "expect_target_booked": True,
        "expect_target_upstream": False,
    },
]

VERDICT_MATCH = "match"
VERDICT_MISMATCH = "mismatch"
VERDICT_MISSED_POINT = "missed_point"
VERDICT_ERROR = "error"

_TERMINAL_SAVE_STATUSES = {"succeeded", "failed", "error"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def read_json(path: str | Path) -> dict | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_json_atomic(path: str | Path, payload: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False),
        encoding="utf-8",
    )
    tmp.replace(p)


def count_db_files(root: str | Path) -> int:
    """Count retained SQLite database files (``*.db``, excluding WAL sidecars)."""
    root = Path(root)
    if not root.exists():
        return 0
    return sum(1 for p in root.rglob("*.db") if p.is_file())


def copy_database_online(src: str | Path, dst: str | Path,
                         retries: int = 5) -> None:
    """Copy a committed SQLite database with the online backup API.

    Works while the source service has the database open in WAL mode and
    even while it is writing: the backup yields a consistent snapshot of
    committed pages.  A plain file copy of ``qc.db`` would miss committed
    frames still in ``qc.db-wal``.
    """
    src = str(src)
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        side = Path(str(dst) + suffix)
        if side.exists():
            side.unlink()
    last_exc: Exception | None = None
    for attempt in range(retries):
        src_conn = sqlite3.connect(src, timeout=30)
        dst_conn = sqlite3.connect(str(dst), timeout=30)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            return
        except sqlite3.Error as exc:  # pragma: no cover - busy retry path
            last_exc = exc
            time.sleep(0.1 * (attempt + 1))
        finally:
            dst_conn.close()
            src_conn.close()
    raise DrillError(f"无法一致地复制现场数据库 {src}: {last_exc}")


def inspect_database(db_path: str | Path) -> dict:
    """Profile a committed scene database for the experiment preconditions.

    Required shape: at least one successful checkpoint and at least one
    parcel that is absent from the ledger while both a ``scan`` and a
    ``weight`` original still exist in ``upstream_inputs``.
    """
    conn = db.connect(str(db_path))
    try:
        latest = db.latest_checkpoint(conn)
        checkpoint_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM checkpoints"
        ).fetchone()["n"]
        ledger_ids = {
            str(r["parcel_id"])
            for r in conn.execute("SELECT parcel_id FROM ledger").fetchall()
        }
        upstream = db.upstream_rows(conn)
        groups: dict[str, list[dict]] = {}
        for row in upstream:
            groups.setdefault(row["parcel_id"], []).append(row)

        targets: list[dict] = []
        for parcel_id, items in groups.items():
            kinds = {item["kind"] for item in items}
            if parcel_id in ledger_ids:
                continue
            if "scan" in kinds and "weight" in kinds:
                scan = next(i for i in items if i["kind"] == "scan")
                weight = next(i for i in items if i["kind"] == "weight")
                targets.append({
                    "parcel_id": parcel_id,
                    "scan_input_id": scan["id"],
                    "weight_input_id": weight["id"],
                    "upstream_ids": sorted(i["id"] for i in items),
                    "upstream_kinds": sorted(kinds),
                })
        targets.sort(key=lambda t: t["weight_input_id"])
        profile = {
            "db_path": str(db_path),
            "latest_checkpoint_id": latest["id"] if latest else None,
            "checkpoint_count": int(checkpoint_rows),
            "ledger_count": len(ledger_ids),
            "upstream_count": len(upstream),
            "targets": targets,
            "ready": latest is not None and bool(targets),
            "missing": [],
        }
        if latest is None:
            profile["missing"].append("没有成功检查点（先在现场做一次 wait 保存）")
        if not targets:
            profile["missing"].append(
                "没有「未入账且扫码、称重两路原件都还在上游」的包裹"
            )
        return profile
    finally:
        conn.close()


def choose_target(profile: dict) -> dict:
    targets = profile.get("targets") or []
    if not targets:
        raise DrillError("基线快照中找不到符合条件的目标包裹")
    # Prefer the deterministic standard-scene marker when present; otherwise
    # the most recently added complete pair.
    scene = [t for t in targets if str(t["parcel_id"]).startswith("SCENE-")]
    return (scene[-1] if scene else targets[-1])


def wait_for_save_terminal(manager: CheckpointManager,
                           timeout: float = 45.0) -> dict:
    """Block until the manager's background save reaches a terminal state."""
    deadline = time.monotonic() + timeout
    progress: dict | None = None
    while time.monotonic() < deadline:
        progress = manager.active_save()
        if progress and progress.get("status") in _TERMINAL_SAVE_STATUSES:
            return progress
        time.sleep(0.05)
    raise DrillError(f"等待保存结束超时（{timeout}s）: {progress}")


def collect_recovery_report(db_path: str | Path) -> dict:
    """Open a trial DB in-process, recover, and collect the page-facing view.

    The experiment worker calls this inside a *fresh subprocess*; the
    orchestrator itself never opens the trial databases for recovery.
    """
    manager = CheckpointManager(str(db_path))
    recovery = manager.recover_on_startup()
    state = manager.state()
    return {
        "db_path": str(db_path),
        "recovered_at": now_iso(),
        "recovery": recovery,
        "checkpoint": state["checkpoint"],
        "ledger": state["ledger"],
        "upstream": state["upstream"],
        "attempts": state["attempts"],
        "counts": state["counts"],
    }


# ---------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------


def _target_ledger_rows(report: dict, parcel_id: str) -> list[dict]:
    return [r for r in report.get("ledger", []) if r.get("parcel_id") == parcel_id]


def _target_upstream_rows(report: dict, parcel_id: str) -> list[dict]:
    return [u for u in report.get("upstream", []) if u.get("parcel_id") == parcel_id]


def evaluate_case(case: dict, profile: dict, target: dict,
                  kill_info: dict | None, recovery: dict | None) -> dict:
    """Classify one trial's post-recovery state against its expectations."""
    reasons: list[str] = []
    marker = (kill_info or {}).get("marker")
    point_reached = bool(marker and marker.get("point") == case["kill_point"])
    signal = (kill_info or {}).get("signal")
    returncode = (kill_info or {}).get("returncode")

    if not point_reached:
        return {
            "verdict": VERDICT_MISSED_POINT,
            "point_reached": False,
            "reasons": [
                ("试验进程未在指定中断点被强制终止"
                 f"（returncode={returncode}, signal={signal}, "
                 f"marker={'无' if not marker else marker.get('point')}）；"
                 "不能据此判定检查点恢复正确"),
            ],
            "checkpoint_id_after": (recovery or {}).get("checkpoint", {}).get("id")
            if recovery else None,
            "target_ledger_count": len(_target_ledger_rows(recovery or {},
                                                            target["parcel_id"]))
            if recovery else 0,
            "target_upstream_count": len(_target_upstream_rows(recovery or {},
                                                              target["parcel_id"]))
            if recovery else 0,
        }

    if recovery is None:
        return {
            "verdict": VERDICT_ERROR,
            "point_reached": True,
            "reasons": ["恢复进程未产出报告"],
        }

    old_cp = profile["latest_checkpoint_id"]
    cp = recovery.get("checkpoint") or {}
    new_cp_id = cp.get("id")
    parcel_id = target["parcel_id"]
    ledger_rows = _target_ledger_rows(recovery, parcel_id)
    upstream_rows = _target_upstream_rows(recovery, parcel_id)
    upstream_ids = {u["id"] for u in upstream_rows}
    expected_upstream_ids = set(target["upstream_ids"])
    attempts = recovery.get("attempts") or []
    interrupted = [a for a in attempts if a.get("status") == "interrupted"]

    if case["expect_new_checkpoint"]:
        if new_cp_id is None or old_cp is None or new_cp_id <= old_cp:
            reasons.append(
                f"应恢复到新检查点（id > 旧 #{old_cp}），实际 #{new_cp_id}"
            )
        if not any(a.get("status") == "succeeded"
                   and a.get("checkpoint_id") == new_cp_id for a in attempts):
            reasons.append(
                f"提交后的保存尝试应记录为 succeeded 且指向检查点 #{new_cp_id}"
            )
        if len(ledger_rows) != 1:
            reasons.append(
                f"目标包裹 {parcel_id} 台账应有且仅有 1 行，实际 {len(ledger_rows)} 行"
            )
        if ledger_rows and len({r["parcel_id"] for r in recovery.get("ledger", [])}) \
                != len(recovery.get("ledger", [])):
            reasons.append("台账出现重复包裹行")
        if upstream_ids:
            reasons.append(
                f"已确认原件应已从上游删除，目标包裹仍剩 {len(upstream_rows)} 条"
                f"（ids={sorted(upstream_ids)}）"
            )
    else:
        if new_cp_id != old_cp:
            reasons.append(
                f"提交前中断应恢复旧检查点 #{old_cp}，实际恢复到 #{new_cp_id}"
            )
        if len(ledger_rows) != 0:
            reasons.append(
                f"提交前事务已回滚，目标包裹不应入账，实际台账 {len(ledger_rows)} 行"
            )
        if upstream_ids != expected_upstream_ids:
            missing = expected_upstream_ids - upstream_ids
            extra = upstream_ids - expected_upstream_ids
            reasons.append(
                "两路原件应随事务回滚仍在上游"
                f"（期望 ids={sorted(expected_upstream_ids)}，"
                f"实际 ids={sorted(upstream_ids)}"
                f"{f'，缺失 {sorted(missing)}' if missing else ''}"
                f"{f'，多出 {sorted(extra)}' if extra else ''}）"
            )
        if not interrupted:
            reasons.append("被强杀的保存尝试在恢复后应标记为 interrupted")

    verdict = VERDICT_MATCH if not reasons else VERDICT_MISMATCH
    return {
        "verdict": verdict,
        "point_reached": True,
        "reasons": reasons,
        "old_checkpoint_id": old_cp,
        "checkpoint_id_after": new_cp_id,
        "target_ledger_count": len(ledger_rows),
        "target_upstream_count": len(upstream_rows),
        "interrupted_attempts": len(interrupted),
        "recovery_summary": recovery.get("recovery"),
    }


def evaluate_resend(case: dict, target: dict,
                    resend_recovery: dict | None) -> dict:
    """Verify the resend path after the crash recovery."""
    if resend_recovery is None:
        return {"verdict": VERDICT_ERROR, "reasons": ["重送恢复进程未产出报告"]}
    parcel_id = target["parcel_id"]
    ledger_rows = _target_ledger_rows(resend_recovery, parcel_id)
    upstream_rows = _target_upstream_rows(resend_recovery, parcel_id)
    cp = resend_recovery.get("checkpoint") or {}
    reasons: list[str] = []
    if len(ledger_rows) != 1:
        reasons.append(
            f"重送 wait 保存后目标包裹应恰好入账 1 次，实际 {len(ledger_rows)} 行"
        )
    if upstream_rows:
        reasons.append(
            f"重送确认后目标原件应全部删除，上游仍剩 {len(upstream_rows)} 条"
        )
    ledger = resend_recovery.get("ledger", [])
    if len({r["parcel_id"] for r in ledger}) != len(ledger):
        reasons.append("重送后台账出现重复包裹行")
    return {
        "verdict": VERDICT_MATCH if not reasons else VERDICT_MISMATCH,
        "reasons": reasons,
        "checkpoint_id_after": cp.get("id"),
        "target_ledger_count": len(ledger_rows),
        "target_upstream_count": len(upstream_rows),
    }


# ---------------------------------------------------------------------------
# service (lives inside the Flask process)
# ---------------------------------------------------------------------------


class ExperimentService:
    """Owns experiment directories, the round thread and live traffic."""

    def __init__(self, manager: CheckpointManager, exp_root: str | Path | None = None,
                 project_root: str | Path | None = None):
        self.manager = manager
        self.project_root = Path(project_root or PROJECT_ROOT)
        self.exp_root = Path(exp_root or os.environ.get("QC_EXP_DIR")
                             or DEFAULT_EXP_DIR)
        self.exp_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._run_thread: threading.Thread | None = None
        self._current_run: dict | None = None
        self._last_inspect: dict | None = None
        self._traffic_thread: threading.Thread | None = None
        self._traffic_stop: threading.Event | None = None
        self.traffic_stats: dict = {
            "running": False, "submitted_pairs": 0, "errors": 0,
            "last_parcel": None, "last_error": None,
            "started_at": None, "interval_seconds": 0.2,
        }
        self.metrics = self._load_metrics()

    # -- persistence of global footprints --------------------------------

    def _metrics_path(self) -> Path:
        return self.exp_root / "metrics.json"

    def _load_metrics(self) -> dict:
        data = read_json(self._metrics_path()) or {}
        return {
            "rounds": int(data.get("rounds", 0)),
            "max_retained_dbs": int(data.get("max_retained_dbs", 0)),
            "last_round_ms": data.get("last_round_ms"),
            "updated_at": data.get("updated_at"),
        }

    def _save_metrics(self) -> None:
        self.metrics["updated_at"] = now_iso()
        write_json_atomic(self._metrics_path(), self.metrics)

    def _list_run_summaries(self, limit: int = 10) -> list[dict]:
        runs_dir = self.exp_root / "runs"
        if not runs_dir.exists():
            return []
        summaries = []
        for run_dir in runs_dir.iterdir():
            summary = read_json(run_dir / "summary.json")
            if summary:
                summaries.append(summary)
        summaries.sort(key=lambda s: s.get("started_at", ""), reverse=True)
        return summaries[:limit]

    # -- read side --------------------------------------------------------

    def inspect_live(self) -> dict:
        profile = inspect_database(self.manager.db_path)
        self._last_inspect = profile
        return profile

    def state(self) -> dict:
        with self._lock:
            running = bool(self._run_thread and self._run_thread.is_alive())
            traffic = dict(self.traffic_stats)
            # The round thread mutates the live summary in place while the
            # Flask thread serializes it; hand out a stable deep copy.
            current = copy.deepcopy(self._current_run) if self._current_run else None
            return {
                "exp_root": str(self.exp_root),
                "project_root": str(self.project_root),
                "running": running,
                "current_run": current,
                "runs": self._list_run_summaries(),
                "metrics": dict(self.metrics),
                "traffic": traffic,
                "baseline": copy.deepcopy(self._last_inspect),
                "retained_dbs_now": count_db_files(self.exp_root),
            }

    # -- standard scene preparation on the LIVE database -----------------

    def prepare_standard_scene(self) -> dict:
        """Build the required committed scene in the live QC database.

        Adds one base parcel booked through a real ``wait`` checkpoint
        (the required successful checkpoint) and one unique target parcel
        whose two raw originals sit upstream un-ingested and un-booked.
        Everything goes through the existing manager flow; the experiment
        only ever copies this database afterwards.
        """
        with self._lock:
            # Let any operator-triggered save finish first.
            if self.manager.save_in_flight():
                wait_for_save_terminal(self.manager, timeout=60)
            # The demo needs the live site accepting and booking records.
            self.manager.set_paused(False, operator="experiment-prep")
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            marker = f"SCENE-{stamp}-{secrets.token_hex(2)}"
            base_pid = f"{marker}-BASE"
            target_pid = f"{marker}-TARGET"

            self.manager.submit_scan(
                base_pid, f"BC{secrets.token_hex(6).upper()}-B",
                operator="scene-prep",
            )
            self.manager.submit_weight(
                base_pid, round(120.0 + secrets.randbelow(800) / 10.0, 1),
                operator="scene-prep",
            )
            accepted = self.manager.start_save(
                mode="wait", operator="experiment-prep", delay_seconds=0.0,
            )
            progress = wait_for_save_terminal(self.manager, timeout=60)
            if progress.get("status") != "succeeded":
                raise DrillError(
                    f"标准现场的基准检查点保存失败: {progress.get('error')}"
                )
            base_cp = self.manager.state().get("checkpoint") or {}
            self.manager.add_upstream_pair(
                target_pid,
                barcode=f"BC{secrets.token_hex(6).upper()}-T",
                gross_grams=round(200.0 + secrets.randbelow(900) / 10.0, 1),
                operator="scene-prep",
            )
            profile = inspect_database(self.manager.db_path)
            profile["prepared_marker"] = marker
            profile["base_checkpoint_id"] = base_cp.get("id")
            profile["accepted_attempt_id"] = accepted.get("attempt_id")
            self._last_inspect = profile
            return {"ok": True, **profile}

    # -- live traffic during a round -------------------------------------

    def start_traffic(self, interval_seconds: float = 0.2) -> dict:
        with self._lock:
            if self._traffic_thread and self._traffic_thread.is_alive():
                return dict(self.traffic_stats)
            interval = max(0.02, min(float(interval_seconds or 0.2), 5.0))
            stop = threading.Event()
            self._traffic_stop = stop
            self.traffic_stats = {
                "running": True,
                "submitted_pairs": 0,
                "errors": 0,
                "last_parcel": None,
                "last_error": None,
                "started_at": now_iso(),
                "interval_seconds": interval,
            }
            thread = threading.Thread(
                target=self._traffic_loop, args=(interval, stop),
                name="qc-live-traffic", daemon=True,
            )
            self._traffic_thread = thread
            thread.start()
            return dict(self.traffic_stats)

    def stop_traffic(self) -> dict:
        with self._lock:
            if self._traffic_stop is not None:
                self._traffic_stop.set()
            thread = self._traffic_thread
        if thread is not None:
            thread.join(timeout=3)
        with self._lock:
            self.traffic_stats["running"] = False
            return dict(self.traffic_stats)

    def _traffic_loop(self, interval: float, stop: threading.Event) -> None:
        n = 0
        while not stop.is_set():
            n += 1
            pid = (f"LIVE-{datetime.now(UTC).strftime('%H%M%S')}"
                   f"-{secrets.token_hex(2)}-{n}")
            try:
                self.manager.submit_scan(
                    pid, f"BCLIVE{n:05d}{secrets.token_hex(2).upper()}",
                    operator="traffic",
                )
                self.manager.submit_weight(
                    pid, round(100.0 + (n % 60) + 0.5, 1),
                    operator="traffic",
                )
                self.traffic_stats["submitted_pairs"] += 1
                self.traffic_stats["last_parcel"] = pid
            except Exception as exc:  # noqa: BLE001 - traffic must keep going
                self.traffic_stats["errors"] += 1
                self.traffic_stats["last_error"] = str(exc)
            stop.wait(interval)
        self.traffic_stats["running"] = False

    # -- round orchestration ---------------------------------------------

    def start_run(self, *, with_traffic: bool = True,
                  traffic_interval: float = 0.2) -> str:
        with self._lock:
            if self._run_thread and self._run_thread.is_alive():
                raise DrillError("已有中断试验轮次正在运行，请等待本轮结束")
            profile = inspect_database(self.manager.db_path)
            if not profile["ready"]:
                raise DrillError(
                    "现场库还不满足试验前置条件：" + "；".join(profile["missing"])
                    + "。可点击「一键准备标准现场」。"
                )
            run_id = (datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
                      + "-" + secrets.token_hex(3))
            run_dir = self.exp_root / "runs" / run_id
            (run_dir / "baseline").mkdir(parents=True, exist_ok=True)
            (run_dir / "cases").mkdir(parents=True, exist_ok=True)
            summary = {
                "run_id": run_id,
                "started_at": now_iso(),
                "finished_at": None,
                "status": "running",
                "error": None,
                "live_db_path": self.manager.db_path,
                "with_traffic": bool(with_traffic),
                "traffic_interval": traffic_interval,
                "baseline": None,
                "target_parcel": None,
                "metrics": {},
                "live_traffic": None,
                "cases": [],
                "verdict_counts": {"match": 0, "mismatch": 0,
                                   "missed_point": 0, "error": 0},
            }
            self._current_run = summary
            self._write_summary(summary, run_dir)
            thread = threading.Thread(
                target=self._run_round_safe,
                args=(run_id, run_dir, summary, with_traffic, traffic_interval),
                name=f"qc-experiment-{run_id}", daemon=True,
            )
            self._run_thread = thread
            thread.start()
            return run_id

    def _run_round_safe(self, run_id: str, run_dir: Path, summary: dict,
                        with_traffic: bool, traffic_interval: float) -> None:
        try:
            self._run_round(run_id, run_dir, summary, with_traffic,
                            traffic_interval)
        except Exception as exc:  # noqa: BLE001 - record round-level failure
            summary["status"] = "failed"
            summary["error"] = f"{type(exc).__name__}: {exc}"
            summary["finished_at"] = now_iso()
            self._write_summary(summary, run_dir)
        finally:
            if with_traffic:
                try:
                    self.stop_traffic()
                except Exception:  # noqa: BLE001 - best-effort traffic stop
                    traceback.print_exc()

    def _run_round(self, run_id: str, run_dir: Path, summary: dict,
                   with_traffic: bool, traffic_interval: float) -> None:
        started_monotonic = time.monotonic()
        live_ledger_before = self.manager.state()["counts"]["ledger"]
        traffic_started = False
        if with_traffic:
            self.start_traffic(traffic_interval)
            traffic_started = True

        peak_dbs = 0
        try:
            # 1) One consistent committed copy of the live scene.
            baseline_db = run_dir / "baseline" / "scene.db"
            copy_database_online(self.manager.db_path, baseline_db)
            peak_dbs = max(peak_dbs, count_db_files(run_dir))

            profile = inspect_database(baseline_db)
            if not profile["ready"]:
                raise DrillError(
                    "基线快照不满足条件：" + "；".join(profile["missing"])
                )
            target = choose_target(profile)
            summary["baseline"] = {
                "db_path": str(baseline_db),
                "latest_checkpoint_id": profile["latest_checkpoint_id"],
                "checkpoint_count": profile["checkpoint_count"],
                "ledger_count": profile["ledger_count"],
                "upstream_count": profile["upstream_count"],
                "targets": profile["targets"],
            }
            summary["target_parcel"] = target["parcel_id"]
            self._write_summary(summary, run_dir)

            # 2) Two independent trial databases, both copied from the same
            #    baseline, each driven through the existing wait save flow.
            for case in CASES:
                case_dir = run_dir / "cases" / case["key"]
                case_dir.mkdir(parents=True, exist_ok=True)
                case_db = case_dir / "qc.db"
                copy_database_online(baseline_db, case_db)
                peak_dbs = max(peak_dbs, count_db_files(run_dir))
                self._update_retained_high_water()

                result = self.run_case(run_id, case, profile, target,
                                       case_dir, case_db)
                summary["cases"].append(result)
                summary["verdict_counts"][result["evaluation"]["verdict"]] = (
                    summary["verdict_counts"].get(
                        result["evaluation"]["verdict"], 0) + 1
                )
                self._write_summary(summary, run_dir)

            round_ms = (time.monotonic() - started_monotonic) * 1000.0
            retained_now = count_db_files(self.exp_root)
            summary["metrics"] = {
                "round_duration_ms": round(round_ms, 1),
                "peak_dbs_in_round": peak_dbs,
                "case_db_count": len(CASES),
                "baseline_db_count": 1,
                "retained_dbs_now": retained_now,
                "retained_dbs_in_run": count_db_files(run_dir),
            }
            self.metrics["rounds"] += 1
            self.metrics["last_round_ms"] = round(round_ms, 1)
            self.metrics["max_retained_dbs"] = max(
                self.metrics.get("max_retained_dbs", 0), retained_now, peak_dbs
            )
            self._save_metrics()

            if traffic_started:
                stats = self.stop_traffic()
                live_ledger_after = self.manager.state()["counts"]["ledger"]
                summary["live_traffic"] = {
                    **stats,
                    "live_ledger_before": live_ledger_before,
                    "live_ledger_after": live_ledger_after,
                    "live_ledger_delta": live_ledger_after - live_ledger_before,
                }
            summary["status"] = "completed"
            summary["finished_at"] = now_iso()
            self._write_summary(summary, run_dir)
        finally:
            if traffic_started and self.traffic_stats.get("running"):
                self.stop_traffic()

    # -- one case ---------------------------------------------------------

    def _subprocess_env(self, *, kill_point: str | None = None,
                        marker: str | None = None) -> dict[str, str]:
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("QC_KILL")
        }
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(self.project_root)
        env["QC_EXP_DIR"] = str(self.exp_root)
        if kill_point:
            env["QC_KILL_POINT"] = kill_point
        if marker:
            env["QC_KILL_MARKER"] = marker
        return env

    def _run_worker_save(self, case_db: Path, case_dir: Path,
                         kill_point: str | None, marker: Path | None,
                         *, timeout: float = 90.0) -> dict:
        """Run the save worker; returns kill/process outcome info."""
        result_path = case_dir / "worker-result.json"
        log_path = case_dir / "worker.stdout.log"
        cmd = [
            sys.executable, "-m", "qc.experiment_worker", "save",
            "--db", str(case_db),
            "--result", str(result_path),
            "--timeout", "45",
        ]
        if kill_point:
            cmd += ["--kill-point", kill_point]
        if marker is not None:
            cmd += ["--marker", str(marker)]

        log_fh = open(log_path, "wb")  # noqa: SIM115 - kept for the report
        started = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(self.project_root),
                env=self._subprocess_env(
                    kill_point=kill_point,
                    marker=str(marker) if marker else None),
                stdout=log_fh, stderr=subprocess.STDOUT,
            )
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                rc = proc.wait()
        finally:
            log_fh.close()
        elapsed_ms = (time.monotonic() - started) * 1000.0
        marker_data = read_json(marker) if marker is not None else None
        worker_result = read_json(result_path)
        tail = ""
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
        except OSError:
            pass
        return {
            "returncode": rc,
            "signal": -rc if isinstance(rc, int) and rc < 0 else None,
            "timed_out": timed_out,
            "elapsed_ms": round(elapsed_ms, 1),
            "marker": marker_data,
            "worker_result": worker_result,
            "log_tail": tail,
        }

    def _run_recovery_process(self, case_db: Path, out_path: Path,
                              *, timeout: float = 90.0) -> dict | None:
        cmd = [
            sys.executable, "-m", "qc.experiment_worker", "recover",
            "--db", str(case_db), "--out", str(out_path),
        ]
        try:
            proc = subprocess.run(
                cmd, cwd=str(self.project_root),
                env=self._subprocess_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode != 0:
            return {
                "_recovery_process_error": True,
                "returncode": proc.returncode,
                "output_tail": (proc.stdout or "")[-1200:],
            }
        return read_json(out_path)

    def run_case(self, run_id: str, case: dict, profile: dict, target: dict,
                 case_dir: Path, case_db: Path) -> dict:
        started = time.monotonic()
        marker_path = case_dir / "kill-point.json"
        if marker_path.exists():
            marker_path.unlink()

        kill_info = self._run_worker_save(
            case_db, case_dir, case["kill_point"], marker_path,
        )

        recovery_path = case_dir / "recovery.json"
        recovery = self._run_recovery_process(case_db, recovery_path)
        recovery_error = None
        if isinstance(recovery, dict) and recovery.get("_recovery_process_error"):
            recovery_error = recovery
            recovery = None

        evaluation = evaluate_case(case, profile, target, kill_info, recovery)

        # Resend / idempotency proof: a fresh normal wait-save worker against
        # the recovered database, then another fresh recovery read.
        resend_dir = case_dir / "resend"
        resend_dir.mkdir(parents=True, exist_ok=True)
        resend_save = self._run_worker_save(
            case_db, resend_dir, None, None, timeout=90.0,
        )
        resend_recovery_path = resend_dir / "recovery.json"
        resend_recovery = self._run_recovery_process(
            case_db, resend_recovery_path, timeout=90.0,
        )
        resend_evaluation = evaluate_resend(
            case, target,
            None if (isinstance(resend_recovery, dict)
                     and resend_recovery.get("_recovery_process_error"))
            else resend_recovery,
        )

        return {
            "key": case["key"],
            "index": case["index"],
            "title": case["title"],
            "kill_point": case["kill_point"],
            "expectation": case["expectation"],
            "run_id": run_id,
            "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
            "kill": {k: v for k, v in kill_info.items()
                     if k not in ("worker_result", "log_tail")},
            "worker_log_tail": kill_info.get("log_tail", ""),
            "recovery": recovery,
            "recovery_process_error": recovery_error,
            "evaluation": evaluation,
            "resend": {
                "save_returncode": resend_save["returncode"],
                "save_signal": resend_save["signal"],
                "save_elapsed_ms": resend_save["elapsed_ms"],
                "save_log_tail": resend_save.get("log_tail", ""),
                "recovery": resend_recovery,
                "evaluation": resend_evaluation,
            },
            "artifacts": {
                "db": str(case_db),
                "marker": str(marker_path),
                "recovery": str(recovery_path),
                "worker_log": str(case_dir / "worker.stdout.log"),
                "resend_recovery": str(resend_recovery_path),
            },
        }

    def _update_retained_high_water(self) -> None:
        total = count_db_files(self.exp_root)
        if total > self.metrics.get("max_retained_dbs", 0):
            self.metrics["max_retained_dbs"] = total
            self._save_metrics()

    def _write_summary(self, summary: dict, run_dir: Path) -> None:
        write_json_atomic(run_dir / "summary.json", summary)
