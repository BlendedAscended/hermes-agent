"""Task-scoped progress and outcome evidence for dispatcher recovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from hermes_cli import kanban_db as kb

# Verification evidence used to live only where the worker happened to write it,
# usually a profile scratch directory that is pruned after a day. The digest in
# the receipt then pointed at nothing, so an old acceptance could never be
# re-checked. Every receipt now keeps its own copy here, named by that digest.
def _evidence_root() -> Path:
    """Resolved per call so an isolated board root (tests, a second profile) stays isolated."""
    override = os.environ.get("HERMES_EVIDENCE_ROOT")
    if override:
        return Path(override).expanduser()
    return kb.kanban_home() / "evidence"


def _safe_component(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value))[:80] or "unknown"

CONTINUITY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_checkpoints (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER NOT NULL,
 tenant TEXT, owner_token TEXT NOT NULL, payload_json TEXT NOT NULL,
 digest TEXT NOT NULL, created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoint_task ON task_checkpoints(task_id, id);
CREATE TABLE IF NOT EXISTS task_outcome_receipts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER NOT NULL,
 tenant TEXT, owner_token TEXT NOT NULL, input_digest TEXT NOT NULL,
 idempotency_key TEXT NOT NULL, disposition TEXT NOT NULL, payload_json TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'accepted', accepted_at INTEGER NOT NULL,
 reconciled_at INTEGER, transition_run_id INTEGER,
 UNIQUE(task_id, run_id), UNIQUE(task_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_receipt_pending ON task_outcome_receipts(state, task_id);
"""

