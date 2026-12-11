## 2026-12-11 05:13 (UTC) — Reject DEL control characters in URL references

**Changes:**
- Extended URL reference sanitization to reject ASCII DEL (0x7f), which was not covered by the C0 control check.
- Added a regression case for a DEL character in a path. No external behavior changes for valid URLs.

## 2026-12-11 05:06 (UTC) — Reject malformed spaced URLs in relevance observations

**Changes:**
- Reject URL references containing whitespace or control characters before parsing, preventing malformed hostnames from being stored as relevant links.
- Add a regression for a hostname containing a space; the canonical relevance suite passes 22/22 and pinned Ruff passes.

## 2026-12-11 05:04 (UTC) — Reject worker symlink aliases of approved roots

**Changes:**
- Reject noncanonical worker supplied repository paths before the approved root return path, closing the symlink alias bypass.
- Add a regression proving a worker alias of an approved repository produces no observation; Hermes focused suites pass 43/43 and pinned Ruff passes.

## 2026-12-11 04:58 (UTC) — Close three D18 anchor gaps in RSI evidence

**Changes:**
- Require canonical non-symlink paths for operator-approved repo roots, not only worker supplied paths.
- Match task sessions across the full run interval instead of an arbitrary 120 second spawn cap, excluding sessions that start after a known run end; drop schemeless URL references instead of emitting malformed output.
- Add regression coverage for approved-root symlinks, slow worker starts, and schemeless URLs. Hermes focused suites pass 42/42 and pinned Ruff passes.

## 2026-12-11 04:36 (UTC) — Close D18 v3 audit edge cases

**Changes:**
- Require canonical paths for registered worktrees, match session task IDs in structured tool arguments, and preserve brackets for IPvFuture URL hosts.
- Added regression coverage for symlink aliases, task ID prefix collisions, and IPvFuture authorities.
- Hermes focused tests passed 40/40 and targeted Ruff passed. No schema or migration changes.

## 2026-12-11 04:19 (UTC) — Close D18 repository and URL anchor gaps

**Changes:**
- Require approved roots or Git registered worktrees for outcome probing, and preserve URL ports and paths exactly during credential stripping.
- Updated the Kanban continuity and relevance helpers with regression tests for unregistered `.git` pointers, port 0, and trailing slash preservation.
- No schema or runtime migration. Scoped Hermes tests passed 37/37; targeted Ruff and `git diff --check` passed.

## 2026-12-11 04:04 (UTC) — Decode Git probe output as UTF 8

**Changes:**
- Make the Kanban Git probe decode process output as UTF 8 with replacement for invalid bytes.
- Preserve the probe's existing timeout and fail closed behavior on nonzero exits.

## 2026-12-11 03:59 (UTC) — Harden Kanban outcome and relevance matching

**Changes:**
- Resolve approved Git common directories through Git itself and reject worker paths that are not repository roots, including nested directories.
- Match relevance sessions from the exact run claim time so prior worker sessions cannot enter through a clock skew allowance.
- Add regressions for symlinked Git metadata, nested repository paths, and a prior session one second before the claim.
- No schema or public interface changes.

## 2026-12-10 12:29 (UTC) — Kanban outcome observations, receipt v2 and trace derived relevance (W0a, W0b)

**Changes:**
- `hermes_cli/kanban_task_continuity.py`: new append only `task_outcome_observations` table (triggers block UPDATE, DELETE and INSERT OR REPLACE), receipt version 2 requiring `worker_session_id` (version 1 stays valid and replays byte for byte), `record_observation`, `observations`, and `probe_outcome`, which records merged, not merged, reverted and reopened deterministically. Probes fail closed: a commit is probed only when its repo is, or is a linked worktree of, a repository passed in `allowed_repo_roots`, matched by git common directory.
- `hermes_cli/kanban_relevance.py` (new): `derive_relevance` reads the worker's own session trace from the run's profile `state.db` (opened read only) and records which paths and URLs were carried forward. The worker session is found as the kanban session that began right after the claim and names the task id in its tool calls. Stored URLs keep scheme, host and path only. The priorzap-phi board is refused.
- `tests/hermes_cli/test_kanban_outcome_observations.py` (17 tests), `tests/hermes_cli/test_kanban_relevance.py` (15 tests).
- Not breaking: the observation schema is created on the write path only, because `ensure_schema` also runs on read only connections. Nothing calls the new code yet.
- Kanban suite fails the same 90 tests as the untouched fork tip. W0a was reviewed by DeepSeek Flash; the approval check fix and all of W0b were reviewed by Claude only, so G14 is not satisfied for them.

