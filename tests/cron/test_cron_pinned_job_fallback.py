"""Cron fallback chains: a pin keeps the global chain out, and every chain ends at the fleet floor.

Two rules, one function (``cron.scheduler._job_fallback_chain``, shared with delegate_task's pinned
children via ``hermes_cli.fallback_config.scoped_fallback_chain``):

- #100437: a job with its own provider/model/base_url pin never walks the global
  ``fallback_providers`` chain, at credential resolution or mid-run;
- ADR-309 D6: every chain, pinned or not, ends at the fleet floor (``deepseek-flash@deepseek`` by
  default, ``cron.fallback_floor`` to change or turn off), and a job may declare its own
  ``fallback_providers``. ``fallback_providers: []`` on the job opts out of both.

Unpinned jobs (which store no provider/model since jobs follow the main model) inherit the chain.
Drives the real ``run_job`` with AIAgent and ``resolve_runtime_provider`` mocked.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cron import scheduler
from cron.scheduler import _CronJobConfig, _resolve_job_runtime
from hermes_cli.auth import AuthError
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _run_owned_job(job, tmp_path):
    """Run the job through the production owner bridge (cron turns execute inside the gateway
    owner, which lends its canonical store); returns run_job's ``(success, output, final,
    error)`` tuple."""
    from gateway.session_contract import SessionRef
    from gateway.session_cron import current_execution, execute
    from tests.fixtures.storage_seed import seed_session

    ref = SessionRef("test-profile", "cron-owner-session")
    admission_id = "cron-owner-admission"
    persistence = storage_handle(tmp_path)
    seed_session(persistence, ref.session_id, "cron")
    authority = SimpleNamespace(
        persistence=persistence, pending_results={},
        sessions={ref.session_id: SimpleNamespace(source=SimpleNamespace(user_id="cron-owner"))},
    )
    row = {"admission_id": admission_id, "request_id": "cron-owner-request",
           "principal_id": "cron-owner", "owner_epoch": 1, "generation": 1, "payload": {"text": ""}}
    policy = SimpleNamespace(request_json=json.dumps(
        {"cron_job": job, "extra_prompt": None, "request_id": "cron-owner-request"}))

    async def run():
        previous = current_execution()
        try:
            await execute(authority, ref, row, policy)
        except RuntimeError as exc:
            saved = authority.pending_results.get(admission_id)
            if saved is None:
                raise
            assert str(exc) == saved["result"]["cron_result"][3]
        assert current_execution() is previous
        return tuple(authority.pending_results[admission_id]["result"]["cron_result"])

    return asyncio.run(run())

_CONFIG = (
    "model:\n"
    "  default: gpt-5.6-sol\n"
    "  provider: openai-codex\n"
    "fallback_providers:\n"
    "  - provider: openrouter\n"
    "    model: z-ai/glm-5.2\n"
)
_CHAIN = [{"provider": "openrouter", "model": "z-ai/glm-5.2"}]
_FLOOR = {"provider": "deepseek", "model": "deepseek-flash"}
_OWN = [{"provider": "anthropic", "model": "claude-haiku-5-5"}]


def _runtime(provider):
    return {"api_key": "k", "base_url": "https://example.invalid/v1", "provider": provider,
            "api_mode": "chat_completions"}


def _run(tmp_path, job, *, primary_error=None, healthy=("openrouter", "deepseek"), config=_CONFIG):
    """Run *job*; providers in *healthy* resolve, any other raises *primary_error* (if set).
    Returns ``(success, error, requested providers, AIAgent kwargs — {} when never built)``."""
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    requested = []

    def resolve(**kwargs):
        requested.append(kwargs.get("requested"))
        if primary_error is not None and kwargs.get("requested") not in healthy:
            raise primary_error
        return _runtime(kwargs.get("requested") or "openai-codex")

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("tools.mcp_tool_discovery.discover_mcp_tools", return_value=[]), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": "ok"}
        success, _output, _final, error = _run_owned_job(dict(job), tmp_path)
    kwargs = agent_cls.call_args.kwargs if agent_cls.called else {}
    return success, error, requested, kwargs


def _job(**pin):
    return {"id": "pin-job", "name": "pin job", "prompt": "hi", "model": None, "provider": None,
            "base_url": None, **pin}


def _routes(chain):
    return [(e["provider"], e["model"]) for e in chain or []]


PINS = [
    pytest.param({"provider": "anthropic", "model": "claude-sonnet-5"}, id="provider+model"),
    pytest.param({"model": "claude-sonnet-5"}, id="model-only"),
    pytest.param({"provider": "anthropic"}, id="provider-only"),
    pytest.param({"provider": "custom", "base_url": "http://127.0.0.1:8080/v1", "model": "local"},
                 id="endpoint"),
]


# --- credential resolution -------------------------------------------------------------------

@pytest.mark.parametrize("pin", PINS)
def test_pinned_job_primary_auth_failure_lands_on_the_floor_not_the_global_chain(tmp_path, pin):
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(**pin), primary_error=AuthError("No credentials stored"))
    assert (success, error) == (True, None)
    assert "openrouter" not in requested
    assert requested[-1] == "deepseek"
    assert (agent_kwargs["provider"], agent_kwargs["model"]) == ("deepseek", "deepseek-flash")


def test_pinned_job_dns_blip_lands_on_the_floor(tmp_path):
    import httpx

    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(provider="xai-oauth", model="grok-4.5"),
        primary_error=httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known"))
    assert (success, error) == (True, None)
    assert set(requested) == {"xai-oauth", "deepseek"}  # preflight probe + real resolve + floor
    assert agent_kwargs["provider"] == "deepseek"


@pytest.mark.parametrize("pin", PINS)
def test_pinned_job_that_opts_out_fails_on_its_own_route(tmp_path, pin):
    """``fallback_providers: []`` keeps a route on its provider (a zone-local PHI route)."""
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(fallback_providers=[], **pin), primary_error=AuthError("No credentials stored"))
    assert success is False
    assert "No credentials stored" in (error or "")
    assert not {"openrouter", "deepseek"} & set(requested)
    assert agent_kwargs == {}  # the job failed; nothing ran on a substituted route


def test_floor_route_job_has_no_rung_left(tmp_path):
    """A job pinned to the floor itself gets no chain: retrying the same route is not a fallback."""
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(**_FLOOR), primary_error=AuthError("No credentials stored"), healthy=())
    assert success is False
    assert "openrouter" not in requested
    assert agent_kwargs == {}


@pytest.mark.parametrize("pin", PINS)
def test_resolve_job_runtime_walks_only_the_floor_for_a_pinned_job(pin):
    """The resolver itself, below preflight (which can be off: ``cron.preflight: false``)."""
    jc = _CronJobConfig(cfg={"fallback_providers": list(_CHAIN)}, model=pin.get("model") or "gpt-5.6-sol",
                        model_cfg={}, cron_default_provider="")
    requested = []

    def resolve(**kwargs):
        requested.append(kwargs.get("requested"))
        if kwargs.get("requested") == "deepseek":
            return _runtime("deepseek")
        raise AuthError("No credentials stored")

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        runtime, model = _resolve_job_runtime(_job(**pin), "pin-job", jc)
    assert (runtime["provider"], model) == ("deepseek", "deepseek-flash")
    assert "openrouter" not in requested


def test_resolve_job_runtime_walks_the_chain_for_an_unpinned_job():
    jc = _CronJobConfig(cfg={"fallback_providers": list(_CHAIN)}, model="gpt-5.6-sol",
                        model_cfg={}, cron_default_provider="")

    def resolve(**kwargs):
        if kwargs.get("requested") == "openrouter":
            return _runtime("openrouter")
        raise AuthError("No credentials stored")

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        runtime, model = _resolve_job_runtime(_job(), "free-job", jc)
    assert (runtime["provider"], model) == ("openrouter", "z-ai/glm-5.2")


def test_unpinned_job_reaches_the_floor_when_the_global_chain_is_down():
    jc = _CronJobConfig(cfg={"fallback_providers": list(_CHAIN)}, model="gpt-5.6-sol",
                        model_cfg={}, cron_default_provider="")

    def resolve(**kwargs):
        if kwargs.get("requested") == "deepseek":
            return _runtime("deepseek")
        raise AuthError("No credentials stored")

    with patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve):
        runtime, model = _resolve_job_runtime(_job(), "free-job", jc)
    assert (runtime["provider"], model) == ("deepseek", "deepseek-flash")


def test_unpinned_job_still_walks_the_global_chain_first(tmp_path):
    success, error, requested, agent_kwargs = _run(
        tmp_path, _job(), primary_error=AuthError("No Codex credentials stored"))
    assert (success, error) == (True, None)
    assert requested == [None, "openrouter"]
    assert (agent_kwargs["provider"], agent_kwargs["model"]) == ("openrouter", "z-ai/glm-5.2")


# --- mid-run ladder handed to AIAgent ----------------------------------------------------------

@pytest.mark.parametrize("pin", PINS)
def test_pinned_job_agent_ladder_is_the_floor_only(tmp_path, pin):
    success, error, _requested, agent_kwargs = _run(tmp_path, _job(**pin))
    assert (success, error) == (True, None)
    assert _routes(agent_kwargs["fallback_model"]) == [("deepseek", "deepseek-flash")]


def test_pinned_job_declared_chain_runs_before_the_floor(tmp_path):
    success, error, _requested, agent_kwargs = _run(
        tmp_path, _job(provider="openai-codex", model="gpt-6-luna", fallback_providers=list(_OWN)))
    assert (success, error) == (True, None)
    assert _routes(agent_kwargs["fallback_model"]) == [
        ("anthropic", "claude-haiku-5-5"), ("deepseek", "deepseek-flash")]


def test_unpinned_job_agent_inherits_the_global_chain_then_the_floor(tmp_path):
    success, error, _requested, agent_kwargs = _run(tmp_path, _job())
    assert (success, error) == (True, None)
    assert _routes(agent_kwargs["fallback_model"]) == [
        ("openrouter", "z-ai/glm-5.2"), ("deepseek", "deepseek-flash")]


def test_legacy_snapshot_keys_are_not_a_pin(tmp_path):
    """Records written before jobs followed the main model carry *_snapshot keys; they follow the
    main model now, so they keep the chain too."""
    job = _job(provider_snapshot="openai-codex", model_snapshot="gpt-5.6-sol")
    success, error, _requested, agent_kwargs = _run(tmp_path, job)
    assert (success, error) == (True, None)
    assert _routes(agent_kwargs["fallback_model"])[0] == ("openrouter", "z-ai/glm-5.2")


def test_pinned_job_same_provider_credential_pool_still_loads(tmp_path):
    """Credential-pool rotation stays on the pinned provider; it is not the fallback chain."""
    pool = MagicMock()
    pool.has_credentials.return_value = True
    with patch("agent.credential_pool.load_pool", return_value=pool) as load_pool:
        success, error, _requested, agent_kwargs = _run(
            tmp_path, _job(provider="anthropic", model="claude-sonnet-5"))
    assert (success, error) == (True, None)
    load_pool.assert_called_once_with("anthropic")
    assert agent_kwargs["credential_pool"] is pool
    assert _routes(agent_kwargs["fallback_model"]) == [("deepseek", "deepseek-flash")]


# --- the chain function itself -----------------------------------------------------------------

def test_floor_already_in_the_global_chain_is_not_repeated():
    cfg = {"fallback_providers": list(_CHAIN) + [dict(_FLOOR)]}
    assert _routes(scheduler._job_fallback_chain(_job(), cfg)) == [
        ("openrouter", "z-ai/glm-5.2"), ("deepseek", "deepseek-flash")]


def test_floor_can_be_replaced_or_turned_off():
    other = {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash"}
    cfg = {"fallback_providers": list(_CHAIN), "cron": {"fallback_floor": other}}
    assert _routes(scheduler._job_fallback_chain(_job(provider="anthropic"), cfg)) == [
        ("openrouter", "deepseek/deepseek-v4.1-flash")]
    off = {"fallback_providers": list(_CHAIN), "cron": {"fallback_floor": False}}
    assert scheduler._job_fallback_chain(_job(provider="anthropic"), off) is None
    assert _routes(scheduler._job_fallback_chain(_job(), off)) == [("openrouter", "z-ai/glm-5.2")]


def test_declared_chain_with_no_usable_route_still_gets_the_floor():
    job = _job(provider="anthropic", fallback_providers=[{"provider": "", "model": "x"}])
    assert _routes(scheduler._job_fallback_chain(job, {})) == [("deepseek", "deepseek-flash")]


# --- failure notice ----------------------------------------------------------------------------

def test_failure_notice_reports_the_backups_failed_when_a_rung_exists(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {"fallback_providers": list(_CHAIN)})
    assert scheduler._fallback_chain_phrase(_job(provider="anthropic", model="claude-sonnet-5")) == \
        "No backup provider succeeded either."
    assert scheduler._fallback_chain_phrase(_job()) == "No backup provider succeeded either."


def test_opted_out_pinned_job_notice_does_not_promise_a_backup(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {"fallback_providers": list(_CHAIN)})
    phrase = scheduler._fallback_chain_phrase(
        _job(provider="anthropic", model="claude-sonnet-5", fallback_providers=[]))
    assert "pinned" in phrase and "--unpin" in phrase
    assert "succeeded" not in phrase


def test_notice_says_none_configured_when_floor_is_off_and_no_chain(monkeypatch):
    monkeypatch.setattr(scheduler, "load_config", lambda: {"cron": {"fallback_floor": False}})
    assert scheduler._fallback_chain_phrase(_job()).startswith("No backup provider is configured")
