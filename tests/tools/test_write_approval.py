"""Tests for the memory/skill write-approval gate (approval/write_approval.py)
and the shared slash-command handlers (hermes_cli/write_approval_commands.py).

Covers the boolean write_approval gate (off by default = write freely; on =
require approval) for both subsystems, the foreground-vs-background staging
split, pending store CRUD, and the list/approve/reject/diff/approval
subcommand dispatch.
"""

import json
import os
import tempfile
import shutil

import pytest

from approval import write_approval as wa
from hermes_cli import write_approval_commands as commands

@pytest.fixture
def hermes_home(monkeypatch):
    d = tempfile.mkdtemp(prefix="hermes_wa_test_")
    home = os.path.join(d, ".hermes")
    os.makedirs(home)
    monkeypatch.setenv("HERMES_HOME", home)
    yield home
    shutil.rmtree(d, ignore_errors=True)

def _set_approval(subsystem, enabled):
    import hermes_cli.config as cfg
    c = cfg.load_config()
    c.setdefault(subsystem, {})["write_approval"] = enabled
    cfg.save_config(c)

# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------

def test_list_pending_skips_non_dict_record(hermes_home):
    """A parseable-but-non-object pending file must be skipped, not crash the sort."""
    from approval import write_approval as wa
    item = wa.stage_write("memory", {"action": "add", "target": "user", "content": "ok"},
                          summary="ok", origin="foreground")
    bad_id = "bad00000" if item["id"] != "bad00000" else "bad00001"
    wa._pending_path("memory", bad_id).write_text('"not a record"', encoding="utf-8")
    records = wa.list_pending("memory")
    assert len(records) == 1 and records[0]["payload"]["content"] == "ok"
    assert wa.get_pending("memory", bad_id) is None

def test_normalize_enabled_coerces_values():
    from approval import write_approval as wa
    # Real bools pass through.
    assert wa._normalize_enabled(True) is True
    assert wa._normalize_enabled(False) is False
    # Truthy strings → True (incl. legacy 'approve').
    assert wa._normalize_enabled("on") is True
    assert wa._normalize_enabled("approve") is True
    assert wa._normalize_enabled("true") is True
    # Everything else → False (gate off is the safe default).
    assert wa._normalize_enabled("off") is False
    assert wa._normalize_enabled("garbage") is False
    assert wa._normalize_enabled(None) is False

# ---------------------------------------------------------------------------
# Memory gate
# ---------------------------------------------------------------------------

def test_memory_gate_off_allows_write(hermes_home):
    # Default (gate off) → write straight through, no staging.
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "user", "save me", store=store))
    assert r["success"] is True
    assert r["entry_count"] == 1
    assert wa.pending_count("memory") == 0

def test_cli_memory_approve_without_live_agent_uses_fresh_store(hermes_home, capsys):
    """#46783: ``/memory approve`` from a context with no live agent (e.g. the
    Desktop GUI) passed ``memory_store=None`` into the shared handler, which
    returned "memory store unavailable" and applied nothing. The CLI handler must
    fall back to a freshly loaded on-disk store, like the gateway path does."""
    import json
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    from hermes_cli.cli_commands_mixin import CLICommandsMixin

    _set_approval("memory", True)
    staging = MemoryStore(); staging.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "remember the launch date", store=staging))
    assert r.get("pending_id"), r
    assert wa.pending_count("memory") == 1

    # Bare CLI handler with no live agent → store resolves to None pre-fix.
    handler = CLICommandsMixin.__new__(CLICommandsMixin)
    handler.agent = None
    handler._handle_memory_command("/memory approve all")

    out = capsys.readouterr().out
    assert "memory store unavailable" not in out, out
    assert "Approved 1" in out, out
    assert wa.pending_count("memory") == 0
    # The approved write landed in a freshly loaded on-disk store (MEMORY.md).
    reloaded = MemoryStore(); reloaded.load_from_disk()
    assert any("remember the launch date" in e for e in reloaded.memory_entries)