## 2026-12-06 15:30 (UTC) — Gateway startup MCP discovery runs under the discovery GIL budget

**Changes:**
- `gateway/run.py`: `_discover_gateway_mcp_tools` now wraps its single-profile and
  per-served-profile discovery in `hermes_cli.mcp_startup._discovery_gil_budget()`, matching
  the background/desktop entry points. Without it, the bursty CPU of `discover_mcp_tools`
  (mcp/pydantic imports, schema parsing, tool registration) rode the GIL convoy at the default
  5 ms switch interval and starved the gateway's event-loop thread — the owner could not answer
  kanban admissions while a discovery run was in flight (owner-lock deadlock class, card
  t_17190f44).
- `tests/gateway/test_gateway_mcp_discovery_gil_budget.py`: asserts discovery runs at the
  lowered switch interval and restores it.
- `tests/tools/test_mcp_cross_profile_identical_config_sharing.py`: xfail reproduction of a
  separate, design-owned defect — identical stdio configs never share across profiles because
  `_build_safe_env` pins a per-profile `HERMES_HOME` into the identity digest.

**Verification:** direct execution — before: interval 0.005 during discovery; after: 0.0005,
restored to 0.005.

## 2026-12-04 02:54 (UTC) — Delegated child agents end at the fleet floor and report the model that answered (ADR-309 D6.2)

