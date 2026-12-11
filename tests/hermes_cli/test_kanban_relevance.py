"""W0b: relevance read from the worker's session trace, never from the worker's say so.

The gate from the provenance plan: relevance comes with no self report. These tests build a
fake Hermes ``state.db`` and pin how the session is found, what counts as carried forward,
and what the module refuses to do.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_relevance import derive_relevance
from hermes_cli.kanban_task_continuity import (
    OutcomeReceiptError,
    accept_outcome,
    observations,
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


def _accepted(conn, tmp_path, *, version=1, summary="done", **extra):
    task_id = kb.create_task(conn, title="Ship one change", body="scoped", assignee="default", tenant="acct-a")
    task = kb.claim_task(conn, task_id, claimer="fixture-host:worker-1")
    run_id = task.current_run_id
    report = tmp_path / f"result-{task_id}-{run_id}.json"
    report.write_text(json.dumps({"command": "pytest", "exit_code": 0, "passed": 2, "failed": 0, "skipped": 0}))
    digest = hashlib.sha256(report.read_bytes()).hexdigest()
    receipt = {
        "version": version, "task_id": task_id, "run_id": run_id, "tenant": "acct-a",
        "input_sha256": task_input_digest(conn, task_id), "idempotency_key": f"{task_id}:{run_id}:proof",
        "disposition": "complete", "external_effect_state": "none", "completed_steps": ["implementation"],
        "verification": {"exit_code": 0, "passed": 2, "failed": 0, "skipped": 0,
                         "evidence_path": str(report), "evidence_sha256": digest},
        "evidence": [{"path": str(report), "sha256": digest}],
    }
    receipt.update(extra)
    handoff = {"summary": summary, "result": None, "metadata": {}, "created_cards": []}
    receipt_id, _ = accept_outcome(conn, task_id, run_id, task.claim_lock, receipt, handoff)
    run = conn.execute("SELECT profile, started_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
    conn.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (run["started_at"] + 300, run_id))
    return receipt_id, task_id, str(report), run["profile"], int(run["started_at"])


def _state(tmp_path, profile):
    home = tmp_path / ".hermes"
    path = home / "state.db" if not profile or profile == "default" else home / "profiles" / profile / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(
        "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL, ended_at REAL,"
        " title TEXT);"
        "CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
        " tool_calls TEXT);")
    return db, path


def _session(db, session_id, start, calls, *, source="kanban"):
    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (session_id, source, start, start + 50, "t"))
    _more_calls(db, session_id, calls)


def _more_calls(db, session_id, calls):
    for tool, args in calls:
        db.execute("INSERT INTO messages(session_id, role, tool_calls) VALUES (?,?,?)",
                   (session_id, "assistant",
                    json.dumps([{"id": "c", "function": {"name": tool, "arguments": json.dumps(args)}}])))
    db.commit()


def _derive(board, tmp_path, receipt_id):
    return derive_relevance(board, receipt_id, hermes_home=tmp_path / ".hermes")


def test_relevant_context_is_what_was_carried_forward(board, tmp_path):
    receipt_id, task_id, report, profile, start = _accepted(
        board, tmp_path, summary="spec is at https://example.com/spec")
    db, _ = _state(tmp_path, profile)
    _session(db, "s1", start + 1, [
        ("read_file", {"path": "/work/a.py"}),                     # read, then patched: carried forward
        ("read_file", {"path": "/work/b.md"}),                     # read once, never mentioned again
        ("patch", {"path": "/work/a.py", "patch": "x"}),
        ("write_file", {"path": report, "content": "{}"}),         # the receipt's evidence file
        ("web_fetch", {"url": "https://example.com/spec"}),        # cited in the handoff summary
        ("kanban_complete", {"task_id": task_id, "summary": "done"}),
    ])
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "derived" and result["session_id"] == "s1"
    [observed] = observations(board, receipt_id)
    assert observed["event_type"] == "relevance_derived" and observed["source"] == "deterministic"
    payload = observed["payload"]
    assert {item["ref"] for item in payload["relevant"]} == {"/work/a.py", report, "https://example.com/spec"}
    assert payload["dropped"] == 1 and payload["refs_seen"] == 4
    by_ref = {item["ref"]: item for item in payload["relevant"]}
    assert by_ref["/work/a.py"]["later_uses"] == 1 and by_ref["/work/a.py"]["in_receipt"] is False
    assert by_ref[report]["in_receipt"] is True


def test_the_session_is_picked_by_the_task_id_in_its_own_tool_calls(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "other-worker", start + 1, [("read_file", {"path": "/work/x.py"})])
    _session(db, "ours", start + 2, [("kanban_show", {"task_id": task_id})])
    assert _derive(board, tmp_path, receipt_id)["session_id"] == "ours"


def test_two_sessions_naming_the_task_are_ambiguous_and_nothing_is_recorded(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "s1", start + 1, [("kanban_show", {"task_id": task_id})])
    _session(db, "s2", start + 2, [("kanban_show", {"task_id": task_id})])
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "skipped" and sorted(result["sessions"]) == ["s1", "s2"]
    assert observations(board, receipt_id) == []


def test_no_session_in_the_window_records_nothing(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "too-early", start - 100000, [("kanban_show", {"task_id": task_id})])
    _session(db, "not-kanban", start + 1, [("kanban_show", {"task_id": task_id})], source="cli")
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "skipped" and "no kanban session" in result["reason"]
    assert observations(board, receipt_id) == []


def test_a_previous_session_started_one_second_before_claim_is_not_selected(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "previous-worker", start - 1, [("kanban_show", {"task_id": task_id})])

    result = _derive(board, tmp_path, receipt_id)

    assert result["status"] == "skipped" and "no kanban session" in result["reason"]
    assert observations(board, receipt_id) == []


def test_task_id_matching_does_not_accept_a_longer_id_with_the_same_prefix(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "prefix-collision", start + 1,
             [("kanban_show", {"task_id": f"{task_id}-child"})])

    result = _derive(board, tmp_path, receipt_id)

    assert result["status"] == "skipped" and "no kanban session" in result["reason"]
    assert observations(board, receipt_id) == []


def test_a_wrong_worker_session_claim_is_flagged_not_trusted(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path, version=2,
                                                      worker_session_id="claimed-elsewhere")
    db, _ = _state(tmp_path, profile)
    _session(db, "real", start + 1, [("kanban_show", {"task_id": task_id})])
    result = _derive(board, tmp_path, receipt_id)
    assert result["session_id"] == "real" and result["claim_matches"] is False
    assert observations(board, receipt_id)[0]["payload"]["claimed_session_id"] == "claimed-elsewhere"


def test_replay_is_a_noop_and_a_longer_trace_is_a_new_observation(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "s1", start + 1, [("kanban_show", {"task_id": task_id})])
    first = _derive(board, tmp_path, receipt_id)
    again = _derive(board, tmp_path, receipt_id)
    assert again["observation_id"] == first["observation_id"] and again["duplicate"] is True
    _more_calls(db, "s1", [("read_file", {"path": "/work/late.py"})])
    third = _derive(board, tmp_path, receipt_id)
    assert third["duplicate"] is False
    assert [o["event_type"] for o in observations(board, receipt_id)] == ["relevance_derived"] * 2


def test_the_trace_store_is_opened_read_only(board, tmp_path, monkeypatch):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, path = _state(tmp_path, profile)
    _session(db, "s1", start + 1, [("kanban_show", {"task_id": task_id})])
    db.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    opened = []
    real_connect = sqlite3.connect

    def spy(target, *args, **kwargs):
        opened.append(str(target))
        return real_connect(target, *args, **kwargs)

    # SQLite quietly downgrades a read write open of a write protected file, so a chmod cannot
    # prove this; the open request itself has to say read only.
    monkeypatch.setattr(sqlite3, "connect", spy)
    assert _derive(board, tmp_path, receipt_id)["status"] == "derived"
    monkeypatch.undo()
    [uri] = [target for target in opened if "state.db" in target]
    assert uri.startswith("file:") and "mode=ro" in uri
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_a_board_on_the_phi_list_is_refused_before_any_read(tmp_path):
    phi = tmp_path / "boards" / "priorzap-phi"
    phi.mkdir(parents=True)
    conn = sqlite3.connect(phi / "kanban.db")
    conn.row_factory = sqlite3.Row
    with pytest.raises(OutcomeReceiptError, match="PHI fence"):
        derive_relevance(conn, 1, hermes_home=tmp_path)
    conn.close()


def test_a_symlink_to_a_phi_board_is_refused_too(tmp_path):
    phi = tmp_path / "boards" / "priorzap-phi"
    phi.mkdir(parents=True)
    sqlite3.connect(phi / "kanban.db").close()
    alias = tmp_path / "harmless-name.db"
    alias.symlink_to(phi / "kanban.db")
    conn = sqlite3.connect(alias)
    conn.row_factory = sqlite3.Row
    with pytest.raises(OutcomeReceiptError, match="PHI fence"):
        derive_relevance(conn, 1, hermes_home=tmp_path)
    conn.close()


def test_credentials_in_a_url_never_reach_the_stored_observation(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    secret_url = "https://svc-user:hunter2@api.example.com:8443/v1/items/?api_key=SECRET123&x=1#frag-token"
    db, _ = _state(tmp_path, profile)
    _session(db, "s1", start + 1, [
        ("web_fetch", {"url": secret_url}),
        ("web_fetch", {"url": secret_url, "note": "second look"}),   # reused, so it is relevant
        ("kanban_show", {"task_id": task_id}),
    ])
    assert _derive(board, tmp_path, receipt_id)["status"] == "derived"
    [observed] = observations(board, receipt_id)
    assert [item["ref"] for item in observed["payload"]["relevant"]] == ["https://api.example.com:8443/v1/items/"]
    stored = json.dumps(observed)
    assert not any(leak in stored for leak in ("hunter2", "SECRET123", "frag-token", "svc-user"))


def test_url_cleanup_preserves_explicit_zero_port_and_trailing_path_slash():
    from hermes_cli.kanban_relevance import _clean_url

    assert _clean_url("https://example.test:0/path/?token=secret#fragment") == "https://example.test:0/path/"


def test_url_cleanup_preserves_brackets_for_ipvfuture_hosts():
    from hermes_cli.kanban_relevance import _clean_url

    assert _clean_url("https://[v1.foo]:80/path/") == "https://[v1.foo]:80/path/"


def test_url_cleanup_drops_references_without_a_scheme():
    from hermes_cli.kanban_relevance import _clean_url

    assert _clean_url("//example.test/path") == ""


def test_url_cleanup_drops_whitespace_in_malformed_absolute_urls():
    from hermes_cli.kanban_relevance import _clean_url

    assert _clean_url("https://exa mple.com/path") == ""


def test_url_cleanup_drops_del_control_character():
    from hermes_cli.kanban_relevance import _clean_url

    assert _clean_url("https://example.test/path\x7f") == ""


def test_an_unreadable_state_db_is_reported_not_raised(board, tmp_path):
    receipt_id, _, _, profile, _ = _accepted(board, tmp_path)
    _, path = _state(tmp_path, profile)
    path.write_bytes(b"this is not a sqlite file" * 100)
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "skipped" and "could not be read" in result["reason"]


def test_a_profile_name_cannot_walk_out_of_the_profiles_directory(board, tmp_path):
    receipt_id, task_id, _, _, start = _accepted(board, tmp_path)
    # A real, matching trace store sits at the traversal target, so only the name check stops it.
    db, _ = _state(tmp_path, "../../elsewhere")
    _session(db, "s1", start + 1, [("kanban_show", {"task_id": task_id})])
    assert (tmp_path / "elsewhere" / "state.db").is_file()
    with kb.write_txn(board):
        board.execute("UPDATE task_runs SET profile='../../elsewhere'")
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "skipped" and "no state.db" in result["reason"]


def test_a_run_with_no_end_time_is_still_found(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    with kb.write_txn(board):
        board.execute("UPDATE task_runs SET ended_at=NULL")
    db, _ = _state(tmp_path, profile)
    _session(db, "s1", start + 8, [("kanban_show", {"task_id": task_id})])
    assert _derive(board, tmp_path, receipt_id)["status"] == "derived"


def test_the_previous_workers_late_mention_of_this_task_is_not_the_worker(board, tmp_path):
    # Seen on the real board in 9 of 22 receipts: the worker before this one promotes its dependent,
    # so its session names this task id once, hundreds of messages in, and ends as this run begins.
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "previous-worker", start - 900, [("read_file", {"path": "/work/p.py"})] * 3
             + [("kanban_create", {"parents": [task_id]})])
    _session(db, "this-worker", start + 8, [("kanban_show", {"task_id": task_id})])
    assert _derive(board, tmp_path, receipt_id)["session_id"] == "this-worker"


def test_a_later_session_that_names_this_task_as_a_parent_is_not_the_worker(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "next-worker", start + 900, [("kanban_show", {"task_id": task_id})])
    result = _derive(board, tmp_path, receipt_id)
    assert result["status"] == "skipped" and "no kanban session" in result["reason"]
    _session(db, "this-worker", start + 8, [("kanban_show", {"task_id": task_id})])
    assert _derive(board, tmp_path, receipt_id)["session_id"] == "this-worker"


def test_a_slow_worker_starting_after_two_minutes_is_still_found(board, tmp_path):
    receipt_id, task_id, _, profile, start = _accepted(board, tmp_path)
    db, _ = _state(tmp_path, profile)
    _session(db, "slow-worker", start + 180, [("kanban_show", {"task_id": task_id})])
    assert _derive(board, tmp_path, receipt_id)["session_id"] == "slow-worker"