def test_load_on_disk_store_honors_configured_limits_and_permissions(hermes_home, monkeypatch):
    """Fresh approval stores must match the live agent's limits and target gates."""
    from tools.memory_tool import MemoryStore, load_on_disk_store

    # Config override path: helper picks up configured limits and store flags.
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {
            "memory": {
                "memory_char_limit": 999,
                "user_char_limit": 444,
                "memory_enabled": False,
                "user_profile_enabled": True,
            }
        },
    )
    store = load_on_disk_store()
    assert store.memory_char_limit == 999
    assert store.user_char_limit == 444
    assert store.memory_enabled is False
    assert store.user_profile_enabled is True

    # Failure path: config raises → defaults, never blows up.
    def _boom():
        raise RuntimeError("no config")

    monkeypatch.setattr("hermes_cli.config.load_config", _boom)
    fallback = load_on_disk_store()
    defaults = MemoryStore()
    assert fallback.memory_char_limit == defaults.memory_char_limit
    assert fallback.user_char_limit == defaults.user_char_limit
    assert fallback.memory_enabled is True
    assert fallback.user_profile_enabled is True

# ---------------------------------------------------------------------------
# Shared command handler
# ---------------------------------------------------------------------------

def test_handle_approve_all(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    wa.stage_write("memory", {"action": "add", "target": "user", "content": "a"},
                   summary="a", origin="foreground")
    wa.stage_write("memory", {"action": "add", "target": "user", "content": "b"},
                   summary="b", origin="foreground")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Approved 2" in out
    assert wa.pending_count("memory") == 0
    assert len(store.user_entries) == 2

def test_handle_approve_surfaces_overwritten_entry(hermes_home):
    """#117952: on the /memory approve surface a partial-entry replace must show the
    approver the FULL entry it overwrote — the store's replaced_entries field used to be
    dropped by _apply_one, so the incident path stayed silent."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    entry = "RULE A: gate merges. RULE B: ci per HEAD. RULE C: never squash."
    store.add("memory", entry)
    wa.stage_write("memory", {"action": "batch", "target": "memory", "operations": [
        {"action": "replace", "old_text": "RULE B: ci per HEAD.", "content": "RULE B: CI is per-head.",
         "matched_entry": entry}]},
        summary="batch", origin="background_review")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Approved 1" in out and entry in out
    assert store.memory_entries == ["RULE B: CI is per-head."]


def test_handle_approve_lists_a_patch_as_the_entry_before_the_edit(hermes_home):
    """An approved patch keeps the rest of its entry; the approve output called it an
    overwrite and told the user to re-add text they had deliberately changed."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import MemoryStore
    from approval import write_approval as wa
    store = MemoryStore(); store.load_from_disk()
    entry = "RULE A: gate merges. RULE B: ci per HEAD. RULE C: never squash."
    store.add("memory", entry)
    wa.stage_write("memory", {"action": "batch", "target": "memory", "operations": [
        {"action": "patch", "old_text": "ci per HEAD", "content": "CI is per-head", "matched_entry": entry}]},
        summary="batch", origin="background_review")
    out = handle_pending_subcommand(wa.MEMORY, ["approve", "all"], memory_store=store)
    assert "Patched entry (as it was before the edit):" in out and entry in out
    assert "Overwrote" not in out
    assert store.memory_entries == ["RULE A: gate merges. RULE B: CI is per-head. RULE C: never squash."]


_KEPT = "Repo lives in ~/src/app; tests via make test"
_REVIEWED = "Staging DB: pg-staging-2 (old cluster, retiring)"


def _review_stages_remove(shape):
    """Seed memory, then stage a remove the way the unattended background review does."""
    from tools.memory_tool import MemoryStore, memory_tool
    from tools.skill_provenance import (reset_current_write_origin, reset_review_attended,
                                        set_current_write_origin, set_review_attended)
    store = MemoryStore(); store.load_from_disk()
    for entry in (_KEPT, _REVIEWED):
        assert store.add("memory", entry)["success"]
    op = {"action": "remove", "old_text": "Staging DB"}
    kwargs = op if shape == "single" else {"operations": [op, {"action": "add", "content": "Deploys via make ship"}]}
    origin, attended = set_current_write_origin("background_review"), set_review_attended(False)
    try:
        staged = json.loads(memory_tool(target="memory", store=store, **kwargs))
    finally:
        reset_review_attended(attended)
        reset_current_write_origin(origin)
    assert staged["staged"] is True, staged
    return store, staged["pending_id"]


@pytest.mark.parametrize("shape", ["single", "batch"])
def test_approve_refuses_staged_remove_whose_entry_changed(hermes_home, shape):
    """Approval re-ran the staged old_text search against the file as it is THEN, so it
    deleted the newer entry the live agent had written in place, which the approver never saw."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store, memory_tool
    from approval import write_approval as wa
    store, pid = _review_stages_remove(shape)
    newer = "Staging DB: pg-staging-3 (migrated 2026-09-20, creds in vault 'stg')"
    assert json.loads(memory_tool(action="patch", old_text=_REVIEWED, content=newer, store=store))["success"]

    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())

    assert load_on_disk_store().memory_entries == [_KEPT, newer], out
    assert "changed since it was staged" in out
    assert wa.get_pending(wa.MEMORY, pid) is not None
    # The pending list shows the whole entry the write targets, not just its search string.
    assert _REVIEWED in handle_pending_subcommand(wa.MEMORY, ["pending"])


@pytest.mark.parametrize("shape", ["single", "batch"])
def test_approve_names_the_entry_a_remove_deleted(hermes_home, shape):
    """Approve listed what a replace overwrote but was silent about what a remove deleted."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    from approval import write_approval as wa
    _store, pid = _review_stages_remove(shape)
    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())
    assert _REVIEWED not in load_on_disk_store().memory_entries, out
    assert _REVIEWED in out