**Changes:**
- `hermes_cli/fallback_config.py`: shared `DEFAULT_FLEET_FLOOR`, `fleet_floor()`, `with_fleet_floor()`; `fallback_floor` in the route owner's section (true/absent = default, mapping = that route, false = off).
- `tools/delegate_tool_config.py`: children get the floor; a pin still never borrows the parent chain (#80450); `fallback_providers: []` still disables everything.
- `tools/delegate_tool_child_run.py`: a child whose fallback fired reports `fallback {requested_model, used_model, used_provider}`.
- `agent/review_engine.py`: pinned /review defaults to `fallback_floor: false` (verifier integrity, G14); `auxiliary.review.fallback_floor: true` opts in.
- `cron/scheduler.py`: uses the shared helper, behavior unchanged.
- Behavior change: profiles that pin delegation to openai-codex/gpt-6-luna now finish children on deepseek-flash when Codex is limited, instead of failing.

## 2026-12-04 02:16 (UTC) — hermes cron edit can set, clear or opt out of a job's own fallback chain (ADR-309 D6.3)

**Changes:**
- `hermes_cli/subcommands/cron.py`, `hermes_cli/cron.py`: `cron edit --fallback PROVIDER:MODEL` (repeatable), `--no-fallback` (stores [], no floor), `--clear-fallback` (inherit the default); the job view prints the chain.
- `tools/cronjob_tools.py`: cronjob() accepts a validated `fallback_providers`; user owned like the model pin (not in the agent schema, not forwarded by the agent handler).
- `cron/job_args.py`: the formatted job shows `fallback_providers`, including an opt out.
- Tests: 113 passed in the three touched test files, mutation checked. tests/cron plus cron CLI and tool files: 41 failures, all present on base 162ff6a.

## 2026-12-04 01:36 (UTC) — Cron jobs honor their own fallback chain and end at the deepseek-flash floor (ADR-309 D6.3)

**Changes:**
- `cron/scheduler.py`: `_job_fallback_chain` reads the job's `fallback_providers` and appends the floor (`deepseek-flash@deepseek`) to every chain, pinned or not; pinned jobs still never borrow the global chain (#100437). `cron.fallback_floor` swaps or disables the floor; `fallback_providers: []` opts a job out (zone local PHI routes).
- `cron/scheduler_preflight.py`, `tools/delegate_tool_config.py`: docstrings follow the new rule. The missing key preflight is skipped when the floor can rescue a run.
- Tests: `tests/cron/test_cron_pinned_job_fallback.py` rewritten (31 passed, mutation checked); preflight tests that assume no chain set `cron.fallback_floor: false`. `tests/cron`: 32 failures, all present on base 014328d.
- Behavior change: pinned cron jobs that failed on a lane 429 or outage now finish on the floor. Not live until the fleet pin moves past 508af7d.

## 2026-12-03 00:28 (UTC): Record curator write gate verdicts in skill ledger and gate automatic archival (t_a74239e5)

**Changes:**
- Updated `tools/skill_manager_tool.py`, `tools/skill_manager_batch.py`, `tools/skill_ledger.py`, `hermes_cli/write_approval_commands.py`, `hermes_cli/curator.py`, and `agent/curator.py` for ADR-296 D5 Option B (`skills.write_approval: true`): staged `skill_manage` writes and `apply_automatic_transitions()` stale archival verify pending-record persistence on disk before recording `proposal_staged` verdicts, buffer batch mutations so rolled-back batches never leak `approved` ledger entries, re-check pin/cron/lock protections on delayed `archive_curator` replay, and record verdicts (`proposal_staged`, `rejected`, `approved`, `applied`) across every write path (`rollback_entry` safely refuses verdict-only entries).
- Added regression tests in `tests/tools/test_write_approval.py` (`158 passed` across `test_write_approval.py`, `test_skill_ledger.py`, `test_background_review_memory_scope.py`, `test_skill_manager*.py`, and `test_curator_rollback_staging.py`; `32 passed, 6 deselected` in `test_curator.py -k "not test_review_fork_"`).
- No schema migration or client config regression; existing tests with `skills.write_approval` off retain prior behavior.

## 2026-11-21 01:10 (UTC) — Reconcile fleet patches with v0.23.3 runtime paths

**Changes:**
- Keep v0.23.3 missed-run policy and route policy while applying deferred operating-window recovery and owner-side banned provider fallback; repair worker context delegation and dispatch import.
- Update the regression tests for scheduler imports, dedupe keys, PM manifest isolation, and the upstream owner-side worker protocol.
- Files: cron/missed_runs.py, gateway/session_kanban.py, hermes_cli/_early_recovery.py, hermes_cli/kanban_db.py, hermes_cli/kanban_db_dispatch.py, tests/cron/, tests/hermes_cli/, tests/plugins/, tests/pm/, tests/tools/.
- No schema migration or client change.

## 2026-11-21 00:51 (UTC) — fix(update): respect parked branch opt-out on release tags

**Changes:**
- Preserve the parked branch when updates.auto_switch_parked_branch is false, including stable release tags.
- Files: hermes_cli/update_cmd.py, tests/hermes_cli/test_update_detached_rescue_ref.py.
- No migration or client changes.

## 2026-11-17 03:46 (UTC) — Fence scheduled housekeeping and boundary claims

**Changes:**
- Apply the optional operating window to queued chat delivery and worktree maintenance during scheduler ticks.
- Preserve the original pending occurrence when a claim arrives after the window closes.
- No policy is enabled by this change.

## 2026-11-17 03:41 (UTC) — Fence external scheduled fire claims at window boundaries

**Changes:**
- Prevent external scheduler callbacks from starting scheduled jobs in closed windows.
- Preserve explicit manual runs and defer an already due occurrence for later recovery.

## 2026-11-17 03:39 (UTC) — Add optional operating windows for scheduled dispatch

**Changes:**
- Defer scheduled Hermes jobs outside configured local windows without terminating in flight work.
- Preserve eligible missed and one time occurrences across closed windows and host sleep.
- Add boundary, daylight saving, manual trigger and deferred recovery tests.

## 2026-11-14 17:46 (UTC) — cron: a DNS resolution failure is named `dns_resolution_failed`, not `timeout`

**Changes:**
- Root cause (2026-11-09, job b9b7fcab8698 weekly-self-evolving-singularity-matrix): the run died on `socket.gaierror: [Errno 8] nodename nor servname provided, or not known` inside `urllib.error.URLError`, but the incident row was filed as `failure_type='timeout'`, so triage chased a slow endpoint. The traceback for a resolver failure also carries socket's own `self.timeout` argument line and the caller's `timeout=25`, and `_classify_failure_type` matched `timeout` before any DNS marker existed.
- `cron.incidents._FAILURE_TYPE_ORDER` now checks `dns_resolution_failed` FIRST, so the specific cause wins over the incidental word in the same text. Markers: `nodename nor servname`, `name or service not known`, `temporary failure in name resolution`, `no address associated with hostname`, `getaddrinfo failed`, plus `gaierror` itself — the same rule (and the same markers) as `classify_error` in ai-config-transfer `configs/hermes/scripts/frontier_discovery.py`.
- Files: cron/incidents.py, tests/cron/test_cron_incidents.py (3 regression tests: gaierror/URLError(gaierror)/platform spellings classify as `dns_resolution_failed`; real timeouts still classify as `timeout`; the stored incident row carries the corrected type).
- No schedule, job definition, delivery target, credential or schema change. Existing incident rows keep the type they were written with; new failures classify correctly (a long-lived gateway picks the change up on its next start).

## 2026-11-09 20:06 (UTC) — cron: offline runs now retry until the network returns instead of skipping the period

**Changes:**
- Root cause (2026-11-09): a failed run_conversation hands the cron runner only the agent's offline summary ("Hermes can't reach the model provider..."), with no transport error in the chain. cron.unreachable_retry never classified it, so the 5/15/30 minute ladder never fired and every daily content job lost its run for the day.
- is_model_unreachable_failure now also matches agent.api_error_summary.OFFLINE_PROVIDER_SUMMARY (new shared constant; the summary text itself is unchanged). Still requires zero model calls, so re-runs stay spend neutral.
- After the 5/15/30 minute ladder, re-runs continue every 30 minutes (STEADY_RETRY_SECONDS) until the network returns or the schedule's next occurrence, which then takes over with a fresh ladder. Missed runs while the laptop sleeps already catch up once on wake (cron.catch_up_missed); that catch up now survives waking before Wi-Fi reconnects.
- Files: cron/unreachable_retry.py, agent/api_error_summary.py, tests/cron/test_unreachable_retry.py (ladder exhaustion tests rewritten to the new intent; added offline summary, late open catch up and occurrence takeover tests).
- Disable with cron.retry_unreachable: false. No config or schema migration.

## 2026-11-09 18:04 (UTC) — Integrate Jev pre-execution terminal guard and agent loop step evaluator

**Changes:**
- Added `tools/jev_guard.py` and wired `jev_automode_block` into `tools/terminal_tool_guards.py` and `tools/terminal_tool.py::_pre_exec_block` so opt-in `HERMES_JEV_GUARD=1` checks block critical destruction commands using Layer 1 deterministic rules and `jev_automode_guard.py`.
- Added `agent/jev_step_evaluator.py` and wired `assess_tool_round` into `agent/turn_tool_round.py`, `agent/conversation_loop.py`, `agent/kanban_stop.py`, and `agent/turn_stop_gates.py` for opt-in `HERMES_JEV_STEP_EVAL=1` completion/fatal-error checks with prompt-cache preservation and Kanban handoff safety.
- Added unit tests in `tests/tools/test_terminal_jev_guard.py` and `tests/agent/test_jev_step_evaluator.py`; verified 75 passed across 6 test suites and clean ruff pre-commit lint.

## 2026-10-30 06:45 (UTC) — Fix Luna deterministic gate path and baseline exit checks

**Changes:**
- Resolve the VFlow task tsconfig to an absolute path and expect the observed unchanged full typecheck diagnostic to exit 1.
- Updated scripts/ci/finalize_luna_continuity_goal.py; no runtime behavior or production configuration changed.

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

