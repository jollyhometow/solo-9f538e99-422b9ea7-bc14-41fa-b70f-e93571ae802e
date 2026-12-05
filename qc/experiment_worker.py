"""Subprocess entry points for the process-interruption experiment.

The orchestrator (``qc.chaos.ExperimentService``) spawns these as *fresh
operating-system processes* so that a SIGKILL at a drill hook is a real
sudden process exit and the recovery command opens the trial database in a
brand-new process, mirroring a service restart.

Commands
--------
``save``
    Open a trial database and run the unchanged
    :meth:`qc.checkpoint.CheckpointManager.start_save` ``wait`` flow.  With
    ``--kill-point`` the in-process drill hook SIGKILLs this process at the
    requested point (and writes the marker itself).

``recover``
    Open a trial database, run :meth:`CheckpointManager.recover_on_startup`
    -- the same startup recovery the web app runs -- and write the recovered
    checkpoint / ledger / upstream view as JSON for the orchestrator and
    the web page.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import chaos, db


def _write_json(path: str, payload: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(target)


def cmd_save(args: argparse.Namespace) -> int:
    # Also accept the point on the command line (the orchestrator passes it
    # both as an argument and via the environment).
    if args.kill_point:
        os.environ["QC_KILL_POINT"] = args.kill_point
    if args.marker:
        os.environ["QC_KILL_MARKER"] = args.marker

    from .checkpoint import CheckpointManager

    manager = CheckpointManager(args.db)
    # Schema is copied from the baseline, but init is idempotent and makes
    # sure WAL is enabled exactly like the real service startup.
    db.init_db(args.db)

    accepted = manager.start_save(
        mode="wait", operator="experiment-worker", delay_seconds=0.0
    )

    deadline = time.monotonic() + args.timeout
    progress: dict | None = None
    while time.monotonic() < deadline:
        progress = manager.active_save()
        if progress and progress.get("status") in {
            "succeeded", "failed", "error"
        }:
            break
        time.sleep(0.02)
    else:
        _write_json(args.result, {
            "ok": False,
            "error": f"save did not reach a terminal state within {args.timeout}s",
            "accepted": accepted,
            "progress": manager.active_save(),
        })
        return 124

    # Let the background worker's final bookkeeping (post-save flush) finish
    # for the non-killed (resend / missed-point) runs.  Kill runs never get
    # here because the hook terminates the process.
    bg = getattr(manager, "_bg", None)
    if bg is not None:
        bg.join(timeout=5)

    _write_json(args.result, {
        "ok": progress.get("status") == "succeeded",
        "accepted": accepted,
        "progress": progress,
    })
    return 0 if progress.get("status") == "succeeded" else 3


def cmd_recover(args: argparse.Namespace) -> int:
    report = chaos.collect_recovery_report(args.db)
    _write_json(args.out, report)
    print(args.out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m qc.experiment_worker",
        description="Process-interruption experiment worker.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_save = sub.add_parser("save", help="run the wait save flow on a trial DB")
    p_save.add_argument("--db", required=True, help="trial SQLite database path")
    p_save.add_argument(
        "--kill-point", default="",
        help="optional drill point: after_delete_before_commit | "
             "after_commit_before_report",
    )
    p_save.add_argument("--marker", default="",
                        help="path for the kill-point marker JSON")
    p_save.add_argument("--result", default="",
                        help="path for the worker result JSON")
    p_save.add_argument("--timeout", type=float, default=45.0)
    p_save.set_defaults(func=cmd_save)

    p_rec = sub.add_parser("recover", help="recover a trial DB in this process")
    p_rec.add_argument("--db", required=True)
    p_rec.add_argument("--out", required=True, help="recovery report JSON path")
    p_rec.set_defaults(func=cmd_recover)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "save" and not args.result:
        args.result = str(Path(args.db).resolve().parent / "worker-result.json")
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
