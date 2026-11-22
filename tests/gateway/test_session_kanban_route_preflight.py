"""Gateway route selection must exclude validator parent route families."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def test_validator_policy_skips_parent_provider_family(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    now = datetime.now(UTC)
    (home / "state").mkdir()
    (home / "scripts").mkdir()
    (home / "profiles" / "validator").mkdir(parents=True)
    (home / "profiles" / "validator" / "config.yaml").write_text("model:\n  provider: anthropic\n  default: claude-sonnet-5-5\n")
    (home / "state" / "lane-health.json").write_text(json.dumps({"ttl_seconds": 900, "lanes": {"anthropic": {"healthy": True, "checked_at": now.isoformat()}}}))
    (home / "state" / "subscription-cooldowns.json").write_text(json.dumps({"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}}))
    (home / "scripts" / "routing-policy.yaml").write_text(
        "tiers:\n  free:\n    - {provider: anthropic, model: claude-sonnet-5-5}\n"
        "  paid_fallback:\n    - {provider: openai-codex, model: gpt-6-luna}\n"
        "    - {provider: openrouter, model: deepseek/deepseek-v4.1-flash}\n"
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with kbc.connect_closing() as conn:
        parent_id = kb.create_task(conn, title="builder", assignee="backend", workspace_kind="dir", workspace_path=str(workspace),
                                   provider_override="openai-codex", model_override="gpt-6-luna")
        validator_id = kb.create_task(conn, title="validator", assignee="validator", workspace_kind="dir", workspace_path=str(workspace))
        kb.link_tasks(conn, parent_id, validator_id)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent_id,))
        kb.recompute_ready(conn)
        claimed = kb.claim_task(conn, validator_id)
        assert claimed is not None
        task = claimed
    monkeypatch.setattr("hermes_cli.profiles.resolve_profile_env", lambda _name: str(tmp_path))
    actor = SimpleNamespace(capabilities=frozenset({"session:create"}), profile_id=str(tmp_path))
    connection = SimpleNamespace(
        authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True,
    )
    params = {"board": "default", "task_id": task.id, "run_id": task.current_run_id, "claim_lock": task.claim_lock}
    from gateway.session_kanban import build_kanban_policy
    config = {"model": {"default": "claude-sonnet-5-5", "provider": "anthropic"}, "platform_toolsets": {"cli": ["terminal"]}}
    policy, _secrets = build_kanban_policy(connection, params, config)
    request = json.loads(policy.request_json)
    assert request["provider"] == "openrouter"
    assert request["model"] == "deepseek/deepseek-v4.1-flash"
    assert request["provider"] != "openai-codex"
