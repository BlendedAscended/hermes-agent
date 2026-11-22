"""Dispatch ordering and event behavior for route preflight."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


def _home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    (home / "state").mkdir()
    (home / "scripts").mkdir()
    (home / "profiles" / "backend").mkdir(parents=True)
    (home / "profiles" / "backend" / "config.yaml").write_text("model:\n  provider: anthropic\n  default: claude-sonnet-5-5\n")
    (home / "scripts" / "routing-policy.yaml").write_text("tiers:\n  free:\n    - {provider: anthropic, model: claude-sonnet-5-5}\n  paid_fallback:\n    - {provider: openrouter, model: deepseek/deepseek-v4.1-flash}\n")
    now = datetime.now(UTC)
    (home / "state" / "lane-health.json").write_text(json.dumps({"ttl_seconds": 900, "lanes": {"anthropic": {"healthy": True, "checked_at": now.isoformat()}}}))
    (home / "state" / "subscription-cooldowns.json").write_text(json.dumps({"providers": {"anthropic": {"resets_at": (now + timedelta(hours=1)).isoformat()}}}))
    return home


def _disable_ambient_dispatch_constraints(monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda _name: True)
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda *_a, **_k: None)


def test_pinned_cooldown_defers_and_deduplicates_dispatch_event(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    _disable_ambient_dispatch_constraints(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pinned", assignee="backend", provider_override="anthropic", model_override="claude-opus-5-5")
        result1 = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not spawn")))
        assert result1.skipped_route_cooldown == [(tid, "pinned_provider_cooldown")]
        assert result1.spawned == []
        events = [event for event in kb.list_events(conn, tid) if event.kind == "route_preflight_deferred"]
        assert len(events) == 1 and events[0].payload == {"reason": "pinned_provider_cooldown"}
        result2 = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not spawn")))
        events = [event for event in kb.list_events(conn, tid) if event.kind == "route_preflight_deferred"]
    assert result2.skipped_route_cooldown == [(tid, "pinned_provider_cooldown")]
    assert len(events) == 1


def test_early_dispatch_guards_skip_route_resolution(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    with kbc.connect_closing() as conn:
        missing = kb.create_task(conn, title="missing", assignee="missing-profile")
        capped = kb.create_task(conn, title="capped", assignee="backend")
        guarded = kb.create_task(conn, title="guarded", assignee="backend")
    calls = []
    from hermes_cli import kanban_route_preflight
    def route_spy(*args, **kwargs):
        calls.append((args, kwargs))
        return kanban_route_preflight.RouteDecision("anthropic", "claude-sonnet-5-5")
    monkeypatch.setattr(kanban_route_preflight, "resolve_route", route_spy)
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: lambda name: name != "missing-profile")
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda _conn, tid, **_k: "recent_success" if tid == guarded else None)
    monkeypatch.setattr(kbd, "_run_reclaim_phase", lambda *_a, **_k: None)
    monkeypatch.setattr(kbd, "_tick_spawn_budget", lambda *_a, **_k: (True, 10))
    monkeypatch.setattr(kbd, "_any_spawnable_review", lambda *_a, **_k: False)
    monkeypatch.setattr(kbd, "_dispatch_screen", lambda _conn, _board, rows: (rows, [], ""))
    original_dispatch_lane = kbd._dispatch_lane_task
    def dispatch_lane_with_prefilled_count(conn, row, assignee, result, **kwargs):
        if row["id"] == capped:
            kwargs["per_profile_running"]["backend"] = 1
        elif row["id"] == guarded:
            kwargs["per_profile_running"]["backend"] = 0
        return original_dispatch_lane(conn, row, assignee, result, **kwargs)
    monkeypatch.setattr(kbd, "_dispatch_lane_task", dispatch_lane_with_prefilled_count)
    monkeypatch.setattr(kbd, "_lane_rows", lambda _conn, status: [
        {"id": missing, "assignee": "missing-profile"},
        {"id": capped, "assignee": "backend"},
        {"id": guarded, "assignee": "backend"},
    ] if status == "ready" else [])
    monkeypatch.setattr(kbd, "_resolve_default_assignee", lambda _assignee: "")
    with kbc.connect_closing() as conn:
        result = kbd.dispatch_once(conn, spawn_fn=lambda *_a, **_k: None, max_in_progress_per_profile=1)
        event_kinds = {tid: [e.kind for e in kb.list_events(conn, tid)] for tid in (missing, capped, guarded)}
    assert calls == []
    assert missing in result.skipped_nonspawnable
    assert any(task_id == capped for task_id, _assignee, _count in result.skipped_per_profile_capped)
    assert any(task_id == guarded for task_id, _reason in result.respawn_guarded)
    assert all(not any(kind.startswith("route_") for kind in kinds) for kinds in event_kinds.values())
