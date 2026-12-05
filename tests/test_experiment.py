"""Process-interruption experiment tests.

These tests exercise the real orchestration: each trial spawns actual
subprocesses running ``python -m qc.experiment_worker``, SIGKILLs them at
the drill hook points, and opens every trial database in a *fresh* recovery
process.  No mocks of the process lifecycle.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qc.app import create_app
from qc.chaos import (
    ExperimentService,
    copy_database_online,
    inspect_database,
)
from qc.checkpoint import CheckpointManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def wait_run_finished(svc: ExperimentService, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = svc.state()
        run = state["current_run"]
        if run is not None and run["status"] in ("completed", "failed"):
            return run
        time.sleep(0.1)
    raise AssertionError("experiment round did not finish in time")


def wait_api_run(client, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = client.get("/api/experiment/state").get_json()
        run = state["current_run"]
        if run is not None and run["status"] in ("completed", "failed"):
            return run
        time.sleep(0.15)
    raise AssertionError("API experiment round did not finish in time")


@pytest.fixture()
def live_manager(tmp_path) -> CheckpointManager:
    manager = CheckpointManager(str(tmp_path / "live.qc.db"))
    manager.recover_on_startup()
    return manager


@pytest.fixture()
def service(live_manager, tmp_path) -> ExperimentService:
    return ExperimentService(
        live_manager, exp_root=tmp_path / "experiments",
        project_root=PROJECT_ROOT,
    )


def test_standard_scene_has_checkpoint_and_dual_origin_target(service):
    profile = service.prepare_standard_scene()
    assert profile["ready"] is True
    assert profile["latest_checkpoint_id"] == 1
    target = profile["targets"][-1]
    assert target["parcel_id"].endswith("-TARGET")
    conn = service.manager._conn()
    try:
        rows = conn.execute(
            "SELECT kind FROM upstream_inputs WHERE parcel_id = ? ORDER BY kind",
            (target["parcel_id"],),
        ).fetchall()
        assert [r["kind"] for r in rows] == ["scan", "weight"]
        assert conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE parcel_id = ?",
            (target["parcel_id"],),
        ).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 1
    finally:
        conn.close()


def test_full_round_two_kill_points_recover_correctly(service, live_manager):
    profile = service.prepare_standard_scene()
    target = profile["targets"][-1]

    run_id = service.start_run(with_traffic=False)
    run = wait_run_finished(service)
    assert run["run_id"] == run_id
    assert run["status"] == "completed", run.get("error")
    assert run["error"] is None

    # Round telemetry: one baseline copy + two independent case DBs coexist.
    metrics = run["metrics"]
    assert metrics["round_duration_ms"] > 0
    assert metrics["peak_dbs_in_round"] == 3
    assert metrics["case_db_count"] == 2
    assert metrics["retained_dbs_in_run"] == 3
    assert service.metrics["max_retained_dbs"] >= 3
    assert Path(run["baseline"]["db_path"]).exists()
    assert Path(service.exp_root / "metrics.json").exists()
    assert Path(service.exp_root / "runs" / run_id / "summary.json").exists()

    by_key = {c["key"]: c for c in run["cases"]}
    assert set(by_key) == {"pre_commit", "post_commit"}

    # ---- Case A: kill after upstream delete, before commit --------------
    pre = by_key["pre_commit"]
    assert pre["evaluation"]["verdict"] == "match", pre["evaluation"]
    assert pre["evaluation"]["point_reached"] is True
    assert pre["kill"]["marker"]["point"] == \
        "after_delete_before_commit"
    assert pre["kill"]["returncode"] == -9  # SIGKILL
    assert pre["kill"]["signal"] == 9

    pre_rec = pre["recovery"]
    assert pre_rec["checkpoint"]["id"] == profile["latest_checkpoint_id"] == 1
    assert pre_rec["recovery"]["interrupted_attempts"] >= 1
    assert pre["evaluation"]["target_ledger_count"] == 0
    assert pre["evaluation"]["target_upstream_count"] == 2
    pre_upstream = {u["id"] for u in pre_rec["upstream"]
                    if u["parcel_id"] == target["parcel_id"]}
    assert pre_upstream == set(target["upstream_ids"])
    # The killed attempt was marked interrupted by the fresh recovery process.
    assert any(a["status"] == "interrupted" for a in pre_rec["attempts"])
    # Resend through the existing wait flow books the parcel exactly once.
    assert pre["resend"]["evaluation"]["verdict"] == "match", \
        pre["resend"]["evaluation"]
    assert pre["resend"]["evaluation"]["target_ledger_count"] == 1
    assert pre["resend"]["evaluation"]["target_upstream_count"] == 0
    assert pre["resend"]["evaluation"]["checkpoint_id_after"] > 1

    # ---- Case B: kill after commit, before reporting success -------------
    post = by_key["post_commit"]
    assert post["evaluation"]["verdict"] == "match", post["evaluation"]
    assert post["evaluation"]["point_reached"] is True
    assert post["kill"]["marker"]["point"] == \
        "after_commit_before_report"
    assert post["kill"]["returncode"] == -9
    assert post["kill"]["signal"] == 9

    post_rec = post["recovery"]
    assert post_rec["checkpoint"]["id"] == 2  # new checkpoint in the copy
    assert post_rec["checkpoint"]["id"] > profile["latest_checkpoint_id"]
    assert post["evaluation"]["target_ledger_count"] == 1
    assert post["evaluation"]["target_upstream_count"] == 0
    assert all(u["parcel_id"] != target["parcel_id"]
               for u in post_rec["upstream"])
    # The committed attempt stayed succeeded and points at the new checkpoint.
    latest_attempt = post_rec["attempts"][0]
    assert latest_attempt["status"] == "succeeded"
    assert latest_attempt["checkpoint_id"] == 2
    # Ledger has one row per parcel, target included exactly once.
    ledger_ids = [r["parcel_id"] for r in post_rec["ledger"]]
    assert ledger_ids.count(target["parcel_id"]) == 1
    assert len(ledger_ids) == len(set(ledger_ids))
    # A further save during resend must not duplicate the booking.
    assert post["resend"]["evaluation"]["verdict"] == "match", \
        post["resend"]["evaluation"]
    assert post["resend"]["evaluation"]["target_ledger_count"] == 1

    # ---- The live scene database was only read, never written by trials --
    live_profile = inspect_database(live_manager.db_path)
    assert live_profile["latest_checkpoint_id"] == 1
    assert live_profile["ledger_count"] == 1  # only the BASE parcel
    assert live_profile["upstream_count"] == 2  # the TARGET originals
    live_target = [t for t in live_profile["targets"]
                   if t["parcel_id"] == target["parcel_id"]]
    assert len(live_target) == 1


def test_live_intake_continues_during_round(service, live_manager):
    service.prepare_standard_scene()
    ledger_before = live_manager.state()["counts"]["ledger"]

    run_id = service.start_run(with_traffic=True, traffic_interval=0.05)
    run = wait_run_finished(service)
    assert run["run_id"] == run_id
    assert run["status"] == "completed", run.get("error")

    traffic = run["live_traffic"]
    assert traffic is not None
    assert traffic["errors"] == 0
    assert traffic["submitted_pairs"] >= 3  # round lasts long enough
    assert traffic["live_ledger_delta"] >= 3
    assert traffic["live_ledger_after"] > ledger_before
    # Traffic parcels are in the LIVE database only.
    state = live_manager.state()
    live_pids = {r["parcel_id"] for r in state["ledger"]}
    assert any(pid.startswith("LIVE-") for pid in live_pids)
    # Experiment case databases live under the experiment root, separate.
    assert all("experiments" in c["artifacts"]["db"]
               for c in run["cases"])


def test_unreachable_kill_point_is_classified_missed_not_mismatch(
        service, tmp_path):
    profile = service.prepare_standard_scene()
    target = profile["targets"][-1]
    run_dir = service.exp_root / "runs" / "bogus-point-test"
    case_dir = run_dir / "cases" / "bogus"
    case_dir.mkdir(parents=True)
    case_db = case_dir / "qc.db"
    copy_database_online(service.manager.db_path, case_db)

    bogus_case = {
        "key": "bogus",
        "index": "C",
        "title": "不存在的中断点",
        "kill_point": "this_point_is_not_a_real_hook",
        "expectation": "用于验证「未到达指定中断点」分类",
        "expect_new_checkpoint": True,
        "expect_target_booked": True,
        "expect_target_upstream": False,
    }
    result = service.run_case("bogus-point-test", bogus_case, profile,
                             target, case_dir, case_db)
    ev = result["evaluation"]
    assert ev["verdict"] == "missed_point"
    assert ev["point_reached"] is False
    assert "未在指定中断点" in ev["reasons"][0]
    # The worker ran the save to normal completion instead of being killed.
    assert result["kill"]["marker"] is None
    assert result["kill"]["returncode"] == 0


def test_run_without_ready_scene_raises(tmp_path):
    # Fresh manager on an empty database: no checkpoint, no target.
    empty = CheckpointManager(str(tmp_path / "empty-live.db"))
    empty.recover_on_startup()
    svc2 = ExperimentService(empty, exp_root=tmp_path / "experiments2",
                              project_root=PROJECT_ROOT)
    with pytest.raises(Exception, match="前置条件"):
        svc2.start_run(with_traffic=False)


def test_experiment_api_end_to_end(tmp_path):
    app = create_app(str(tmp_path / "web-live.db"),
                     exp_root=str(tmp_path / "web-exp"))
    client = app.test_client()

    # Before preparation the run is rejected with a clear 400.
    resp = client.post("/api/experiment/run", json={"live_traffic": False})
    assert resp.status_code == 400
    assert "前置条件" in resp.get_json()["error"]

    # One-click standard scene through the HTTP API.
    resp = client.post("/api/experiment/prepare-scene", json={})
    assert resp.status_code == 200
    prepared = resp.get_json()
    assert prepared["ok"] is True and prepared["ready"] is True

    # Manual live traffic toggle works and counts submissions.
    resp = client.post("/api/experiment/traffic",
                       json={"enabled": True, "interval_seconds": 0.05})
    assert resp.status_code == 200
    time.sleep(0.4)
    state = client.get("/api/experiment/state").get_json()
    assert state["traffic"]["running"] is True
    assert state["traffic"]["submitted_pairs"] >= 1
    client.post("/api/experiment/traffic", json={"enabled": False})

    # Run the round via the API and poll until done.
    resp = client.post("/api/experiment/run",
                       json={"live_traffic": False})
    assert resp.status_code == 202
    run = wait_api_run(client)
    assert run["status"] == "completed", run.get("error")
    verdicts = {c["key"]: c["evaluation"]["verdict"] for c in run["cases"]}
    assert verdicts == {"pre_commit": "match", "post_commit": "match"}

    # State endpoint exposes history and the retained-db footprint.
    state = client.get("/api/experiment/state").get_json()
    assert state["runs"] and state["retained_dbs_now"] >= 3
    assert state["metrics"]["rounds"] >= 1

    # The page renders the new panel and the JS/CSS assets are served.
    page = client.get("/").get_data(as_text=True)
    assert "进程中断试验" in page
    assert "/static/app.js" in page
    js = client.get("/static/app.js")
    assert js.status_code == 200 and "renderExperimentCases" in js.get_data(
        as_text=True)
    css = client.get("/static/style.css")
    assert css.status_code == 200 and "case-card" in css.get_data(as_text=True)


def test_worker_cli_recover_reports_state(tmp_path):
    """Directly exercise the recover CLI entry point as a new process."""
    live = tmp_path / "live.db"
    manager = CheckpointManager(str(live))
    manager.recover_on_startup()
    svc = ExperimentService(manager, exp_root=tmp_path / "exp",
                            project_root=PROJECT_ROOT)
    svc.prepare_standard_scene()
    case_db = tmp_path / "case.db"
    copy_database_online(live, case_db)

    out = tmp_path / "recovery.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "qc.experiment_worker", "recover",
         "--db", str(case_db), "--out", str(out)],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True,
        timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["checkpoint"]["id"] == 1
    assert any(t["parcel_id"].endswith("-TARGET")
               for t in report["upstream"])