def test_approve_refuses_unpinned_legacy_remove(hermes_home):
    """A record staged before removes were pinned to their full entry has no verifiable target,
    so approve refuses it (keeping the record) instead of replaying its old_text search."""
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools.memory_tool import load_on_disk_store
    from approval import write_approval as wa
    _store, pid = _review_stages_remove("single")
    path = wa._pending_path(wa.MEMORY, pid)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"].pop("matched_entry", None)
    path.write_text(json.dumps(record), encoding="utf-8")
    assert "unpinned legacy target" in handle_pending_subcommand(wa.MEMORY, ["pending"])

    out = handle_pending_subcommand(wa.MEMORY, ["approve", pid], memory_store=load_on_disk_store())

    assert "Approved 0" in out and "predates entry pinning" in out, out
    assert _REVIEWED in load_on_disk_store().memory_entries
    assert wa.get_pending(wa.MEMORY, pid) is not None

def test_handle_approval_on(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    captured = {}
    out = handle_pending_subcommand(
        wa.MEMORY, ["approval", "on"],
        set_mode_fn=lambda enabled: captured.update(enabled=enabled),
    )
    assert captured["enabled"] is True
    assert "on" in out

def test_handle_approval_off(hermes_home):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from approval import write_approval as wa
    captured = {}
    out = handle_pending_subcommand(
        wa.SKILLS, ["approval", "off"],
        set_mode_fn=lambda enabled: captured.update(enabled=enabled),
    )
    assert captured["enabled"] is False
    assert "off" in out

# ---------------------------------------------------------------------------
# Inline (interactive CLI) approval path — regression for the bug where the
# per-thread approval callback was never passed to prompt_dangerous_approval,
# so every gated foreground memory write was silently denied.
# ---------------------------------------------------------------------------

@pytest.fixture
def approval_callback_cleanup():
    yield
    from tools.terminal_tool import set_approval_callback
    set_approval_callback(None)

def test_memory_inline_approve_writes(hermes_home, approval_callback_cleanup):
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa
    _set_approval("memory", True)

    calls = []
    def approve_cb(command, description, **kw):
        calls.append((command, description))
        return "once"
    set_approval_callback(approve_cb)

    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "approved fact", store=store))
    assert r["success"] is True
    assert r.get("staged") is None  # real write, not staged
    assert store.memory_entries == ["approved fact"]
    assert wa.pending_count("memory") == 0
    # The registered callback must actually be invoked (not the input() path).
    assert len(calls) == 1
    assert "approved fact" in calls[0][0]

