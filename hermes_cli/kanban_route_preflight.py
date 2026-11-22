"""Hermetic routing preflight for Kanban worker model selection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, UTC
import json
import os
from pathlib import Path
from typing import Any

import yaml

_BANNED_FAMILIES = ("grok", "xai", "fable-5.1")


@dataclass(frozen=True)
class RouteDecision:
    provider: str | None
    model: str | None
    pinned: bool = False
    defer: bool = False
    reason: str = "primary_healthy"
    stale_health_ignored: bool = False


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept ADR-275 rungs or the deployed tiers.free policy shape."""
    result: list[dict[str, Any]] = []
    rungs = data.get("rungs")
    if isinstance(rungs, list):
        result.extend(x for x in rungs if isinstance(x, dict))
    tiers = data.get("tiers")
    if isinstance(tiers, dict):
        for key in ("free", "subscription", "rungs"):
            values = tiers.get(key, [])
            if isinstance(values, list):
                result.extend(x for x in values if isinstance(x, dict))
    for key in ("paid_fallback",):
        values = data.get(key, [])
        if isinstance(values, list):
            result.extend(x for x in values if isinstance(x, dict))
    if isinstance(tiers, dict) and isinstance(tiers.get("paid_fallback"), list):
        result.extend(x for x in tiers["paid_fallback"] if isinstance(x, dict))
    return result


def resolve_route(profile: str, *, home: str | Path | None = None, now: datetime | None = None,
                  model_override: str | None = None, provider_override: str | None = None,
                  parent_routes: list[tuple[str, str]] | None = None,
                  phi_route: bool = False) -> RouteDecision:
    """Preserve explicit pins; otherwise select first healthy allowed configured rung."""
    explicit_home = home is not None
    root = Path(home or os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    # Gateway workers commonly run with HERMES_HOME scoped to one profile.
    # Routing policy and state remain rooted at the shared ~/.hermes directory.
    shared_root = root if explicit_home else (
        root.parent.parent if root.parent.name == "profiles" else root
    )
    policy_path = Path(os.environ.get("HERMES_ROUTING_POLICY", shared_root / "scripts/routing-policy.yaml")).expanduser()
    try:
        policy = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        policy = {}
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    cooldowns = _read_json(shared_root / "state/subscription-cooldowns.json").get("providers", {})
    cooldowns = cooldowns if isinstance(cooldowns, dict) else {}
    health_doc = _read_json(shared_root / "state/lane-health.json")
    health = health_doc.get("lanes", {})
    health = health if isinstance(health, dict) else {}
    ttl = health_doc.get("ttl_seconds", 900)
    try:
        ttl = max(0, int(ttl))
    except (TypeError, ValueError):
        ttl = 900
    stale = False

    def state(provider: str) -> tuple[bool, bool]:
        nonlocal stale
        record = cooldowns.get(provider, {})
        reset = _date(record.get("resets_at")) if isinstance(record, dict) else None
        cooled = reset is not None and reset > moment
        entry = health.get(provider, {})
        if isinstance(entry, dict):
            checked = _date(entry.get("checked_at") or entry.get("updated_at") or entry.get("timestamp"))
            if checked and (moment - checked).total_seconds() > ttl:
                stale = True
            elif checked and (entry.get("status") in {"down", "unhealthy", "failed"} or entry.get("healthy") is False):
                return cooled, True
        return cooled, False

    pinned = bool(model_override or provider_override or phi_route)
    if pinned:
        provider = provider_override or ("vertex" if phi_route else None)
        model = model_override
        if provider:
            cooled, _ = state(provider)
            return RouteDecision(provider, model, True, cooled, "pinned_provider_cooldown" if cooled else "pinned_preserved", stale)
        return RouteDecision(None, model, True, False, "pinned_model_preserved", stale)

    config_path = shared_root / "profiles" / profile / "config.yaml"
    if profile == "default":
        shared_config = shared_root / "config.yaml"
        profile_config = shared_root / "profiles/default/config.yaml"
        config_path = shared_config if shared_config.exists() or not profile_config.exists() else profile_config
    try:
        cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        cfg = {}
    model_cfg = cfg.get("model", {}) if isinstance(cfg, dict) else {}
    primary_provider = model_cfg.get("provider") if isinstance(model_cfg, dict) else None
    primary_model = model_cfg.get("default") if isinstance(model_cfg, dict) else None
    if isinstance(model_cfg, str):
        primary_model = model_cfg
        primary_provider = cfg.get("provider")
    if primary_provider and primary_model:
        cooled, down = state(str(primary_provider))
        if not cooled and not down:
            return RouteDecision(str(primary_provider), str(primary_model), reason="primary_healthy", stale_health_ignored=stale)
    blocked_families = {p.lower() for p, _ in (parent_routes or [])} if profile == "validator" else set()
    if profile == "validator" and any(m in {"gpt-6-luna", "openai-codex"} for _, m in (parent_routes or [])):
        blocked_families.add("openai-codex")
    for item in _items(policy):
        provider, model = item.get("provider"), item.get("model")
        if not provider or not model or item.get("never_auto"):
            continue
        prov, mdl = str(provider), str(model)
        low = (prov + " " + mdl).lower()
        if any(bad in low for bad in _BANNED_FAMILIES) or prov.lower() in blocked_families:
            continue
        cooled, down = state(prov)
        if not cooled and not down:
            return RouteDecision(prov, mdl, reason="fallback_after_primary_unavailable", stale_health_ignored=stale)
    return RouteDecision(str(primary_provider) if primary_provider else None,
                         str(primary_model) if primary_model else None,
                         reason="no_healthy_fallback", defer=False, stale_health_ignored=stale)
