"""End-to-end drill scenarios exercised through the Flask test client.

Each scenario uses its own database file and a fresh app instance, so
"service restart" is simply constructing a second app over the same file.
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qc.app import create_app


def wait_for_save(client, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = client.get("/api/state").get_json()
        if not state["save_in_flight"]:
            return state
        time.sleep(0.1)
    raise AssertionError("save did not finish in time")


@pytest.fixture()
def dbpath(tmp_path):
    return str(tmp_path / "qc.db")


@pytest.fixture()
def client(dbpath):
    app = create_app(dbpath)
    return app.test_client()


def test_scan_and_weight_pair_into_one_ledger_row(client):
    r = client.post("/api/scan", json={"parcel_id": "P1", "barcode": "BC1"})
    assert r.status_code == 200
    state = client.get("/api/state").get_json()
    assert state["counts"]["ledger"] == 0
    assert state["pending"][0]["has_scan"] and not state["pending"][0]["has_weight"]

    r = client.post("/api/weight", json={"parcel_id": "P1", "gross_grams": 120.5})
    assert r.status_code == 200
    state = client.get("/api/state").get_json()
    assert [row["parcel_id"] for row in state["ledger"]] == ["P1"]
    assert state["ledger"][0]["gross_grams"] == pytest.approx(120.5)
    assert state["paused"] is False


def test_pause_accepts_but_does_not_book(client):
    client.post("/api/pause", json={"paused": True})
    client.post("/api/scan", json={"parcel_id": "P2", "barcode": "BC2"})
    client.post("/api/weight", json={"parcel_id": "P2", "gross_grams": 88})
    state = client.get("/api/state").get_json()
    assert state["counts"]["ledger"] == 0
    pending = {p["parcel_id"]: p for p in state["pending"]}
    assert pending["P2"]["has_scan"] and pending["P2"]["has_weight"]

    client.post("/api/pause", json={"paused": False})
    state = client.get("/api/state").get_json()
    assert state["counts"]["ledger"] == 0  # resuming alone does not book
    client.post("/api/scan", json={"parcel_id": "P2", "barcode": "BC2"})
    state = client.get("/api/state").get_json()
    assert any(row["parcel_id"] == "P2" for row in state["ledger"])


def test_wait_save_books_backlog_and_deletes_only_confirmed(client):
    client.post("/api/seed", json={"count": 4})
    client.post("/api/pause", json={"paused": True})
    accepted = client.post("/api/save", json={"mode": "wait", "delay_seconds": 1.0}).get_json()
    time.sleep(0.3)
    # Arrives while the save is waiting: accepted, but not in this checkpoint.
    client.post("/api/scan", json={"parcel_id": "LATE", "barcode": "LC"})

    state = wait_for_save(client)
    attempt = state["attempt"]
    assert attempt["status"] == "succeeded"
    assert len(state["checkpoint"]["confirmed_input_ids"]) == accepted["confirmed_count"]
    # Complete seeded parcels were paired during the save.
    assert state["checkpoint"]["ledger_count"] >= 2
    # The late record is still upstream and unpaired.
    upstream_parcels = {row["parcel_id"] for row in state["upstream"]}
    assert "LATE" in upstream_parcels
    assert any(p["parcel_id"] == "LATE" for p in state["pending"])
    # Confirmed originals are gone; nothing else was deleted.
    assert "LATE" not in state["checkpoint"]["confirmed_input_ids"]


def test_pending_save_keeps_unpaired_records(client):
    client.post("/api/pause", json={"paused": True})
    client.post("/api/scan", json={"parcel_id": "U1", "barcode": "UC1"})
    accepted = client.post("/api/save", json={"mode": "pending"}).get_json()
    state = wait_for_save(client)
    assert state["attempt"]["status"] == "succeeded"
    assert state["checkpoint"]["staged_count"] == accepted["confirmed_count"]
    assert state["checkpoint"]["ledger_count"] == 0
    assert state["counts"]["upstream"] == 0
    # The unpaired scan survived the checkpoint and is still pending.
    assert any(p["parcel_id"] == "U1" for p in state["pending"])


def test_simulated_failure_keeps_previous_checkpoint_and_inputs(client):
    client.post("/api/scan", json={"parcel_id": "F1", "barcode": "FC1"})
    client.post("/api/weight", json={"parcel_id": "F1", "gross_grams": 40})
    client.post("/api/save", json={"mode": "pending"})
    state = wait_for_save(client)
    cp1 = state["checkpoint"]["id"]
    assert state["attempt"]["status"] == "succeeded"
    assert state["counts"]["upstream"] == 0
    assert state["counts"]["ledger"] == 1

    client.post("/api/pause", json={"paused": True})
    client.post("/api/scan", json={"parcel_id": "F2", "barcode": "FC2"})
    client.post("/api/save", json={"mode": "pending", "simulate_failure": True})
    state = wait_for_save(client)
    assert state["attempt"]["status"] == "failed"
    assert state["checkpoint"]["id"] == cp1
    assert state["attempt"]["reverted_checkpoint_id"] == cp1
    # Ledger falls back to the checkpoint's contents (one row, F1 only).
    assert [row["parcel_id"] for row in state["ledger"]] == ["F1"]
    # Unconfirmed input stays upstream and can be resent.
    assert any(row["parcel_id"] == "F2" for row in state["upstream"])

    resent = client.post("/api/scan", json={"parcel_id": "F2", "barcode": "FC2"})
    assert resent.status_code == 200
    client.post("/api/save", json={"mode": "wait"})
    state = wait_for_save(client)
    assert state["attempt"]["status"] == "succeeded"
    assert state["checkpoint"]["id"] > cp1


def test_restart_resumes_from_latest_checkpoint_and_keeps_one_row_per_parcel(
        dbpath):
    app = create_app(dbpath)
    c = app.test_client()
    c.post("/api/pause", json={"paused": True})
    # A completed pair that is staged but not yet booked.
    c.post("/api/scan", json={"parcel_id": "R1", "barcode": "RC1"})
    c.post("/api/weight", json={"parcel_id": "R1", "gross_grams": 77})
    # A half pair that must survive as pending.
    c.post("/api/scan", json={"parcel_id": "R2", "barcode": "RC2"})
    c.post("/api/save", json={"mode": "pending"})
    state = wait_for_save(c)
    assert state["attempt"]["status"] == "succeeded"
    cp = state["checkpoint"]["id"]

    app2 = create_app(dbpath)  # simulated restart
    c2 = app2.test_client()
    recovery = c2.get("/api/recovery").get_json()
    assert recovery["checkpoint_id"] == cp
    assert "R1" in recovery["continued_pairs"]
    state = c2.get("/api/state").get_json()
    assert state["paused"] is False
    assert [row["parcel_id"] for row in state["ledger"]] == ["R1"]
    assert any(p["parcel_id"] == "R2" for p in state["pending"])
    assert state["counts"]["upstream"] == 0

    # Completing R2 books it; R1 is not duplicated.
    c2.post("/api/weight", json={"parcel_id": "R2", "gross_grams": 55})
    state = c2.get("/api/state").get_json()
    ids = [row["parcel_id"] for row in state["ledger"]]
    assert sorted(ids) == ["R1", "R2"]

    # Durability follows the checkpoint: without a new save, a restart goes
    # back to the checkpoint and drops the post-checkpoint booking.
    app3 = create_app(dbpath)
    c3 = app3.test_client()
    state = c3.get("/api/state").get_json()
    assert [row["parcel_id"] for row in state["ledger"]] == ["R1"]
    assert any(p["parcel_id"] == "R2" for p in state["pending"])

    # After the recovery paired R2 again, save a new checkpoint; a further
    # restart now yields exactly one row per parcel.
    c3.post("/api/save", json={"mode": "pending"})
    state = wait_for_save(c3)
    assert state["attempt"]["status"] == "succeeded"
    app4 = create_app(dbpath)
    c4 = app4.test_client()
    state = c4.get("/api/state").get_json()
    ids = [row["parcel_id"] for row in state["ledger"]]
    assert sorted(ids) == ["R1", "R2"]
    assert len(ids) == len(set(ids))


def test_checkpoint_records_byte_size_and_duration(client):
    client.post("/api/scan", json={"parcel_id": "B1", "barcode": "BC"})
    client.post("/api/save", json={"mode": "pending"})
    state = wait_for_save(client)
    cp = state["checkpoint"]
    assert cp["byte_size"] > 0
    assert cp["duration_ms"] > 0
    assert state["attempt"]["byte_size"] == cp["byte_size"]
    assert cp["confirmed_input_ids"]


def test_seeded_upstream_is_ingested_and_confirmed_by_save(client):
    client.post("/api/seed", json={"count": 3})
    state = client.get("/api/state").get_json()
    assert state["counts"]["staged"] == 0
    assert all(row["ingested_at"] is None for row in state["upstream"])

    accepted = client.post("/api/save", json={"mode": "wait"}).get_json()
    state = wait_for_save(client)
    assert state["attempt"]["status"] == "succeeded"
    assert state["attempt"]["confirmed_count"] == accepted["confirmed_count"]
    assert state["counts"]["upstream"] == 0
    # 2 of 3 seeded parcels had both halves -> both booked.
    assert state["checkpoint"]["ledger_count"] == 2
    assert state["checkpoint"]["staged_count"] >= 1