def test_memory_inline_deny_blocks(hermes_home, approval_callback_cleanup):
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa
    _set_approval("memory", True)
    set_approval_callback(lambda command, description, **kw: "deny")

    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "denied fact", store=store))
    assert r["success"] is False
    assert "denied" in r["error"].lower()
    assert store.memory_entries == []
    assert wa.pending_count("memory") == 0  # denied, not staged


@pytest.mark.parametrize("context", ["single_query", "cron", "webhook"])
def test_headless_memory_write_stages_without_inline_prompt(
    hermes_home, approval_callback_cleanup, monkeypatch, context
):
    """`hermes chat -q`, cron and unattended platforms can register the CLI callback but have no human to answer
    it: the write stages at once instead of waiting the approval timeout."""
    from tools.memory_tool import memory_tool, MemoryStore
    from tools.terminal_tool import set_approval_callback
    from approval import write_approval as wa

    _set_approval("memory", True)
    monkeypatch.setenv(*{"single_query": ("HERMES_SINGLE_QUERY_SESSION", "1"), "cron": ("HERMES_CRON_SESSION", "1"),
                         "webhook": ("HERMES_SESSION_PLATFORM", "webhook")}[context])

    calls = []

    def approve_if_prompted(*args, **kwargs):
        calls.append((args, kwargs))
        return "once"

    set_approval_callback(approve_if_prompted)
    store = MemoryStore()
    store.load_from_disk()

    r = json.loads(memory_tool("add", "memory", "headless fact", store=store))

    assert calls == []
    assert r["success"] is True
    assert r["staged"] is True
    assert store.memory_entries == []
    assert wa.pending_count("memory") == 1


def test_memory_invalid_params_rejected_before_staging(hermes_home):
    # Param validation must run BEFORE the gate so a broken write is rejected
    # immediately instead of staged and failing at approve time.
    from tools.memory_tool import memory_tool, MemoryStore
    from approval import write_approval as wa
    _set_approval("memory", True)
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", None, store=store))
    assert r["success"] is False
    assert wa.pending_count("memory") == 0


# ---------------------------------------------------------------------------
# Staged-write review hint is surface-aware (#98330)
# ---------------------------------------------------------------------------

def _stage_one_memory_write():
    from tools.memory_tool import memory_tool, MemoryStore
    store = MemoryStore(); store.load_from_disk()
    r = json.loads(memory_tool("add", "memory", "surface hint fact", store=store))
    assert r.get("staged") is True, r
    return r


def test_staged_hint_names_the_review_command_on_slash_surfaces(hermes_home):
    from approval import write_approval as wa
    _set_approval("memory", True)
    r = _stage_one_memory_write()
    # No headless markers bound (plain foreground turn) → the slash hint stands.
    assert "/memory pending" in r["message"], r["message"]
    assert wa.pending_count("memory") == 1


def test_staged_hint_names_the_pending_dir_on_headless_surfaces(hermes_home, monkeypatch):
    from approval import write_approval as wa
    _set_approval("memory", True)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    assert "pending records live in" in r["message"]
    assert os.path.join(hermes_home, "pending", wa.MEMORY) in r["message"]
    monkeypatch.delenv("HERMES_CRON_SESSION")

    monkeypatch.setenv("HERMES_KANBAN_TASK", "task-7")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    monkeypatch.delenv("HERMES_KANBAN_TASK")

    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")
    r = _stage_one_memory_write()
    assert "review with /memory pending" not in r["message"], r["message"]
    assert "pending records live in" in r["message"]
    monkeypatch.delenv("HERMES_SESSION_PLATFORM")
    assert wa.pending_count("memory") == 3


