"""W0a: what happened to finished work after its receipt.

A receipt is write once, so later facts (merged, reverted, reopened) append to
task_outcome_observations. These tests pin the gate from the provenance plan:
v1 receipts still accepted, v2 replay idempotent, an old receipt gains
observations while its stored payload and digest stay byte identical, and the
probes are deterministic and record each fact once.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_task_continuity import (
    OutcomeReceiptError,
    accept_and_reconcile,
    accept_outcome,
    observations,
    probe_outcome,
    record_observation,
    task_input_digest,
)


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_EVIDENCE_ROOT", str(tmp_path / "evidence"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def _claimed(conn, title="Ship one change"):
    task_id = kb.create_task(conn, title=title, body="scoped", assignee="default", tenant="acct-a")
    task = kb.claim_task(conn, task_id, claimer="fixture-host:worker-1")
    return task_id, task, task.current_run_id


def _receipt(tmp_path, conn, task, run_id, *, version=1, **extra):
    report = tmp_path / f"result-{task.id}-{run_id}.json"
    report.write_text(json.dumps({"command": "pytest", "exit_code": 0, "passed": 2, "failed": 0,
                                  "skipped": 0}, sort_keys=True))
    digest = hashlib.sha256(report.read_bytes()).hexdigest()
    receipt = {
        "version": version, "task_id": task.id, "run_id": run_id, "tenant": "acct-a",
        "input_sha256": task_input_digest(conn, task.id),
        "idempotency_key": f"{task.id}:{run_id}:proof", "disposition": "complete",
        "external_effect_state": "none", "completed_steps": ["implementation"],
        "verification": {"exit_code": 0, "passed": 2, "failed": 0, "skipped": 0,
                         "evidence_path": str(report), "evidence_sha256": digest},
        "evidence": [{"path": str(report), "sha256": digest}],
    }
    receipt.update(extra)
    handoff = {"summary": "done", "result": None, "metadata": {}, "created_cards": []}
    return receipt, handoff


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.invalid")
    run("config", "user.name", "t")
    (repo / "a.txt").write_text("1")
    run("add", ".")
    run("commit", "-qm", "base")
    run("checkout", "-qb", "feature")
    (repo / "a.txt").write_text("2")
    run("commit", "-qam", "feature work")
    sha = run("rev-parse", "HEAD").stdout.strip()
    run("checkout", "-q", "main")
    return repo, run, sha


def _row(conn, receipt_id):
    return conn.execute("SELECT * FROM task_outcome_receipts WHERE id=?", (receipt_id,)).fetchone()


def test_v1_receipt_still_accepted_and_gains_observations_with_identical_payload(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id)
    receipt_id = accept_and_reconcile(board, task_id, run_id, task.claim_lock, receipt, handoff)
    before = dict(_row(board, receipt_id))
    before_digest = hashlib.sha256(before["payload_json"].encode()).hexdigest()

    record_observation(board, receipt_id, "probe_passed", {"check": "health"}, dedupe_key="p:1")
    record_observation(board, receipt_id, "probe_failed", {"check": "render"}, dedupe_key="p:2")

    after = dict(_row(board, receipt_id))
    assert after == before
    assert hashlib.sha256(after["payload_json"].encode()).hexdigest() == before_digest
    assert [o["event_type"] for o in observations(board, receipt_id)] == ["probe_passed", "probe_failed"]
    assert [o["sequence_no"] for o in observations(board, receipt_id)] == [1, 2]


def test_v2_requires_worker_session_id(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2)
    with pytest.raises(OutcomeReceiptError, match="worker_session_id"):
        accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)


def test_v2_rejects_a_commit_without_absolute_repo_or_hex_sha(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    for bad in ({"repo": "relative/repo", "sha": "abcdef1"}, {"repo": "/abs", "sha": "main"}):
        receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2,
                                    worker_session_id="sess-1", commits=[bad])
        with pytest.raises(OutcomeReceiptError, match="commit"):
            accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)


def test_v2_accepted_and_replay_is_idempotent(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2, worker_session_id="sess-1")
    first, dup1 = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    again, dup2 = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    assert dup1 is False
    assert again == first and dup2 is True
    assert json.loads(_row(board, first)["payload_json"])["receipt"]["worker_session_id"] == "sess-1"


def test_observations_are_append_only(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id)
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    obs_id, _ = record_observation(board, receipt_id, "probe_passed", {"check": "x"}, dedupe_key="k")
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        board.execute("UPDATE task_outcome_observations SET event_type='probe_failed' WHERE id=?", (obs_id,))
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        board.execute("DELETE FROM task_outcome_observations WHERE id=?", (obs_id,))


def test_same_key_same_fact_is_a_duplicate_and_a_different_fact_conflicts(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id)
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    first = record_observation(board, receipt_id, "probe_passed", {"check": "x"}, dedupe_key="k")
    assert record_observation(board, receipt_id, "probe_passed", {"check": "x"}, dedupe_key="k") == (first[0], True)
    with pytest.raises(OutcomeReceiptError, match="dedupe_key"):
        record_observation(board, receipt_id, "probe_failed", {"check": "x"}, dedupe_key="k")
    with pytest.raises(OutcomeReceiptError, match="unknown observation type"):
        record_observation(board, receipt_id, "looks_good", {}, dedupe_key="k2")
    with pytest.raises(OutcomeReceiptError, match="unknown receipt"):
        record_observation(board, 999999, "probe_passed", {}, dedupe_key="k3")


def test_probe_records_not_merged_then_merged_then_reverted_once_each(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path)
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2, worker_session_id="sess-1",
                                commits=[{"repo": str(repo), "sha": sha}])
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)

    assert [r["event_type"] for r in probe_outcome(board, receipt_id)] == ["not_merged"]
    git("merge", "-q", "--ff-only", "feature")
    assert [r["event_type"] for r in probe_outcome(board, receipt_id)] == ["merged"]
    git("revert", "--no-edit", sha)
    second = probe_outcome(board, receipt_id)
    assert [r["event_type"] for r in second] == ["merged", "reverted"]
    assert second[0]["duplicate"] is True and second[1]["duplicate"] is False
    assert [r["duplicate"] for r in probe_outcome(board, receipt_id)] == [True, True]
    assert [o["event_type"] for o in observations(board, receipt_id)] == ["not_merged", "merged", "reverted"]
    assert all(o["source"] == "deterministic" for o in observations(board, receipt_id))


def test_probe_skips_a_missing_repo_without_recording(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2, worker_session_id="sess-1",
                                commits=[{"repo": str(tmp_path / "gone"), "sha": "abcdef1"}])
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    result = probe_outcome(board, receipt_id)
    assert result and "skipped" in result[0]
    assert observations(board, receipt_id) == []


def test_reopen_is_observed_when_the_task_runs_again_after_reconcile(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id)
    receipt_id = accept_and_reconcile(board, task_id, run_id, task.claim_lock, receipt, handoff)
    assert probe_outcome(board, receipt_id) == []
    with kb.write_txn(board):
        board.execute("INSERT INTO task_runs(task_id,status,started_at) VALUES(?,?,?)",
                      (task_id, "running", int(time.time())))
    result = probe_outcome(board, receipt_id)
    assert [r["event_type"] for r in result] == ["reopened"]
    assert probe_outcome(board, receipt_id)[0]["duplicate"] is True