# W0a (provenance loop): what happened to the work AFTER its receipt. A receipt is write
# once (byte identical replay), so later facts cannot go in it. They append here instead,
# in the same shape as vflow2.0's RunEvent (sequence_no, dedupe_key, trace_id, span_id).
# Statements kept whole: the triggers contain ';' so this list is never split.
OBSERVATION_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS task_outcome_observations (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 receipt_id INTEGER NOT NULL REFERENCES task_outcome_receipts(id),
 task_id TEXT NOT NULL, event_type TEXT NOT NULL, sequence_no INTEGER NOT NULL,
 source TEXT NOT NULL, payload_json TEXT NOT NULL, dedupe_key TEXT NOT NULL UNIQUE,
 trace_id TEXT, span_id TEXT, observed_at INTEGER NOT NULL,
 UNIQUE(receipt_id, sequence_no))""",
    "CREATE INDEX IF NOT EXISTS idx_observation_receipt ON task_outcome_observations(receipt_id, sequence_no)",
    """CREATE TRIGGER IF NOT EXISTS task_outcome_observations_no_update
 BEFORE UPDATE ON task_outcome_observations
 BEGIN SELECT RAISE(ABORT, 'task_outcome_observations is append only'); END""",
    """CREATE TRIGGER IF NOT EXISTS task_outcome_observations_no_delete
 BEFORE DELETE ON task_outcome_observations
 BEGIN SELECT RAISE(ABORT, 'task_outcome_observations is append only'); END""",
    # INSERT OR REPLACE deletes the conflicting row without firing the DELETE trigger
    # (recursive_triggers is off by default), so a replace would rewrite history. Refuse it.
    """CREATE TRIGGER IF NOT EXISTS task_outcome_observations_no_replace
 BEFORE INSERT ON task_outcome_observations
 WHEN EXISTS (SELECT 1 FROM task_outcome_observations
              WHERE id = NEW.id OR dedupe_key = NEW.dedupe_key
                 OR (receipt_id = NEW.receipt_id AND sequence_no = NEW.sequence_no))
 BEGIN SELECT RAISE(ABORT, 'task_outcome_observations is append only'); END""",
)
# Deterministic signals first (R5). "model" is allowed only for the ambiguous remainder
# and is always labeled, so a reader never mistakes a judgment for a probe.
OBSERVATION_TYPES = frozenset({"merged", "not_merged", "reverted", "reopened", "probe_passed", "probe_failed",
                               "relevance_derived"})
OBSERVATION_SOURCES = frozenset({"deterministic", "model"})
RECEIPT_VERSIONS = frozenset({1, 2})
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")  # sha1, or sha256 object format


class OutcomeReceiptError(ValueError):
    """A worker receipt is incomplete, stale, conflicting, or untrusted."""


def validate_handoff_artifacts(handoff: dict) -> None:
    metadata = handoff.get("metadata")
    if not isinstance(metadata, dict):
        return
    artifacts = metadata.get("artifacts") or []
    if not isinstance(artifacts, list):
        raise OutcomeReceiptError("handoff artifacts must be an array")
    for artifact in artifacts:
        if not isinstance(artifact, str) or not Path(artifact).is_absolute() or not Path(artifact).is_file():
            raise OutcomeReceiptError(f"handoff artifact is not a readable absolute file: {artifact!r}")


def ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in CONTINUITY_SCHEMA_SQL.split(";"):
        if statement.strip():
            conn.execute(statement)


def _ensure_observation_schema(conn: sqlite3.Connection) -> None:
    # Write path only. ensure_schema also runs on read only connections (worker context,
    # model policy), where creating a table that does not exist yet would fail.
    for statement in OBSERVATION_SCHEMA_STATEMENTS:
        conn.execute(statement)


def _has_observation_table(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_outcome_observations'"
                        ).fetchone() is not None


def _validate_receipt_v2(receipt: dict) -> None:
    """v2 adds who did the work and what it changed; v1 stays valid unchanged.

    worker_session_id ties the receipt to the session trace, so relevance (W0b) is read
    from what the worker actually did rather than from the worker grading itself (G14).
    """
    session_id = receipt.get("worker_session_id")
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 200:
        raise OutcomeReceiptError("outcome_receipt version 2 requires a bounded worker_session_id")
    commits = receipt.get("commits", [])
    if not isinstance(commits, list):
        raise OutcomeReceiptError("outcome_receipt commits must be an array")
    for commit in commits:
        if (not isinstance(commit, dict) or not isinstance(commit.get("repo"), str)
                or not Path(commit["repo"]).is_absolute()
                or not isinstance(commit.get("sha"), str) or not _SHA_RE.match(commit["sha"])):
            raise OutcomeReceiptError(f"outcome_receipt commit needs an absolute repo and a hex sha: {commit!r}")


def task_input_digest(conn: sqlite3.Connection, task_id: str) -> str:
    row = conn.execute(
        "SELECT title, body, completion_contract, tenant FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise OutcomeReceiptError(f"unknown task {task_id}")
    raw = json.dumps(dict(row), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _json_digest(payload: dict) -> tuple[str, str]:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return raw, hashlib.sha256(raw.encode()).hexdigest()


def _task_run(conn: sqlite3.Connection, task_id: str, run_id: int):
    return conn.execute(
        "SELECT t.status, t.current_run_id, t.claim_lock, t.tenant, r.claim_lock AS run_lock "
        "FROM tasks t JOIN task_runs r ON r.task_id=t.id WHERE t.id=? AND r.id=?",
        (task_id, int(run_id)),
    ).fetchone()


def _norm_tenant(value: Any) -> Any:
    """Normalize the string spellings of an empty tenant to None.

    A task with `tenant IS NULL` must be receipted with a bare JSON null. Some
    models serialize that as the string "null"/"None" instead, which then fails
    the ownership check on a card whose work is already finished. Treat the
    string spellings of "no tenant" as no tenant.
    """
    if isinstance(value, str):
        text = value.strip()
        if text == "" or text.lower() in {"null", "none", "nil", "undefined"}:
            return None
    return value


def _verify_owner(conn: sqlite3.Connection, task_id: str, run_id: int, tenant: Any, token: str):
    row = _task_run(conn, task_id, run_id)
    if row is None or row["status"] != "running" or row["current_run_id"] != int(run_id):
        raise OutcomeReceiptError("receipt task/run is not the active run")
    if _norm_tenant(row["tenant"]) != _norm_tenant(tenant):
        raise OutcomeReceiptError("receipt tenant does not match the task")
    if not token or row["claim_lock"] != token or row["run_lock"] != token:
        raise OutcomeReceiptError("receipt claim token is stale or does not own the active run")
    return row


def _persist_evidence(receipt: dict, task_id: str) -> None:
    """Copy the verification artifact somewhere that outlives the scratch dir.

    Runs before verification so a replay whose source file was already pruned can
    still be checked against the durable copy. The target name is derived from the
    digest, so a retry lands on the same file and the stored payload stays byte
    identical, which is what the idempotency check compares.

    Never raises: a failure to copy leaves the receipt untouched, and the normal
    verification then reports the real problem.
    """
    verification = receipt.get("verification")
    if not isinstance(verification, dict):
        return
    path = verification.get("evidence_path")
    digest = verification.get("evidence_sha256")
    if not isinstance(path, str) or not isinstance(digest, str) or len(digest) < 16:
        return
    source = Path(path)
    target_dir = _evidence_root() / _safe_component(task_id)
    target = target_dir / f"{_safe_component(digest[:16])}{source.suffix or '.json'}"
    try:
        if not target.exists():
            if not source.exists():
                return
            target_dir.mkdir(parents=True, exist_ok=True)
            staging = target.with_name(target.name + ".tmp")
            staging.write_bytes(source.read_bytes())
            os.replace(staging, target)
        verification.setdefault("source_path", str(source))
        verification["evidence_path"] = str(target)
    except OSError:
        return


def _verify_evidence(receipt: dict) -> None:
    verification = receipt.get("verification")
    if not isinstance(verification, dict):
        raise OutcomeReceiptError("receipt verification must be an object")
    passed, failed, skipped, exit_code = (
        verification.get(k) for k in ("passed", "failed", "skipped", "exit_code")
    )
    values = (passed, failed, skipped, exit_code)
    if any(isinstance(v, bool) or not isinstance(v, int) for v in values):
        raise OutcomeReceiptError("verification counts and exit_code must be integers")
    if passed < 1 or failed != 0 or skipped < 0 or exit_code != 0:
        raise OutcomeReceiptError("verification must include a passing result and zero failures")
    path = verification.get("evidence_path")
    digest = verification.get("evidence_sha256")
    if not isinstance(path, str) or not Path(path).is_absolute() or not isinstance(digest, str):
        raise OutcomeReceiptError("verification requires an absolute evidence path and SHA-256")
    evidence_path = Path(path)
    try:
        raw = evidence_path.read_bytes()
    except OSError as exc:
        raise OutcomeReceiptError(f"verification evidence is unreadable: {path}") from exc
    actual = hashlib.sha256(raw).hexdigest()
    if actual != digest:
        raise OutcomeReceiptError("verification evidence digest mismatch")
    try:
        saved = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OutcomeReceiptError("verification evidence must be JSON") from exc
    if any(saved.get(key) != verification[key] for key in ("passed", "failed", "skipped", "exit_code")):
        raise OutcomeReceiptError("verification fields do not match the saved result artifact")
    refs = receipt.get("evidence")
    if not isinstance(refs, list) or not refs:
        raise OutcomeReceiptError("receipt must include at least one evidence reference")
    seen: set[str] = set()
    for item in refs:
        if not isinstance(item, dict):
            raise OutcomeReceiptError("evidence references must be objects")
        ref, ref_hash = item.get("path"), item.get("sha256")
        if not isinstance(ref, str) or not Path(ref).is_absolute() or not isinstance(ref_hash, str):
            raise OutcomeReceiptError("evidence reference requires an absolute path and SHA-256")
        if ref in seen:
            raise OutcomeReceiptError("duplicate evidence reference")
        seen.add(ref)
        try:
            actual_ref = hashlib.sha256(Path(ref).read_bytes()).hexdigest()
        except OSError as exc:
            raise OutcomeReceiptError(f"evidence reference is unreadable: {ref}") from exc
        if actual_ref != ref_hash:
            raise OutcomeReceiptError(f"evidence digest mismatch: {ref}")


def _checkpoint(conn: sqlite3.Connection, task_id: str, run_id: int, tenant: Any,
                token: str, payload: dict) -> int:
    _verify_owner(conn, task_id, run_id, tenant, token)
    raw, digest = _json_digest(payload)
    cur = conn.execute(
        "INSERT INTO task_checkpoints(task_id,run_id,tenant,owner_token,payload_json,digest,created_at) "
        "VALUES(?,?,?,?,?,?,?)", (task_id, run_id, tenant, token, raw, digest, int(time.time())),
    )
    kb._append_event(conn, task_id, "checkpoint_saved", {"checkpoint_id": cur.lastrowid,
        "digest": digest}, run_id=run_id)
    return int(cur.lastrowid)


def checkpoint_worker(conn: sqlite3.Connection, task_id: str, run_id: int, token: str,
                      checkpoint: dict | None, *, note: str | None = None) -> int:
    """Persist worker supplied progress at heartbeat or an automatic safe point."""
    ensure_schema(conn)
    task = kb.get_task(conn, task_id)
    payload = dict(checkpoint or {})
    payload.setdefault("version", 1)
    payload.update(task_id=task_id, run_id=int(run_id), tenant=task.tenant if task else None)
    payload.setdefault("completed_steps", [])
    payload.setdefault("evidence", [])
    payload.setdefault("next_action", note or "continue_current_task")
    payload.setdefault("pending_dependency", None)
    payload.setdefault("waiting_reason", None)
    payload.setdefault("recovery_owner", "kanban_dispatcher")
    payload.setdefault("recovery_trigger", "next_dispatch_tick")
    payload.setdefault("last_error", None)
    if not isinstance(payload["completed_steps"], list) or not isinstance(payload["evidence"], list):
        raise OutcomeReceiptError("checkpoint steps and evidence must be arrays")
    if not isinstance(payload["next_action"], str) or not payload["next_action"].strip():
        raise OutcomeReceiptError("checkpoint next_action is required")
    if len(json.dumps(payload, ensure_ascii=False)) > 64000:
        raise OutcomeReceiptError("checkpoint exceeds the 64 KB limit")
    with kb.write_txn(conn, allow_nested=True):
        return _checkpoint(conn, task_id, run_id, task.tenant if task else None, token, payload)


def checkpoint_recovery(conn: sqlite3.Connection, task_id: str, run_id: int, token: str,
                        reason: str, trigger: str) -> int:
    ensure_schema(conn)
    task = kb.get_task(conn, task_id)
    payload = latest_checkpoint(conn, task_id) or {}
    payload.update(version=1, task_id=task_id, run_id=int(run_id),
        tenant=task.tenant if task else None, next_action="resume_saved_progress",
        waiting_reason=None, recovery_owner="kanban_dispatcher", recovery_trigger=trigger,
        last_error=reason)
    payload.setdefault("completed_steps", [])
    payload.setdefault("evidence", [])
    with kb.write_txn(conn, allow_nested=True):
        return _checkpoint(conn, task_id, run_id, task.tenant if task else None, token, payload)


def accept_outcome(conn: sqlite3.Connection, task_id: str, run_id: int, token: str,
                   receipt: dict, handoff: dict) -> tuple[int, bool]:
    """Durably accept verified, task-bound proof before a canonical transition."""
    ensure_schema(conn)
    if not isinstance(receipt, dict) or receipt.get("version") not in RECEIPT_VERSIONS:
        raise OutcomeReceiptError("outcome_receipt version 1 or 2 is required")
    if receipt.get("version") == 2:
        _validate_receipt_v2(receipt)
    for name, expected in (("task_id", task_id), ("run_id", int(run_id))):
        if receipt.get(name) != expected:
            raise OutcomeReceiptError(f"outcome_receipt {name} does not match this worker")
    if receipt.get("disposition") not in {"complete", "review"}:
        raise OutcomeReceiptError("outcome_receipt disposition must be complete or review")
    if receipt.get("external_effect_state") != "none":
        raise OutcomeReceiptError("external outcome is ambiguous and cannot be auto-reconciled")
    idempotency_key = receipt.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200:
        raise OutcomeReceiptError("a bounded idempotency_key is required")
    # Persist before the payload digest so the stored row points at the durable
    # copy. Verification itself stays after the replay check: a retry that is
    # byte identical to the stored row must not fail because the source tree it
    # referenced has since been cleaned.
    _persist_evidence(receipt, task_id)
    stored = {"receipt": receipt, "handoff": handoff}
    raw, _ = _json_digest(stored)
    input_digest = task_input_digest(conn, task_id)
    if receipt.get("input_sha256") != input_digest:
        raise OutcomeReceiptError("receipt input digest does not match current task input")
    previous = conn.execute(
        "SELECT id,idempotency_key,payload_json FROM task_outcome_receipts "
        "WHERE task_id=? AND run_id=?", (task_id, int(run_id)),
    ).fetchone()
    if previous:
        if previous["idempotency_key"] == idempotency_key and previous["payload_json"] == raw:
            return int(previous["id"]), True
        raise OutcomeReceiptError("a conflicting outcome receipt already owns this task run")
    _verify_evidence(receipt)
    _verify_owner(conn, task_id, run_id, receipt.get("tenant"), token)
    # Store the canonical spelling: a task with `tenant IS NULL` must land a NULL
    # column, not the string "null"/"None" a model may serialize, so the receipt
    # stays reconcilable through the same normalized comparison _verify_owner uses.
    tenant = _norm_tenant(receipt.get("tenant"))
    with kb.write_txn(conn):
        previous = conn.execute(
            "SELECT id,idempotency_key,payload_json,state FROM task_outcome_receipts "
            "WHERE task_id=? AND run_id=?", (task_id, int(run_id)),
        ).fetchone()
        if previous:
            if previous["idempotency_key"] == idempotency_key and previous["payload_json"] == raw:
                return int(previous["id"]), True
            raise OutcomeReceiptError("a conflicting outcome receipt already owns this task run")
        _verify_owner(conn, task_id, run_id, receipt.get("tenant"), token)
        cur = conn.execute(
            "INSERT INTO task_outcome_receipts(task_id,run_id,tenant,owner_token,input_digest,"
            "idempotency_key,disposition,payload_json,state,accepted_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, int(run_id), tenant, token, input_digest, idempotency_key,
             receipt["disposition"], raw, "accepted", int(time.time())),
        )
        checkpoint = {"version": 1, "task_id": task_id, "run_id": int(run_id),
            "tenant": tenant, "completed_steps": receipt.get("completed_steps", []),
            "evidence": receipt["evidence"], "next_action": "reconcile_accepted_outcome",
            "pending_dependency": None, "waiting_reason": None, "recovery_owner": "kanban_dispatcher",
            "recovery_trigger": "next_dispatch_tick", "last_error": None}
        _checkpoint(conn, task_id, run_id, tenant, token, checkpoint)
        kb._append_event(conn, task_id, "outcome_accepted", {"receipt_id": cur.lastrowid,
            "idempotency_key": idempotency_key, "disposition": receipt["disposition"]}, run_id=run_id)
        return int(cur.lastrowid), False


def reconcile_receipt(conn: sqlite3.Connection, receipt_id: int) -> bool:
    """Use canonical lifecycle APIs; exact terminal replays only read state."""
    ensure_schema(conn)
    row = conn.execute("SELECT * FROM task_outcome_receipts WHERE id=?", (int(receipt_id),)).fetchone()
    if row is None:
        return False
    task = kb.get_task(conn, row["task_id"])
    payload = json.loads(row["payload_json"])
    disposition = row["disposition"]
    target = "done" if disposition == "complete" else "review"
    # Normalize both sides exactly as _verify_owner does: a task with `tenant IS
    # NULL` may have been accepted with a string spelling of null ("null"/"None")
    # stored in the column, and comparing raw would strand the finished work in
    # `running` forever (reconcile_receipt is also the dispatcher's repair hook).
    if (task is None
            or _norm_tenant(task.tenant) != _norm_tenant(row["tenant"])
            or task_input_digest(conn, task.id) != row["input_digest"]):
        return False
    if task.status == target:
        with kb.write_txn(conn):
            conn.execute("UPDATE task_outcome_receipts SET state='reconciled',reconciled_at=COALESCE(reconciled_at,?) "
                "WHERE id=?", (int(time.time()), int(receipt_id)))
        return True
    if task.status not in {"running", "ready"}:
        return False
    expected = task.current_run_id if task.status == "running" else None
    handoff = payload["handoff"]
    if disposition == "complete":
        ok = kb.complete_task(conn, task.id, result=handoff.get("result"), summary=handoff.get("summary"),
            metadata=handoff.get("metadata"), created_cards=handoff.get("created_cards"),
            expected_run_id=expected, force=expected is None)
    else:
        ok = kb.request_review(conn, task.id, summary=handoff.get("summary"), metadata=handoff.get("metadata"),
            reviewer=handoff.get("reviewer"), expected_run_id=expected, force=expected is None)
    if not ok:
        return False
    final = kb.get_task(conn, task.id)
    if final is None or final.status != target:
        return False
    run = kb.latest_run(conn, task.id)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_outcome_receipts SET state='reconciled',reconciled_at=?,transition_run_id=? "
            "WHERE id=? AND state='accepted'", (int(time.time()), run.id if run else None, int(receipt_id)))
    return True


def reconcile_pending_outcomes(conn: sqlite3.Connection) -> list[int]:
    """Dispatcher hook: finish accepted work before it can be spawned again."""
    ensure_schema(conn)
    rows = conn.execute("SELECT id FROM task_outcome_receipts WHERE state='accepted' ORDER BY id").fetchall()
    done = []
    for row in rows:
        if reconcile_receipt(conn, int(row["id"])):
            done.append(int(row["id"]))
    return done


def accept_and_reconcile(conn: sqlite3.Connection, task_id: str, run_id: int, token: str,
                         receipt: dict, handoff: dict) -> int:
    receipt_id, _ = accept_outcome(conn, task_id, run_id, token, receipt, handoff)
    task = kb.get_task(conn, task_id)
    target = "done" if receipt.get("disposition") == "complete" else "review"
    if task and task.status == target:
        reconcile_receipt(conn, receipt_id)
        return receipt_id
    _verify_owner(conn, task_id, run_id, receipt.get("tenant"), token)
    if not reconcile_receipt(conn, receipt_id):
        raise OutcomeReceiptError("accepted receipt remains pending canonical reconciliation")
    return receipt_id


def latest_checkpoint(conn: sqlite3.Connection, task_id: str) -> dict | None:
    ensure_schema(conn)
    row = conn.execute("SELECT payload_json,digest FROM task_checkpoints WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (task_id,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
        if _json_digest(payload)[1] != row["digest"]:
            return {"integrity_error": "checkpoint digest mismatch"}
        return payload
    except (TypeError, json.JSONDecodeError):
        return {"integrity_error": "checkpoint JSON malformed"}


def record_observation(conn: sqlite3.Connection, receipt_id: int, event_type: str, payload: dict, *,
                       dedupe_key: str, source: str = "deterministic", trace_id: str | None = None,
                       span_id: str | None = None) -> tuple[int, bool]:
    """Append one fact about a receipt's outcome. Returns (id, duplicate).

    The receipt row is never touched, so its stored payload and digest stay byte
    identical. Replaying the same dedupe_key with the same fact is a no-op; the same
    key with a different fact is a conflict, never an overwrite.
    """
    ensure_schema(conn)
    if event_type not in OBSERVATION_TYPES:
        raise OutcomeReceiptError(f"unknown observation type {event_type!r}")
    if source not in OBSERVATION_SOURCES:
        raise OutcomeReceiptError(f"unknown observation source {source!r}")
    if not isinstance(payload, dict):
        raise OutcomeReceiptError("observation payload must be an object")
    if not isinstance(dedupe_key, str) or not dedupe_key.strip() or len(dedupe_key) > 300:
        raise OutcomeReceiptError("a bounded observation dedupe_key is required")
    raw, _ = _json_digest(payload)
    with kb.write_txn(conn, allow_nested=True):
        _ensure_observation_schema(conn)
        receipt = conn.execute("SELECT id, task_id FROM task_outcome_receipts WHERE id=?",
                               (int(receipt_id),)).fetchone()
        if receipt is None:
            raise OutcomeReceiptError(f"unknown receipt {receipt_id}")
        existing = conn.execute(
            "SELECT id, receipt_id, event_type, source, payload_json FROM task_outcome_observations "
            "WHERE dedupe_key=?", (dedupe_key,)).fetchone()
        if existing:
            same = (existing["receipt_id"] == int(receipt_id) and existing["event_type"] == event_type
                    and existing["source"] == source and existing["payload_json"] == raw)
            if same:
                return int(existing["id"]), True
            raise OutcomeReceiptError("a different observation already owns this dedupe_key")
        sequence_no = conn.execute(
            "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM task_outcome_observations WHERE receipt_id=?",
            (int(receipt_id),)).fetchone()[0]
        cur = conn.execute(
            "INSERT INTO task_outcome_observations(receipt_id,task_id,event_type,sequence_no,source,"
            "payload_json,dedupe_key,trace_id,span_id,observed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (int(receipt_id), receipt["task_id"], event_type, int(sequence_no), source, raw,
             dedupe_key, trace_id, span_id, int(time.time())))
        kb._append_event(conn, receipt["task_id"], "outcome_observed", {
            "receipt_id": int(receipt_id), "observation_id": cur.lastrowid,
            "event_type": event_type, "source": source})
        return int(cur.lastrowid), False


def observations(conn: sqlite3.Connection, receipt_id: int) -> list[dict]:
    if not _has_observation_table(conn):
        return []
    rows = conn.execute(
        "SELECT * FROM task_outcome_observations WHERE receipt_id=? ORDER BY sequence_no",
        (int(receipt_id),)).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    # check=False on purpose: callers read returncode, since ancestry probes use exit 1 as a valid "no".
    command = ["git", "-C", repo, *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        # One hung or unreadable repo must not abort the other commits' probes, so a failure
        # to run git is reported like any other failed probe (nonzero, with a reason).
        return subprocess.CompletedProcess(command, 124, "", f"{type(exc).__name__}: {exc}")


def _repo_inside(repo: str, roots) -> str | None:
    """The real path of an approved repository root or its linked worktree.

    A receipt names its own repo, so the repo is worker controlled. Without this check a
    worker could point the probe at a throwaway repo it made, where its commit really is an
    ancestor of "main", and have the probe certify work that never landed (G14).

    A nested directory inside an approved working tree is not itself an approved repository
    root. Compare the worker's top level and common directory with each approved root. The
    common directory is shared by linked worktrees and cannot be borrowed through alternates.
    A matching common directory alone is insufficient: a worker can write a ``.git`` file that
    points at an approved repository. Approved roots and supplied paths must both be canonical,
    non-symlink paths. Accept only the approved root itself or a path Git lists as one of its
    registered worktrees.
    """
    supplied = os.path.abspath(os.path.expanduser(repo))
    real = os.path.realpath(supplied)
    if supplied != real:
        return None
    top_level = _git(real, "rev-parse", "--show-toplevel")
    if top_level.returncode == 0 and top_level.stdout.strip():
        worker_root = os.path.realpath(top_level.stdout.strip())
    else:
        bare = _git(real, "rev-parse", "--is-bare-repository")
        if bare.returncode != 0 or bare.stdout.strip() != "true":
            return None
        worker_root = real
    if worker_root != real:
        return None

    common = _git(real, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode != 0 or not common.stdout.strip():
        return None
    git_dir = os.path.realpath(common.stdout.strip())
    for root in roots:
        approved_path = os.path.abspath(os.path.expanduser(str(root)))
        base = os.path.realpath(approved_path)
        if approved_path != base:
            continue
        approved = _git(base, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if approved.returncode != 0 or not approved.stdout.strip() or \
                git_dir != os.path.realpath(approved.stdout.strip()):
            continue
        if real == base:
            return real
        worktrees = _git(base, "worktree", "list", "--porcelain")
        if worktrees.returncode != 0:
            continue
        registered = {
            os.path.abspath(line.removeprefix("worktree "))
            for line in worktrees.stdout.splitlines()
            if line.startswith("worktree ")
        }
        if supplied == real and real in registered:
            return real
    return None


def _repo_key(repo: str) -> str:
    # A fixed width stand in for the path: a long path would overflow the dedupe_key bound,
    # and a path containing ":" would make the key ambiguous.
    return hashlib.sha256(repo.encode()).hexdigest()[:16]


def _skipped(probe: str, repo: str, sha: str, reason: str) -> dict:
    return {"probe": probe, "repo": repo, "sha": sha, "skipped": reason.strip()[:200]}


def _receipt_payload(conn: sqlite3.Connection, receipt_id: int):
    row = conn.execute("SELECT * FROM task_outcome_receipts WHERE id=?", (int(receipt_id),)).fetchone()
    if row is None:
        raise OutcomeReceiptError(f"unknown receipt {receipt_id}")
    return row, json.loads(row["payload_json"])["receipt"]


def probe_outcome(conn: sqlite3.Connection, receipt_id: int, *, default_branch: str = "main",
                  allowed_repo_roots=()) -> list[dict]:
    """Deterministic "did it work" signals for one receipt, each recorded once.

    merged / not_merged: `git merge-base --is-ancestor` against the default branch, never
    `git log --all` (a commit on some branch is not shipped).
    reverted: a commit on the default branch says "This reverts commit <sha>".
    reopened: the task ran again after its receipt was reconciled.
    A probe that cannot run (repo outside the roots, gone, unknown sha, git timed out)
    records nothing and says why.

    Fails closed: the receipt picks its own repo, so a commit is probed only when that repo
    is, or is a linked worktree of, a repository named in ``allowed_repo_roots``. The default
    is none, so nothing is probed until the operator says which repos are trusted. Name the
    repositories themselves: a directory in which workers can run ``git init`` proves nothing.
    The branch is the local ref; pass "origin/main" after a fetch to judge against what is
    actually shipped. A worker that can run git in an approved repo can also move that repo's
    local branches, so only a fetched remote ref is evidence of shipment (G11). The sha is
    resolved to its full form first, so two spellings of one commit share one observation.

    Observations are history, not state: a later ``merged`` does not replace an earlier
    ``not_merged``. A reader takes the highest ``sequence_no`` per kind of fact.
    """
    row, receipt = _receipt_payload(conn, receipt_id)
    results: list[dict] = []
    for commit in receipt.get("commits", []) if receipt.get("version") == 2 else []:
        claimed_repo, claimed_sha = commit["repo"], commit["sha"]
        if not _SHA_RE.match(claimed_sha):  # acceptance checked this; the probe does not rely on it
            results.append(_skipped("merge", claimed_repo, claimed_sha, "sha is not hex"))
            continue
        repo = _repo_inside(claimed_repo, allowed_repo_roots)
        if repo is None:
            results.append(_skipped("merge", claimed_repo, claimed_sha,
                                    "repo is not an approved repository (allowed_repo_roots)"))
            continue
        resolved = _git(repo, "rev-parse", "--verify", "--quiet", f"{claimed_sha}^{{commit}}")
        sha = resolved.stdout.strip()
        if resolved.returncode != 0 or not _FULL_SHA_RE.match(sha):
            results.append(_skipped("merge", repo, claimed_sha,
                                    resolved.stderr or "sha does not resolve to a commit"))
            continue
        ancestor = _git(repo, "merge-base", "--is-ancestor", sha, default_branch)
        if ancestor.returncode not in (0, 1):
            results.append(_skipped("merge", repo, sha, ancestor.stderr))
            continue
        state = "merged" if ancestor.returncode == 0 else "not_merged"
        payload = {"repo": repo, "sha": sha, "branch": default_branch}
        obs_id, dup = record_observation(
            conn, receipt_id, state, payload,
            dedupe_key=f"merge:{receipt_id}:{_repo_key(repo)}:{sha}:{default_branch}:{state}")
        results.append({"probe": "merge", "event_type": state, "observation_id": obs_id, "duplicate": dup})
        reverts = _git(repo, "log", default_branch, "--format=%H", "--no-show-signature",
                       "--fixed-strings", f"--grep=This reverts commit {sha}")
        if reverts.returncode != 0:
            results.append(_skipped("revert", repo, sha, reverts.stderr))
            continue
        for reverting in [line for line in reverts.stdout.split() if line]:
            obs_id, dup = record_observation(
                conn, receipt_id, "reverted", {"repo": repo, "sha": sha, "reverted_by": reverting},
                dedupe_key=f"revert:{receipt_id}:{_repo_key(repo)}:{sha}:{reverting}")
            results.append({"probe": "revert", "event_type": "reverted", "observation_id": obs_id, "duplicate": dup})
    if row["state"] == "reconciled":
        after = max(int(row["run_id"]), int(row["transition_run_id"] or 0))
        for run in conn.execute("SELECT id FROM task_runs WHERE task_id=? AND id>? ORDER BY id",
                                (row["task_id"], after)).fetchall():
            obs_id, dup = record_observation(conn, receipt_id, "reopened", {"run_id": int(run["id"])},
                                             dedupe_key=f"reopen:{receipt_id}:{int(run['id'])}")
            results.append({"probe": "reopen", "event_type": "reopened", "observation_id": obs_id, "duplicate": dup})
    return results