def test_staged_hint_keeps_command_for_chat_gateway_platform(hermes_home, monkeypatch):
    _set_approval("memory", True)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    r = _stage_one_memory_write()
    assert "/memory pending" in r["message"], r["message"]


# ---------------------------------------------------------------------------
# Skills gate + curator ledger verdicts (ADR-296 D5)
# ---------------------------------------------------------------------------

def _isolate_skills_env(hermes_home, monkeypatch):
    from pathlib import Path
    from agent import skill_utils
    from tools import skill_ledger, skill_usage

    home = Path(hermes_home)
    skills_dir = home / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(skill_ledger, "get_hermes_home", lambda: home)
    monkeypatch.setattr(skill_usage, "get_hermes_home", lambda: home)
    monkeypatch.setattr("tools.skills_tool.SKILLS_DIR", skills_dir)
    monkeypatch.setattr(skill_utils, "get_all_skills_dirs", lambda: [skills_dir])
    return home, skills_dir


def test_skill_write_gate_records_staged_rejected_and_approved_verdicts(hermes_home, monkeypatch):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import skill_ledger
    from tools.skill_manager_guards import mark_background_review_skill_read
    from tools.skill_manager_tool import skill_manage
    from tools.skill_provenance import (
        BACKGROUND_REVIEW,
        reset_current_write_origin,
        set_current_write_origin,
    )

    _, skills_dir = _isolate_skills_env(hermes_home, monkeypatch)

    # Seed one skill with write_approval off
    _set_approval("skills", False)
    skill_md_text = "---\nname: target-skill\ndescription: Use when testing curator gate. Safe.\n---\n\nOriginal body.\n"
    token = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        created = json.loads(skill_manage(action="create", name="target-skill", content=skill_md_text))
        assert created["success"] is True
    finally:
        reset_current_write_origin(token)

    _set_approval("skills", True)
    skill_md = skills_dir / "target-skill" / "SKILL.md"

    # Unapproved curator patch stays a proposal on disk and records proposal_staged
    token = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        mark_background_review_skill_read(skill_md)
        staged1 = json.loads(skill_manage(
            action="patch",
            name="target-skill",
            old_string="Original body.",
            new_string="Rejected body.",
        ))
    finally:
        reset_current_write_origin(token)

    assert staged1["staged"] is True
    assert staged1["proposal_staged"] is True
    assert "Original body." in skill_md.read_text(encoding="utf-8")

    # Rejecting records rejected verdict without touching disk
    reject_out = handle_pending_subcommand("skills", ["reject", staged1["pending_id"]])
    assert "Rejected" in reject_out
    assert "Original body." in skill_md.read_text(encoding="utf-8")

    # Stage a second proposal and approve it -> applies mutation + records approved verdict
    token = set_current_write_origin(BACKGROUND_REVIEW)
    try:
        mark_background_review_skill_read(skill_md)
        staged2 = json.loads(skill_manage(
            action="patch",
            name="target-skill",
            old_string="Original body.",
            new_string="Approved body.",
        ))
    finally:
        reset_current_write_origin(token)

    approve_out = handle_pending_subcommand("skills", ["approve", staged2["pending_id"]])
    assert "Approved 1 skills write(s)." in approve_out
    assert "Approved body." in skill_md.read_text(encoding="utf-8")

    rows = skill_ledger.list_entries("target-skill")
    verdicts = [(r["action"], r["evidence"].get("verdict"), r["evidence"].get("pending_id")) for r in rows]
    assert ("patch", "approved", staged2["pending_id"]) in verdicts
    assert ("rejected", "rejected", staged1["pending_id"]) in verdicts
    assert ("proposal", "proposal_staged", staged1["pending_id"]) in verdicts
    assert ("proposal", "proposal_staged", staged2["pending_id"]) in verdicts

    # Verdict-only entries cannot be passed to rollback_entry
    prop_row = next(r for r in rows if r["action"] == "proposal" and r["evidence"].get("pending_id") == staged1["pending_id"])
    ok_rb, msg_rb = skill_ledger.rollback_entry(prop_row["id"])
    assert ok_rb is False and "gate verdict" in msg_rb


