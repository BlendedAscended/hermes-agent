## 2026-10-30 06:47 (UTC) — Fix Luna deterministic gate path and baseline exit checks

**Changes:**
- Resolve the VFlow task tsconfig to an absolute path and expect the observed unchanged full typecheck diagnostic to exit 1.
- Updated scripts/ci/finalize_luna_continuity_goal.py; no runtime behavior or production configuration changed.

## 2026-10-30 06:22 (UTC) — Keep continuity rendering inside the context module

**Changes:**
- Moved task context assembly into the existing capped renderer module and restored the thin Kanban DB delegate, preserving main's helpers while keeping its oversized kernel file below its previous line count.
- The context now renders active run, task input digest, and latest recovery checkpoint together.
- Key files: hermes_cli/kanban_db.py, hermes_cli/kanban_db_context.py, CHANGES.md.

## 2026-10-30 06:09 (UTC) — Isolate linked worktree bootstrap recovery probes

**Changes:**
- Extended the disposable bootstrap fixture to redirect interrupted update marker lookup away from shared linked-worktree Git metadata while preserving the home I/O guard.
- Prevents Kanban tests that import hermes_bootstrap from reading the operator's shared Hermes checkout metadata.
- Key files: tests/conftest.py, CHANGES.md. Test scope: focused bootstrap isolation failures.
- Local only; no production state changed.

## 2026-10-30 06:00 (UTC) — Port task continuity into evolved Kanban context

**Changes:**
- Manually integrated the task input digest and latest recovery checkpoint into the bounded context renderer already used by local main, retaining its helper module and existing worker context sections.
- Added the isolated bootstrap manifest fixture to the evolved recovery test file; task source and clean merge paths remain intact.
- Key files: hermes_cli/kanban_db.py, tests/agent/test_kanban_turn_recovery.py, CHANGES.md.
- Local only. No production database, gateway, provider, deployment or external message actions.

## 2026-10-30 05:58 (UTC) — Bind Luna gate to focused source and acceptance proof

**Changes:**
- Corrected the Jack Exec source pin and narrowed its runner to the documented lease and outbox suites; parse Node TAP counts with intervening suite metadata.
- Self test valid and invalid count evidence and local main integration status, record the full task scoped VFlow typecheck, and qualify its unchanged project typecheck diagnostic by source hash.
- Compare installed worker skills to their recorded profile hashes and allow live truth probes to finish without an arbitrary 90 second timeout.
- Updated `scripts/ci/finalize_luna_continuity_goal.py`; no runtime, provider, or production configuration changed.

## 2026-10-30 01:34 (UTC) — Check Hermes changed-code health across the full goal range

**Changes:**
- Run the changed-code health gate from the Hermes goal baseline through the current source commit so verifier-only commits cannot hide findings in earlier task packages.
- Updated `scripts/ci/finalize_luna_continuity_goal.py`; no runtime or production behavior changed.
- Verified the full goal range returns an empty findings list.

## 2026-10-30 01:34 (UTC) — Require tested Hermes main integration in Luna receipt

**Changes:**
- Bind task source paths to the goal baseline and require a verified local main integration record in the deterministic receipt.
- Updated `scripts/ci/finalize_luna_continuity_goal.py`; no runtime API or production configuration changed.
- The receipt remains incomplete until the narrow main port is tested and recorded.

## 2026-10-30 01:25 (UTC) — Add bounded runtime probes and source-bound continuity gate

**Changes:**
- Add bounded subprocess execution, source-hash and log-hash verification, and an empty changed-code health gate to the deterministic finalizer.
- Record read only launchd, process, cron, Hermes job, workflow, and gateway log evidence without reading process environments or persisting unrelated cron lines.
- Refactor receipt validation below the repository complexity threshold and replace the sweep regression test mutation ladder with data driven edits.
- Key files: scripts/ci/finalize_luna_continuity_goal.py, tests/skills/test_state_anchor_discriminator_sweep.py, tests/hermes_cli/test_kanban_runtime_policy.py.
- No schema migration, provider call, production mutation, gateway restart, deployment, or push.

## 2026-10-30 01:11 (UTC) — Add deterministic Luna continuity goal gate

**Changes:**
- Add a source and log hash validating gate for Hermes, Jack Exec, VFlow Ops Studio and AICT acceptance.
- Add a narrow runner allowlist entry for the disposable dispatcher proof artifact path.
- Preserve `auto_decompose: false`; no live provider call, production mutation, gateway restart, push or deployment occurred.

## 2026-10-29 23:20 (UTC) — Bind worker stop decisions to successful handoffs and exact run ownership

**Changes:**
- Extended existing guard edits with paired call/result acknowledgments, exact task and run matching, and read only checks against the dispatcher pinned board.
- Completed, handed off, expired and superseded workers stop without retained transcript acknowledgment; rejected or mismatched calls do not suppress recovery.
- Added real temporary board timeout, durable checkpoint, successor fencing, verified completion and review child promotion acceptance test. Existing timeout source edits preserved.
- Focused lifecycle verification: 83 passed, zero failed or skipped. Separate cap/protocol subset: 4 passed, 1 Linux-only test skipped on macOS.
- Broader recovery suite hits unchanged CLI bootstrap real-home manifest I/O; full checks retain timeout patch health and desktop archive cache failures. No live board or config mutation.

