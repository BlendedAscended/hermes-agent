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


def _git_repo(tmp_path, *parts):
    repo = tmp_path.joinpath(*(parts or ("repo",)))
    repo.mkdir(parents=True)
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

    probe = lambda: probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert [r["event_type"] for r in probe()] == ["not_merged"]
    git("merge", "-q", "--ff-only", "feature")
    assert [r["event_type"] for r in probe()] == ["merged"]
    git("revert", "--no-edit", sha)
    second = probe()
    assert [r["event_type"] for r in second] == ["merged", "reverted"]
    assert second[0]["duplicate"] is True and second[1]["duplicate"] is False
    assert [r["duplicate"] for r in probe()] == [True, True]
    assert [o["event_type"] for o in observations(board, receipt_id)] == ["not_merged", "merged", "reverted"]
    assert all(o["source"] == "deterministic" for o in observations(board, receipt_id))


def test_probe_skips_a_missing_repo_without_recording(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2, worker_session_id="sess-1",
                                commits=[{"repo": str(tmp_path / "gone"), "sha": "abcdef1"}])
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[tmp_path])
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


# Independent review findings (DeepSeek Flash, different family): each test pins one defect.

def _accepted_v2(board, tmp_path, commits):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id, version=2, worker_session_id="sess-1",
                                commits=commits)
    return accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)[0]


def test_probe_fails_closed_for_a_repo_the_operator_did_not_approve(board, tmp_path):
    # The claim is true in this repo, which is the point: a worker that builds its own repo can
    # make "merged" true there, so the probe must not believe a repo the receipt chose.
    repo, git, sha = _git_repo(tmp_path)
    git("merge", "-q", "--ff-only", "feature")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(repo), "sha": sha}])
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    for roots in ((), [trusted]):
        result = probe_outcome(board, receipt_id, allowed_repo_roots=roots)
        assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_a_repo_a_worker_made_inside_an_approved_repo_is_still_refused(board, tmp_path):
    # Approving a path is not enough: the worker can run `git init` anywhere under it. What
    # counts is whose git directory answers, so the nested repo's own "merged" is not believed.
    repo, _, _ = _git_repo(tmp_path)
    nested, nested_git, nested_sha = _git_repo(tmp_path, "repo", "nested")
    nested_git("merge", "-q", "--ff-only", "feature")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(nested), "sha": nested_sha}])
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_a_linked_worktree_of_an_approved_repo_is_probed(board, tmp_path):
    # The normal case: a worker commits in its own worktree of a trusted repo. Branches and
    # objects are shared, so the answer is the trusted repo's answer.
    repo, git, sha = _git_repo(tmp_path)
    worktree = tmp_path / "worker-wt"
    git("worktree", "add", "-q", str(worktree), "feature")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(worktree), "sha": sha}])
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert [r["event_type"] for r in result] == ["not_merged"]
    assert observations(board, receipt_id)[0]["payload"]["repo"] == str(worktree.resolve())


def test_a_symlink_alias_cannot_borrow_a_registered_worktrees_approval(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path)
    worktree = tmp_path / "registered-wt"
    git("worktree", "add", "-q", str(worktree), "feature")
    alias = tmp_path / "unregistered-alias"
    alias.symlink_to(worktree)
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(alias), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])

    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_an_unregistered_gitfile_cannot_spoof_an_approved_common_directory(board, tmp_path):
    repo, _, sha = _git_repo(tmp_path)
    spoof = tmp_path / "unregistered-worktree"
    spoof.mkdir()
    (spoof / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(spoof), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])

    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_a_symlinked_approved_root_does_not_grant_repository_approval(board, tmp_path):
    repo, _, sha = _git_repo(tmp_path)
    alias = tmp_path / "approved-alias"
    alias.symlink_to(repo)
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(repo), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[alias])

    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_a_symlink_alias_of_an_approved_root_is_refused(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path)
    git("merge", "-q", "--ff-only", "feature")
    alias = tmp_path / "worker-alias"
    alias.symlink_to(repo)
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(alias), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])

    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_symlinked_git_directory_does_not_hide_an_approved_repo(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path)
    git("merge", "-q", "--ff-only", "feature")
    alias = tmp_path / "approved-symlink-gitdir"
    alias.mkdir()
    (alias / ".git").symlink_to(repo / ".git")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(alias), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[alias])

    assert [r["event_type"] for r in result] == ["merged"]


def test_nested_directory_is_not_an_approved_repo_root(board, tmp_path):
    repo, _, sha = _git_repo(tmp_path)
    nested = repo / "nested"
    nested.mkdir()
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(nested), "sha": sha}])

    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])

    assert len(result) == 1 and "allowed_repo_roots" in result[0]["skipped"]
    assert observations(board, receipt_id) == []


def test_a_git_timeout_is_reported_and_the_next_commit_is_still_probed(board, tmp_path, monkeypatch):
    repo, _, sha = _git_repo(tmp_path)
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(repo), "sha": sha},
                                                {"repo": str(repo), "sha": sha}])
    real_run = subprocess.run

    def hang_on_merge_base(command, **kwargs):
        if "merge-base" in command:
            raise subprocess.TimeoutExpired(command, 30)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", hang_on_merge_base)
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert len(result) == 2 and all("TimeoutExpired" in r["skipped"] for r in result)
    assert observations(board, receipt_id) == []


def test_a_short_sha_is_recorded_in_full_and_its_revert_is_still_found(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path)
    git("merge", "-q", "--ff-only", "feature")
    git("revert", "--no-edit", sha)
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(repo), "sha": sha[:7]}])
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert [r["event_type"] for r in result] == ["merged", "reverted"]
    assert {o["payload"]["sha"] for o in observations(board, receipt_id)} == {sha}


def test_a_very_long_repo_path_does_not_overflow_the_dedupe_key(board, tmp_path):
    repo, git, sha = _git_repo(tmp_path, *(["d" * 50] * 7))
    assert len(str(repo)) > 300
    git("merge", "-q", "--ff-only", "feature")
    receipt_id = _accepted_v2(board, tmp_path, [{"repo": str(repo), "sha": sha}])
    result = probe_outcome(board, receipt_id, allowed_repo_roots=[repo])
    assert [r["event_type"] for r in result] == ["merged"]


def test_insert_or_replace_cannot_rewrite_history(board, tmp_path):
    task_id, task, run_id = _claimed(board)
    receipt, handoff = _receipt(tmp_path, board, task, run_id)
    receipt_id, _ = accept_outcome(board, task_id, run_id, task.claim_lock, receipt, handoff)
    obs_id, _ = record_observation(board, receipt_id, "probe_passed", {"check": "x"}, dedupe_key="k")
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        board.execute(
            "INSERT OR REPLACE INTO task_outcome_observations(id,receipt_id,task_id,event_type,sequence_no,"
            "source,payload_json,dedupe_key,observed_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (obs_id, receipt_id, task_id, "probe_failed", 1, "deterministic", "{}", "other", 1))
    board.rollback()
    assert [o["event_type"] for o in observations(board, receipt_id)] == ["probe_passed"]