def test_curator_automatic_archive_stages_proposal_when_write_approval_enabled(hermes_home, monkeypatch):
    from datetime import datetime, timedelta, UTC
    from agent import curator
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import skill_ledger, skill_usage
    from approval import write_approval as wa

    _, skills_dir = _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", True)

    old_skill = skills_dir / "stale-curator-skill"
    old_skill.mkdir(parents=True)
    (old_skill / "SKILL.md").write_text("---\nname: stale-curator-skill\ndescription: x\n---\n", encoding="utf-8")
    old_ts = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    usage_data = skill_usage.load_usage()
    rec = skill_usage._empty_record()
    rec["created_by"] = "agent"
    rec["created_at"] = old_ts
    rec["last_used_at"] = old_ts
    rec["last_activity_at"] = old_ts
    rec["use_count"] = 1
    usage_data["stale-curator-skill"] = rec
    skill_usage.save_usage(usage_data)

    monkeypatch.setattr(curator, "_cron_referenced_skills", set)
    counts1 = curator.apply_automatic_transitions()
    assert counts1["archived"] == 0
    assert old_skill.exists()  # stayed a proposal on disk

    # Repeated tick deduplicates pending archive proposal
    counts2 = curator.apply_automatic_transitions()
    assert counts2["archived"] == 0
    pending = [r for r in wa.list_pending(wa.SKILLS) if (r.get("payload") or {}).get("name") == "stale-curator-skill"]
    assert len(pending) == 1
    pending_id = pending[0]["id"]

    # Approve via /skills approve -> archives as curator and records approved verdict
    out = handle_pending_subcommand("skills", ["approve", pending_id])
    assert "Approved 1 skills write(s)." in out
    assert not old_skill.exists()
    assert (skills_dir / ".archive" / "stale-curator-skill").is_dir()

    rows = skill_ledger.list_entries("stale-curator-skill")
    assert any(r["action"] == "proposal" and r["actor"] == "curator" and r["evidence"].get("verdict") == "proposal_staged" and r["evidence"].get("pending_id") == pending_id for r in rows)
    assert any(r["action"] == "archive" and r["actor"] == "curator" and r["evidence"].get("verdict") == "approved" and r["evidence"].get("pending_id") == pending_id for r in rows)


def test_batch_skill_write_gate_stages_and_records_verdicts(hermes_home, monkeypatch):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import skill_ledger
    from tools.skill_manager_tool import skill_manage

    _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", True)

    res = json.loads(skill_manage(
        action="batch",
        name="batched-skill",
        operations=[
            {"action": "create", "name": "batched-skill", "content": "---\nname: batched-skill\ndescription: Use when batching. Test.\n---\n\nBody.\n"},
            {"action": "write_file", "name": "batched-skill", "file_path": "references/note.md", "file_content": "ref"},
        ],
    ))
    assert res["staged"] is True
    pending_id = res["pending_id"]
    out = handle_pending_subcommand("skills", ["reject", pending_id])
    assert "Rejected" in out

    rows = skill_ledger.list_entries("batched-skill")
    assert any(r["action"] == "proposal" and r["evidence"].get("verdict") == "proposal_staged" and r["evidence"].get("pending_id") == pending_id for r in rows)
    assert any(r["action"] == "rejected" and r["evidence"].get("verdict") == "rejected" and r["evidence"].get("pending_id") == pending_id for r in rows)


