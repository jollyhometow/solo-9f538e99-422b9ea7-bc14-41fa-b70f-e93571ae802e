#!/usr/bin/env python3
"""Operator self-check for the process-interruption experiment.

Runs the complete drill without a browser:

  1. builds the required committed scene (one successful wait checkpoint +
     one unbooked parcel whose scan/weight originals are both upstream);
  2. runs both interruption trials with real SIGKILL child processes at the
     two designated points, recovering each trial DB in a fresh process;
  3. keeps a live intake traffic stream running during the round;
  4. prints the recovered checkpoint / resend-able originals / ledger for
     each case and an explicit PASS/FAIL checklist.

Usage (from the repository root, with the project dependencies installed):

    python scripts/selfcheck_experiment.py

The script writes trial databases under ``data/selfcheck/<timestamp>/``
(ignored by git) and prints that directory so the artifacts can be inspected.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from qc.chaos import ExperimentService
from qc.checkpoint import CheckpointManager


def main() -> int:
    run_root = ROOT / "data" / "selfcheck" / time.strftime("%Y%m%d-%H%M%S")
    run_root.mkdir(parents=True, exist_ok=True)
    live_db = run_root / "live.qc.db"
    exp_dir = run_root / "experiments"

    manager = CheckpointManager(str(live_db))
    manager.recover_on_startup()
    svc = ExperimentService(manager, exp_root=exp_dir, project_root=ROOT)

    print(f"[1/4] preparing standard scene in {live_db}")
    profile = svc.prepare_standard_scene()
    target = profile["targets"][-1]
    print(f"      baseline checkpoint #{profile['latest_checkpoint_id']} "
          f"target={target['parcel_id']} upstream_ids={target['upstream_ids']}")
    if not profile["ready"]:
        print("FAIL: scene not ready:", profile["missing"])
        return 1

    print("[2/4] running two interruption rounds with live intake traffic")
    run_id = svc.start_run(with_traffic=True, traffic_interval=0.05)
    deadline = time.time() + 180
    run = None
    while time.time() < deadline:
        run = svc.state()["current_run"]
        if run and run["status"] in ("completed", "failed"):
            break
        time.sleep(0.2)
    if run is None or run["status"] != "completed":
        print("FAIL: round did not complete:", None if run is None else run.get("error"))
        return 1

    print(f"      run={run_id} round={run['metrics']['round_duration_ms']:.0f} ms "
          f"peak_retained_dbs={run['metrics']['peak_dbs_in_round']}")
    traffic = run.get("live_traffic") or {}
    print(f"      live traffic: {traffic.get('submitted_pairs')} pairs, "
          f"errors={traffic.get('errors')}, "
          f"live ledger {traffic.get('live_ledger_before')} -> "
          f"{traffic.get('live_ledger_after')}")

    print("[3/4] recovered state per case")
    failures: list[str] = []
    for case in run["cases"]:
        ev = case["evaluation"]
        rec = case.get("recovery") or {}
        cp = (rec.get("checkpoint") or {}).get("id")
        print(f"  - {case['key']:11s} verdict={ev['verdict']:14s} "
              f"point_reached={ev['point_reached']} kill_rc={case['kill']['returncode']} "
              f"recovered_cp=#{cp} target_ledger={ev.get('target_ledger_count')} "
              f"target_upstream={ev.get('target_upstream_count')}")
        if ev["reasons"]:
            for reason in ev["reasons"]:
                print(f"      ! {reason}")
        rs = case["resend"]["evaluation"]
        print(f"      resend check: {rs['verdict']} "
              f"cp=#{rs.get('checkpoint_id_after')} "
              f"target_ledger={rs.get('target_ledger_count')} "
              f"upstream={rs.get('target_upstream_count')}")
        if ev["verdict"] != "match" or rs["verdict"] != "match":
            failures.append(case["key"])

    print("[4/4] checklist")
    checks = [
        ("pre_commit 到达指定中断点(SIGKILL)",
         run["cases"][0]["evaluation"]["point_reached"]
         and run["cases"][0]["kill"]["returncode"] == -9),
        ("pre_commit 恢复旧检查点 #1",
         run["cases"][0]["recovery"]["checkpoint"]["id"] == 1),
        ("pre_commit 目标未入账且两路原件仍在上游",
         run["cases"][0]["evaluation"]["target_ledger_count"] == 0
         and run["cases"][0]["evaluation"]["target_upstream_count"] == 2),
        ("pre_commit 重送后配齐包裹只入账一次",
         run["cases"][0]["resend"]["evaluation"]["target_ledger_count"] == 1),
        ("post_commit 到达指定中断点(SIGKILL)",
         run["cases"][1]["evaluation"]["point_reached"]
         and run["cases"][1]["kill"]["returncode"] == -9),
        ("post_commit 恢复新检查点 (#2)",
         run["cases"][1]["recovery"]["checkpoint"]["id"] == 2),
        ("post_commit 目标入账恰好一次且原件已删除",
         run["cases"][1]["evaluation"]["target_ledger_count"] == 1
         and run["cases"][1]["evaluation"]["target_upstream_count"] == 0),
        ("试验期间现场持续收件且零错误",
         traffic.get("errors") == 0 and traffic.get("submitted_pairs", 0) >= 3
         and (traffic.get("live_ledger_delta") or 0) >= 3),
        ("整轮耗时与试验库份数已记录",
         run["metrics"].get("round_duration_ms", 0) > 0
         and run["metrics"].get("peak_dbs_in_round") == 3),
    ]
    for label, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            failures.append(label)

    print(f"\nArtifacts: {exp_dir / 'runs' / run_id}")
    print("SUMMARY:", "ALL CHECKS PASSED" if not failures else f"FAILURES: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
