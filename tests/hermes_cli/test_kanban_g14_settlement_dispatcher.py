"""Dispatcher proof for G14 verifier receipt settlement and cross retry cap."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import uuid

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_g14_settlement import attach_g14_policy

_SCRIPTS_DIR = Path.home() / "Projects" / "Project26" / "ai-config-transfer" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


@pytest.fixture
def g14_board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text(
        "kanban:\n  auto_decompose: false\n  dispatch_in_gateway: false\n",
        encoding="utf-8",
    )
    db_path = home / "kanban" / "boards" / "default" / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_CONFIG", str(config))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv(
        "HERMES_SETTLEMENT_GATE_SCRIPT",
        str(_SCRIPTS_DIR / "card_settlement_gate.py"),
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda _assignee: True))
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kbc.init_db(db_path)
    return db_path


def test_material_card_without_verifier_receipt_stays_open_across_dispatcher_tick(g14_board):
    spawns: list[str] = []

    def spawn_fn(task, workspace, board=None):
        spawns.append(task.id)
        return 4242

    with kbc.connect(g14_board) as conn:
        tid = kb.create_task(
            conn,
            title="Material G14 settlement proof",
            assignee="backend",
            initial_status="running",
            workspace_kind="scratch",
            idempotency_key="g14-missing-receipt-" + uuid.uuid4().hex[:8],
        )
        attach_g14_policy(
            conn,
            tid,
            material=True,
            budget_cap_usd=35.0,
            builder_family="anthropic",
            card_class="coding",
        )

    with kbc.connect(g14_board) as conn:
        res = kbd.dispatch_once(conn, board="default", spawn_fn=spawn_fn, reconcile_orphans=False)
        assert len(res.spawned) == 1
        assert res.spawned[0][:2] == (tid, "backend")
        assert spawns == [tid]

        run_row = conn.execute(
            "SELECT current_run_id, status FROM tasks WHERE id = ?",
            (tid,),
        ).fetchone()
        assert run_row["status"] == "running"
        run_id = run_row["current_run_id"]

        # Attempt to close the material card with self-assertion only (missing receipt).
        closed = kb.complete_task(
            conn,
            tid,
            result="Implemented fix",
            summary="Done",
            expected_run_id=run_id,
            metadata={"artifact_sha256": hashlib.sha256(b"artifact-v1").hexdigest()},
        )
        assert closed is False

        row = conn.execute(
            "SELECT status, completed_at, last_failure_error FROM tasks WHERE id = ?",
            (tid,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["completed_at"] is None
        assert "G14 settlement MISSING" in (row["last_failure_error"] or "")

        ev = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'g14_settlement' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        assert ev is not None
        assert "missing_receipt" in ev["payload"]

        # Same-family verifier receipt must also fail closed and keep the card open.
        sha = hashlib.sha256(b"artifact-v1").hexdigest()
        same_family_ok = kb.complete_task(
            conn,
            tid,
            result="Self review fix",
            summary="Self review",
            expected_run_id=run_id,
            metadata={
                "artifact_sha256": sha,
                "g14_receipt": {
                    "card_id": tid,
                    "attempt_id": 1,
                    "artifact_sha256": sha,
                    "verifier_family": "anthropic",
                    "passed": True,
                },
            },
        )
        assert same_family_ok is False
        assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"] == "running"

        # Supplying an opposite-family verifier receipt bound to (card_id, attempt_id, artifact_sha256) settles it.
        closed_ok = kb.complete_task(
            conn,
            tid,
            result="Verified fix",
            summary="Verified",
            expected_run_id=run_id,
            metadata={
                "artifact_sha256": sha,
                "g14_receipt": {
                    "card_id": tid,
                    "attempt_id": 1,
                    "artifact_sha256": sha,
                    "verifier_family": "openai",
                    "passed": True,
                },
            },
        )
        assert closed_ok is True
        done_row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert done_row["status"] == "done"


def test_retry_exceeding_cumulative_cap_never_starts(g14_board):
    spawns: list[str] = []

    def spawn_fn(task, workspace, board=None):
        spawns.append(task.id)
        return 5252

    with kbc.connect(g14_board) as conn:
        tid = kb.create_task(
            conn,
            title="Material retry budget cap proof",
            assignee="backend",
            initial_status="running",
            workspace_kind="scratch",
            idempotency_key="g14-budget-cap-" + uuid.uuid4().hex[:8],
        )
        attach_g14_policy(
            conn,
            tid,
            material=True,
            budget_cap_usd=10.0,
            builder_family="openai",
            card_class="coding",
            estimated_attempt_spend_usd=4.0,
        )
        # Record two completed/failed prior attempts summing $7.00 against a $10.00 cap.
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
            "VALUES (?, 'backend', 'failed', 1000, 1100, 'crashed', ?)",
            (tid, '{"spend_usd": 3.5}'),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
            "VALUES (?, 'backend', 'failed', 1200, 1300, 'crashed', ?)",
            (tid, '{"spend_usd": 3.5}'),
        )

    with kbc.connect(g14_board) as conn:
        res = kbd.dispatch_once(conn, board="default", spawn_fn=spawn_fn, reconcile_orphans=False)
        assert spawns == []
        assert res.spawned == []
        assert res.respawn_guarded == [(tid, "g14_budget_cap_exceeded")]

        row = conn.execute("SELECT status, claim_lock FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert row["status"] == "ready"
        assert row["claim_lock"] is None

        ev = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'respawn_guarded' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        assert ev is not None
        assert "g14_budget_cap_exceeded" in ev["payload"]