def test_staging_persistence_failure_does_not_claim_success_or_record_verdict(hermes_home, monkeypatch):
    from agent import curator
    from tools import skill_ledger, skill_usage
    from tools.skill_manager_tool import skill_manage
    from approval import write_approval as wa

    _, skills_dir = _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", True)

    stale = skills_dir / "stale-unpersisted"
    stale.mkdir(parents=True)
    (stale / "SKILL.md").write_text("---\nname: stale-unpersisted\ndescription: x\n---\n", encoding="utf-8")

    monkeypatch.setattr(wa, "atomic_json_write", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    res = json.loads(skill_manage(
        action="create",
        name="unpersisted-skill",
        content="---\nname: unpersisted-skill\ndescription: Use when testing fail.\n---\nBody.\n",
    ))
    assert res["success"] is False
    assert skill_ledger.list_entries("unpersisted-skill") == []

    # Curator archival staging persistence failure also leaves ledger clean and never archives
    assert curator._archive_as_curator(skill_usage, "stale-unpersisted") is False
    assert stale.exists()
    assert skill_ledger.list_entries("stale-unpersisted") == []


def test_batch_approval_rollback_leaves_no_misleading_approved_rows(hermes_home, monkeypatch):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import skill_ledger, skill_manager_tool
    from tools.skill_manager_tool import skill_manage
    from approval import write_approval as wa

    _, skills_dir = _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", True)

    # Op 0 creates 'good-batch-skill'; Op 1 tries to patch nonexistent 'missing-skill' -> fails & rolls back
    res = json.loads(skill_manage(
        action="batch",
        name="good-batch-skill",
        operations=[
            {"action": "create", "name": "good-batch-skill", "content": "---\nname: good-batch-skill\ndescription: Use when batching. Good.\n---\nBody.\n"},
            {"action": "patch", "name": "missing-skill", "old_string": "a", "new_string": "b"},
        ],
    ))
    assert res["staged"] is True
    pending_id = res["pending_id"]

    out_fail = handle_pending_subcommand("skills", ["approve", pending_id])
    assert "Approved 0 skills write(s)." in out_fail and "Failed:" in out_fail
    assert not (skills_dir / "good-batch-skill").exists()
    assert wa.get_pending(wa.SKILLS, pending_id) is not None
    # Only the initial proposal row exists; NO phantom 'approved' mutation leaked on rollback
    good_rows = skill_ledger.list_entries("good-batch-skill")
    assert all(r["action"] == "proposal" for r in good_rows)
    assert skill_manager_tool._skill_gate_bypass.get() is False
    assert skill_ledger._verdict_override.get() is None

    # Clean succeeding batch records 'approved' verdict + pending_id after full commit
    res_ok = json.loads(skill_manage(
        action="batch",
        name="clean-batch-skill",
        operations=[
            {"action": "create", "name": "clean-batch-skill", "content": "---\nname: clean-batch-skill\ndescription: Use when batching. Clean.\n---\nBody.\n"},
            {"action": "write_file", "name": "clean-batch-skill", "file_path": "references/a.md", "file_content": "alpha"},
        ],
    ))
    ok_id = res_ok["pending_id"]
    out_ok = handle_pending_subcommand("skills", ["approve", ok_id])
    assert "Approved 1 skills write(s)." in out_ok
    clean_rows = skill_ledger.list_entries("clean-batch-skill")
    create_row = next(r for r in clean_rows if r["action"] == "create")
    wf_row = next(r for r in clean_rows if r["action"] == "write_file")
    assert create_row["evidence"].get("verdict") == "approved" and create_row["evidence"].get("pending_id") == ok_id
    assert wf_row["evidence"].get("verdict") == "approved" and wf_row["evidence"].get("pending_id") == ok_id
    # Snapshot fidelity: each op records its own exact post-op state, not later batch ops' files
    assert [f["path"].endswith("SKILL.md") for f in create_row["after"]] == [True]
    assert [f["path"].endswith("references/a.md") for f in wf_row["after"]] == [True]
    assert skill_ledger._verdict_override.get() is None


def test_delayed_curator_archive_refuses_newly_protected_skill(hermes_home, monkeypatch):
    from datetime import datetime, timedelta, UTC
    from agent import curator
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    from tools import skill_usage
    from approval import write_approval as wa

    _, skills_dir = _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", True)

    old_skill = skills_dir / "later-pinned-skill"
    old_skill.mkdir(parents=True)
    (old_skill / "SKILL.md").write_text("---\nname: later-pinned-skill\ndescription: x\n---\n", encoding="utf-8")
    old_ts = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    usage_data = skill_usage.load_usage()
    rec = skill_usage._empty_record()
    rec.update(created_by="agent", created_at=old_ts, last_used_at=old_ts, last_activity_at=old_ts, use_count=1)
    usage_data["later-pinned-skill"] = rec
    skill_usage.save_usage(usage_data)

    monkeypatch.setattr(curator, "_cron_referenced_skills", set)
    curator.apply_automatic_transitions()
    pid = next(r["id"] for r in wa.list_pending(wa.SKILLS) if (r.get("payload") or {}).get("name") == "later-pinned-skill")

    # Skill becomes pinned BEFORE human approves -> approval replay must refuse
    skill_usage.set_pinned("later-pinned-skill", True)
    out = handle_pending_subcommand("skills", ["approve", pid])
    assert "Approved 0 skills write(s)." in out and "pinned" in out
    assert old_skill.exists()


def test_unapproved_direct_write_records_applied_verdict_and_resets_contextvars(hermes_home, monkeypatch):
    from tools import skill_ledger, skill_manager_tool
    from tools.skill_manager_tool import skill_manage

    _isolate_skills_env(hermes_home, monkeypatch)
    _set_approval("skills", False)

    res = json.loads(skill_manage(
        action="create",
        name="direct-skill",
        content="---\nname: direct-skill\ndescription: Use directly. Test.\n---\nBody.\n",
    ))
    assert res["success"] is True
    rows = skill_ledger.list_entries("direct-skill")
    assert len(rows) == 1
    assert rows[0]["evidence"]["verdict"] == "applied"
    assert "pending_id" not in rows[0]["evidence"]
    assert skill_ledger._verdict_override.get() is None
    assert skill_manager_tool._skill_gate_bypass.get() is False


@pytest.mark.parametrize("kind", ["skills", "memory"])
@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_pending_command_requires_exact_staged_id(hermes_home, monkeypatch, kind, verb):
    applied = []

    def apply_one(subsystem, record, store):
        applied.append(record)
        return True, "", {}

    monkeypatch.setattr(commands, "_apply_one", apply_one)
    item = wa.stage_write(kind, {}, summary="marker", origin="foreground")
    pid = item["id"]
    reply = commands.handle_pending_subcommand(kind, [verb, "./" + pid])
    assert reply and reply.startswith("No pending")
    assert wa.get_pending(kind, pid) == item
    assert not applied

    reply = commands.handle_pending_subcommand(kind, [verb, pid])
    assert reply and reply.startswith("Approved 1" if verb == "approve" else "Rejected pending")
    assert applied == ([item] if verb == "approve" else [])
    assert wa.get_pending(kind, pid) is None


@pytest.mark.parametrize("kind", ["skills", "memory"])
@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_pending_record_must_match_filename(hermes_home, kind, verb):
    item = wa.stage_write(kind, {}, summary="marker", origin="foreground")
    path = wa._pending_path(kind, item["id"])
    other = "00000000" if item["id"] != "00000000" else "11111111"
    copy = path.with_name(f"{other}.json")
    copy.write_bytes(path.read_bytes())
    reply = commands.handle_pending_subcommand(kind, [verb, other])
    assert reply and reply.startswith("No pending")
    assert copy.exists() and path.exists()
    assert wa.list_pending(kind) == [item]
    path.unlink()
    reply = commands.handle_pending_subcommand(kind, ["pending"])
    assert reply and reply.startswith("No pending")


@pytest.mark.parametrize("key", ["", "1234567", "123456789", "ABCDEF12", "abcdef1g", "abcdef12\n"])
def test_pending_path_requires_eight_lowercase_hex_digits(hermes_home, key):
    with pytest.raises(ValueError):
        wa._pending_path(wa.MEMORY, key)