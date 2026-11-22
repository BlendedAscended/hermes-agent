import json
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

from hermes_cli.kanban_route_preflight import resolve_route


def write_inputs(home, *, cooldown=None, lane=None, policy=None, config=None):
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "scripts").mkdir(parents=True, exist_ok=True)
    (home / "profiles" / "backend").mkdir(parents=True, exist_ok=True)
    (home / "state" / "subscription-cooldowns.json").write_text(json.dumps(cooldown or {"providers": {}}))
    (home / "state" / "lane-health.json").write_text(json.dumps(lane or {"lanes": {}}))
    (home / "scripts" / "routing-policy.yaml").write_text(policy or "tiers:\n  free:\n    - {provider: anthropic, model: claude-sonnet-5-5}\n  paid_fallback:\n    - {provider: openai-codex, model: gpt-6-luna}\n    - {provider: openrouter, model: deepseek/deepseek-v4.1-flash}\n  judge: {provider: anthropic, model: claude-sonnet-5-5}\n")
    (home / "profiles" / "backend" / "config.yaml").write_text(config or "model:\n  provider: anthropic\n  default: claude-sonnet-5-5\n")


def test_profile_scoped_home_uses_shared_policy_state_and_profile_config(tmp_path, monkeypatch):
    shared = tmp_path / ".hermes"
    write_inputs(shared)
    scoped = shared / "profiles" / "backend"
    monkeypatch.setenv("HERMES_HOME", str(scoped))
    decision = resolve_route("backend")
    assert (decision.provider, decision.model) == ("anthropic", "claude-sonnet-5-5")


def test_default_profile_prefers_shared_config(tmp_path, monkeypatch):
    write_inputs(tmp_path)
    (tmp_path / "config.yaml").write_text("model:\n  provider: openrouter\n  default: deepseek/default\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    decision = resolve_route("default")
    assert (decision.provider, decision.model) == ("openrouter", "deepseek/default")


def test_cooldown_falls_through_policy_and_expired_keeps_primary(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    decision = resolve_route("backend", home=tmp_path, now=now)
    assert (decision.provider, decision.model) == ("openai-codex", "gpt-6-luna")
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now - timedelta(seconds=1)).isoformat()}}})
    decision = resolve_route("backend", home=tmp_path, now=now)
    assert (decision.provider, decision.model) == ("anthropic", "claude-sonnet-5-5")


def test_validator_excludes_builder_parent_family(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    decision = resolve_route("validator", home=tmp_path, now=now, parent_routes=[("openai-codex", "gpt-6-luna")])
    assert (decision.provider, decision.model) == ("openrouter", "deepseek/deepseek-v4.1-flash")


def test_validator_excludes_builder_provider_without_model_match(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    decision = resolve_route("validator", home=tmp_path, now=now, parent_routes=[("openai-codex", "unrelated-model")])
    assert (decision.provider, decision.model) == ("openrouter", "deepseek/deepseek-v4.1-flash")


def test_validator_excludes_builder_model_without_provider_match(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    decision = resolve_route("validator", home=tmp_path, now=now, parent_routes=[("unrelated-provider", "gpt-6-luna")])
    assert (decision.provider, decision.model) == ("openrouter", "deepseek/deepseek-v4.1-flash")


def test_stale_down_lane_does_not_suppress_primary(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, lane={"ttl_seconds": 60, "lanes": {"anthropic": {"status": "down", "checked_at": (now - timedelta(hours=2)).isoformat()}}})
    decision = resolve_route("backend", home=tmp_path, now=now)
    assert (decision.provider, decision.model) == ("anthropic", "claude-sonnet-5-5")
    assert decision.stale_health_ignored


def test_pinned_provider_never_substitutes_and_defers_on_cooldown(tmp_path):
    now = datetime.now(UTC)
    write_inputs(tmp_path, cooldown={"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    decision = resolve_route("backend", home=tmp_path, now=now, model_override="claude-opus-5-5", provider_override="anthropic")
    assert (decision.provider, decision.model) == ("anthropic", "claude-opus-5-5")
    assert decision.defer
    pinned_vertex = resolve_route("backend", home=tmp_path, now=now, model_override="gemini-4-hydrogen", provider_override="vertex")
    assert (pinned_vertex.provider, pinned_vertex.model) == ("vertex", "gemini-4-hydrogen")
    assert not pinned_vertex.defer
    write_inputs(tmp_path, cooldown={"providers": {"vertex": {"resets_at": (now + timedelta(hours=1)).isoformat()}}})
    cooled_vertex = resolve_route("backend", home=tmp_path, now=now, model_override="gemini-4-hydrogen", provider_override="vertex")
    assert (cooled_vertex.provider, cooled_vertex.model) == ("vertex", "gemini-4-hydrogen")
    assert cooled_vertex.defer
