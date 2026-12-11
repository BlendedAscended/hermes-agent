"""W0b: which context weighed on a finished task, read from the worker's own session trace.

A worker that reports its own relevance is grading itself (G14). The trace cannot lie that way:
it is the record of what the worker opened, ran and wrote.

Hermes does not record a kanban worker's task id on its session row (``tasks.session_id`` is the
session that CREATED the task, not the one that did the work). So the session is found after the
fact: a kanban session in the run's profile that began right after the run was claimed and whose
own tool calls name the task id. A v2 receipt's ``worker_session_id`` is only cross checked
against that.

Relevance here is a provable lower bound, not a judgment. A path or URL is relevant when it was
carried forward: it appears again in a later tool call, or in the receipt or handoff. Context
opened once and never mentioned again counts as dropped. Reading that informed only the
worker's prose is therefore undercounted, which is the safe direction for a trimmer.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

from hermes_cli import kanban_task_continuity as kc

# Boards whose sessions this module will not open (N3, G6). The loop that schedules this
# (W1) owns the positive allowlist; this is the floor under it. It is matched on the real path
# of the board file, so a symlink to the board is caught. A copy of the file under another name
# is not: nothing here can tell a copied PHI board from any other.
PHI_BOARDS = frozenset({"priorzap-phi"})

# Real boards: the worker session starts 5 to 27 seconds after the claim. Both timestamps use
# the same clock, so a session starting before the claim is a previous worker, not clock skew.
_MAX_RELEVANT = 100
_MAX_REF_LENGTH = 300
_PROFILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
# A URL, or an absolute or home relative path with at least two segments.
_REF_RE = re.compile(r"https?://[^\s\"'<>)\]\\]+|(?<![\w/.~-])(?:~|/)[\w.@+~-]*(?:/[\w.@+~-]+)+")


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _clean_url(ref: str) -> str:
    """Scheme, host and path only. Credentials and tokens ride in userinfo, the query and the fragment.

    This copies references out of a worker's tool calls into a stored, later rendered, observation,
    so what is kept must not be able to carry a secret the worker happened to type into a URL.
    A secret that is itself a path segment (a webhook URL) is not detectable here.
    """
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in ref):
        return ""
    try:
        parts = urllib.parse.urlsplit(ref)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return ""
    if not parts.scheme or not host:
        return ""
    authority = parts.netloc.rsplit("@", 1)[-1]
    netloc = f"[{host}]" if authority.startswith("[") or ":" in host else host
    if port is not None:
        netloc += f":{port}"
    return f"{parts.scheme}://{netloc}{parts.path}"


def _normalise(ref: str) -> str:
    ref = ref.rstrip(".,;:'\")]")
    if ref.startswith("http"):
        return _clean_url(ref)
    return os.path.normpath(os.path.expanduser(ref))


def _refs_in(value: Any) -> list[str]:
    seen: list[str] = []
    for text in _strings(value):
        for match in _REF_RE.findall(text):
            ref = _normalise(match)
            if 3 < len(ref) <= _MAX_REF_LENGTH and ref not in seen:
                seen.append(ref)
    return seen


def _board_excluded(conn: sqlite3.Connection) -> bool:
    for row in conn.execute("PRAGMA database_list"):
        parts = Path(os.path.realpath(row[2])).parts if row[2] else ()
        if "boards" in parts and PHI_BOARDS.intersection(parts):
            return True
    return False


def _state_db(home: Path, profile: str | None) -> Path | None:
    if not profile or profile == "default":
        return home / "state.db"
    if not _PROFILE_RE.match(profile):
        return None
    return home / "profiles" / profile / "state.db"


def _contains_task_id(value: Any, task_id: str) -> bool:
    if isinstance(value, dict):
        return value.get("task_id") == task_id or any(_contains_task_id(item, task_id) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_task_id(item, task_id) for item in value)
    return False


def _tool_calls_name_task(raw_calls: str, task_id: str) -> bool:
    try:
        calls = json.loads(raw_calls)
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(calls, list):
        return False
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        arguments = function.get("arguments") if isinstance(function, dict) else None
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                continue
        if _contains_task_id(arguments, task_id):
            return True
    return False


def _sessions_naming_task(state: sqlite3.Connection, task_id: str, start: float,
                          end: float | None = None) -> list[str]:
    """Kanban sessions in the task run interval that name the task in their own tool calls.

    A worker is spawned after its run is claimed, so its session starts at the run's start. A
    session that merely overlaps the run is not enough: on the real board the previous task's
    worker ends just before this run begins and names this task once, late, when it promotes
    its dependent (the first mention sits hundreds of messages in). It started before the claim.
    When the run has an end time, ignore sessions that started afterward. Do not impose a fixed
    spawn delay: a valid worker can take longer than expected to start.
    """
    query = "SELECT id FROM sessions WHERE source='kanban' AND started_at >= ?"
    params: tuple[float, ...] = (start,)
    if end is not None:
        query += " AND started_at <= ?"
        params += (end,)
    candidates = state.execute(query + " ORDER BY started_at", params).fetchall()
    matches = []
    for (session_id,) in candidates:
        calls = state.execute(
            "SELECT tool_calls FROM messages WHERE session_id=? AND role='assistant' "
            "AND tool_calls IS NOT NULL AND tool_calls != ''", (session_id,)).fetchall()
        if any(_tool_calls_name_task(raw_calls, task_id) for (raw_calls,) in calls):
            matches.append(session_id)
    return matches


def _trace(state: sqlite3.Connection, session_id: str) -> tuple[list[dict], int]:
    """Tool calls in order, each with the paths and URLs in its arguments."""
    calls: list[dict] = []
    unparsed = 0
    rows = state.execute(
        "SELECT tool_calls FROM messages WHERE session_id=? AND role='assistant' "
        "AND tool_calls IS NOT NULL AND tool_calls != '' ORDER BY id", (session_id,))
    for (raw_calls,) in rows:
        try:
            batch = json.loads(raw_calls)
        except (TypeError, json.JSONDecodeError):
            unparsed += 1
            continue
        for call in batch if isinstance(batch, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                unparsed += 1
                continue
            args = function.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    pass  # keep the raw string: its paths still count
            calls.append({"tool": str(function.get("name")), "refs": _refs_in(args)})
    return calls, unparsed


def _relevance(calls: list[dict], receipt_refs: set[str]) -> tuple[list[dict], int]:
    first: dict[str, int] = {}
    later: dict[str, set[int]] = {}
    for index, call in enumerate(calls):
        for ref in call["refs"]:
            if ref not in first:
                first[ref] = index
            elif index > first[ref]:
                later.setdefault(ref, set()).add(index)
    relevant = []
    for ref, index in first.items():
        uses, in_receipt = len(later.get(ref, ())), ref in receipt_refs
        if uses or in_receipt:
            relevant.append({"ref": ref, "first_call": index, "later_uses": uses, "in_receipt": in_receipt})
    relevant.sort(key=lambda item: (not item["in_receipt"], -item["later_uses"], item["first_call"], item["ref"]))
    return relevant, len(first)


def _skipped(reason: str, **extra: Any) -> dict:
    return {"status": "skipped", "reason": reason, **extra}


def derive_relevance(conn: sqlite3.Connection, receipt_id: int, *, hermes_home: str | Path | None = None) -> dict:
    """Record, once, which context a receipt's worker carried forward. Never raises on a missing trace.

    Records nothing, and says why, when the trace cannot be found, read, or told apart from
    another session's. Raises only for a board this module must not read at all.
    """
    if _board_excluded(conn):
        raise kc.OutcomeReceiptError("this board is excluded from session trace reads (PHI fence)")
    row, receipt = kc._receipt_payload(conn, receipt_id)
    handoff = json.loads(row["payload_json"]).get("handoff")
    run = conn.execute("SELECT profile, started_at, ended_at FROM task_runs WHERE id=?", (row["run_id"],)).fetchone()
    if run is None:
        return _skipped("the run row for this receipt is gone")
    home = Path(hermes_home) if hermes_home else Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    path = _state_db(home, run["profile"])
    if path is None or not path.is_file():
        return _skipped("no state.db for this run's profile", profile=run["profile"])
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as state:
            hits = _sessions_naming_task(state, row["task_id"], run["started_at"], run["ended_at"])
            if not hits:
                return _skipped("no kanban session in this window names the task id")
            if len(hits) > 1:
                return _skipped("more than one kanban session names the task id", sessions=hits)
            session_id = hits[0]
            calls, unparsed = _trace(state, session_id)
    except sqlite3.Error as exc:
        return _skipped(f"state.db could not be read: {type(exc).__name__}")
    relevant, seen = _relevance(calls, set(_refs_in([receipt, handoff])))
    claimed = receipt.get("worker_session_id")
    payload = {
        "session_id": session_id, "linked_by": "task_id_in_tool_calls",
        "claimed_session_id": claimed, "claim_matches": None if claimed is None else claimed == session_id,
        "trace_tool_calls": len(calls), "unparsed_calls": unparsed, "refs_seen": seen,
        "relevant": relevant[:_MAX_RELEVANT], "relevant_truncated": len(relevant) > _MAX_RELEVANT,
        "dropped": seen - len(relevant),
    }
    # The trace length is in the key: a session resumed later is a new observation, not a conflict.
    obs_id, duplicate = kc.record_observation(
        conn, receipt_id, "relevance_derived", payload,
        dedupe_key=f"relevance:{receipt_id}:{session_id}:{len(calls)}")
    return {"status": "derived", "observation_id": obs_id, "duplicate": duplicate, "session_id": session_id,
            "relevant": len(relevant), "dropped": payload["dropped"], "claim_matches": payload["claim_matches"]}
