"""G14 verifier receipt settlement and cross retry budget cap for Kanban."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sqlite3
import sys
from typing import Any, Optional


_SENTINEL_ZERO_SHA256 = "0" * 64


def _load_gate_module() -> Any:
    """Load ``card_settlement_gate.py`` fail closed from configured or default paths."""
    if "card_settlement_gate" in sys.modules:
        return sys.modules["card_settlement_gate"]
    candidates: list[pathlib.Path] = []
    env_path = (os.environ.get("HERMES_SETTLEMENT_GATE_SCRIPT") or "").strip()
    if env_path:
        candidates.append(pathlib.Path(env_path))
    hermes_home = (os.environ.get("HERMES_HOME") or "").strip()
    if hermes_home:
        candidates.append(pathlib.Path(hermes_home) / "scripts" / "card_settlement_gate.py")
    candidates.extend([
        pathlib.Path.home() / ".hermes" / "scripts" / "card_settlement_gate.py",
        pathlib.Path.home() / "Projects" / "Project26" / "ai-config-transfer" / "scripts" / "card_settlement_gate.py",
    ])
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("card_settlement_gate", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["card_settlement_gate"] = mod
                spec.loader.exec_module(mod)
                return mod
    raise ImportError("cannot locate card_settlement_gate.py")


def _json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def attach_g14_policy(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    material: bool = True,
    budget_cap_usd: Optional[float] = None,
    builder_family: Optional[str] = None,
    card_class: Optional[str] = None,
    estimated_attempt_spend_usd: Optional[float] = None,
) -> None:
    """Attach G14 settlement/budget policy as an auditable ``g14_policy`` event."""
    from hermes_cli.kanban_db import _append_event
    from hermes_cli.kanban_db_connect import write_txn

    payload: dict[str, Any] = {"material": bool(material)}
    if budget_cap_usd is not None:
        payload["budget_cap_usd"] = float(budget_cap_usd)
    if builder_family:
        payload["builder_family"] = str(builder_family)
    if card_class:
        payload["card_class"] = str(card_class)
    if estimated_attempt_spend_usd is not None:
        payload["estimated_attempt_spend_usd"] = float(estimated_attempt_spend_usd)
    with write_txn(conn, allow_nested=True):
        _append_event(conn, task_id, "g14_policy", payload)


def _load_g14_policy(conn: sqlite3.Connection, task_id: str, metadata: Optional[dict] = None) -> dict[str, Any]:
    """Merge the latest ``g14_policy`` event with completion ``metadata`` hints."""
    policy: dict[str, Any] = {}
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'g14_policy' "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is not None:
        policy.update(_json_dict(row["payload"]))
    if isinstance(metadata, dict):
        for key in (
            "material",
            "g14_material",
            "budget_cap_usd",
            "builder_family",
            "card_class",
            "estimated_attempt_spend_usd",
            "current_attempt_spend_usd",
            "artifact_sha256",
        ):
            if key in metadata and metadata[key] is not None:
                policy[key] = metadata[key]
        if policy.get("g14_material") is True:
            policy["material"] = True
    return policy


def build_retry_ledger(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    """Build deterministic attempt-indexed spend rows from ``task_runs`` and events."""
    rows = conn.execute(
        "SELECT id, metadata FROM task_runs WHERE task_id = ? ORDER BY id ASC",
        (task_id,),
    ).fetchall()
    ledger: list[dict[str, Any]] = []
    seen_attempts: set[int] = set()
    for idx, run in enumerate(rows, start=1):
        meta = _json_dict(run["metadata"])
        raw_spend = meta.get("spend_usd")
        if raw_spend is None:
            raw_spend = meta.get("cost_usd", 0.0)
        try:
            spend = float(raw_spend or 0.0)
        except (TypeError, ValueError):
            spend = 0.0
        ledger.append({"card_id": task_id, "attempt_id": idx, "spend_usd": spend})
        seen_attempts.add(idx)

    for ev in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'g14_attempt_spend' "
        "ORDER BY created_at ASC, id ASC",
        (task_id,),
    ).fetchall():
        data = _json_dict(ev["payload"])
        att = data.get("attempt_id")
        spend = data.get("spend_usd")
        if isinstance(att, int) and att >= 1 and att not in seen_attempts and spend is not None:
            try:
                ledger.append({"card_id": task_id, "attempt_id": att, "spend_usd": float(spend)})
                seen_attempts.add(att)
            except (TypeError, ValueError):
                pass
    return ledger


def _latest_receipt_event(conn: sqlite3.Connection, task_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'g14_receipt' "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    parsed = _json_dict(row["payload"])
    return parsed or None


def prepare_g14_settlement(
    conn: sqlite3.Connection,
    task_id: str,
    expected_run_id: Optional[int],
    metadata: Optional[dict] = None,
) -> Optional[dict[str, Any]]:
    """Evaluate G14 settlement before ``complete_task`` transitions status to ``done``."""
    row = conn.execute(
        "SELECT current_run_id, status FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    policy = _load_g14_policy(conn, task_id, metadata)
    if not policy.get("material"):
        return None

    gate = _load_gate_module()
    ledger = build_retry_ledger(conn, task_id)
    highest = max((int(item["attempt_id"]) for item in ledger), default=0)
    run_count = conn.execute(
        "SELECT COUNT(*) FROM task_runs WHERE task_id = ?",
        (task_id,),
    ).fetchone()[0]
    attempt_id = max(highest, int(run_count), 1)

    receipt: Any = None
    if isinstance(metadata, dict):
        receipt = metadata.get("g14_receipt") or metadata.get("verifier_receipt")
    if receipt is None:
        receipt = _latest_receipt_event(conn, task_id)

    artifact_sha256 = ""
    if isinstance(metadata, dict) and isinstance(metadata.get("artifact_sha256"), str):
        artifact_sha256 = metadata["artifact_sha256"].strip().lower()
    elif isinstance(receipt, dict) and isinstance(receipt.get("artifact_sha256"), str):
        artifact_sha256 = receipt["artifact_sha256"].strip().lower()
    elif receipt is None:
        # Preserve G14_MISSING rather than artifact_sha256_invalid when receipt is absent.
        artifact_sha256 = _SENTINEL_ZERO_SHA256

    builder_family = str(policy.get("builder_family") or "").strip() or "unknown"
    budget_cap = policy.get("budget_cap_usd")
    current_spend = policy.get("current_attempt_spend_usd", 0.0)
    if attempt_id <= highest:
        # Attempt spend already captured in task_runs ledger.
        current_spend = 0.0

    verdict = gate.verify_card_settlement(
        card_id=task_id,
        attempt_id=attempt_id,
        artifact_sha256=artifact_sha256,
        builder_family=builder_family,
        verifier_receipt=receipt,
        budget_cap_usd=budget_cap if budget_cap is not None else 0,
        retry_ledger=ledger,
        current_attempt_spend_usd=current_spend,
    )
    return {
        "run_id": expected_run_id if expected_run_id is not None else row["current_run_id"],
        "verdict": verdict.to_dict(),
    }


def record_g14_settlement(
    conn: sqlite3.Connection,
    task_id: str,
    settlement: Optional[dict[str, Any]],
) -> bool:
    """Persist ``g14_settlement`` event inside ``complete_task``'s txn. False blocks closure."""
    if settlement is None:
        return True
    from hermes_cli.kanban_db import _append_event

    verdict = settlement["verdict"]
    _append_event(conn, task_id, "g14_settlement", verdict, run_id=settlement.get("run_id"))
    if not verdict.get("allowed"):
        detail = f"G14 settlement {verdict.get('g14_status')}: {verdict.get('reason')}"
        conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?", (detail, task_id))
        return False
    return True


def check_g14_retry_budget(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Return a guard reason if starting the next retry would violate the cumulative cap."""
    policy = _load_g14_policy(conn, task_id)
    budget_cap = policy.get("budget_cap_usd")
    if budget_cap is None:
        return None
    gate = _load_gate_module()
    ledger = build_retry_ledger(conn, task_id)
    highest = max((int(item["attempt_id"]) for item in ledger), default=0)
    run_count = conn.execute(
        "SELECT COUNT(*) FROM task_runs WHERE task_id = ?",
        (task_id,),
    ).fetchone()[0]
    next_attempt_id = max(highest, int(run_count)) + 1
    estimate = policy.get("estimated_attempt_spend_usd")
    if estimate is None:
        estimate = ledger[-1]["spend_usd"] if ledger else 0.0
    verdict = gate.check_retry_admission(
        card_id=task_id,
        next_attempt_id=next_attempt_id,
        estimated_attempt_spend_usd=estimate,
        budget_cap_usd=budget_cap,
        retry_ledger=ledger,
    )
    if not verdict.allowed:
        return "g14_budget_cap_exceeded"
    return None
