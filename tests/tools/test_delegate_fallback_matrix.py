"""Pin x delegation.fallback_providers decision table for child agents (#80450, #65038)."""

from unittest.mock import MagicMock, patch

import pytest

from tools.delegate_tool import _build_child_agent
from tools.delegate_tool_config import _resolve_child_fallback_chain
from tests.tools.test_delegate import _make_mock_parent

PARENT_CHAIN = [
    {"provider": "openrouter", "model": "gpt-4o-mini", "api_key": "sk-or-parent"}
]
DECLARED_CHAIN = [
    {"provider": "deepseek", "model": "deepseek-chat", "api_key": "sk-ds-child"}
]


def _parent(chain=None):
    parent = _make_mock_parent(depth=0)
    parent._fallback_chain = chain
    return parent



FLOOR = {"provider": "deepseek", "model": "deepseek-flash"}  # ADR-309 D6 fleet floor


# (pinned, declared fallback_providers, expected) — the six cells plus the malformed edges. Every chain
# ends at the fleet floor (ADR-309 D6); a pin still never borrows the parent's chain (#80450), and an
# explicit [] still disables fallback entirely, the floor included.
@pytest.mark.parametrize(
    ("pinned", "declared", "expected"),
    [
        (True, "absent", [FLOOR]),              # #80450: no parent chain for a pin; the floor remains
        (True, None, [FLOOR]),
        (True, [], None),
        (True, DECLARED_CHAIN, DECLARED_CHAIN + [FLOOR]),
        (False, "absent", PARENT_CHAIN + [FLOOR]),  # historical inheritance preserved, floor appended
        (False, None, PARENT_CHAIN + [FLOOR]),
        (False, [], None),                      # explicit [] disables fallback
        (False, DECLARED_CHAIN, DECLARED_CHAIN + [FLOOR]),  # #65038: delegation.fallback_providers reaches the child
        (True, "not-a-list", [FLOOR]),
        (False, "not-a-list", PARENT_CHAIN + [FLOOR]),
        (True, [{"provider": "deepseek"}], [FLOOR]),
        (False, [{"provider": "deepseek"}], PARENT_CHAIN + [FLOOR]),
        (False, [{"provider": "deepseek", "model": "x"}, {"provider": "deepseek"}],
         [{"provider": "deepseek", "model": "x"}, FLOOR]),  # a valid route survives a malformed neighbour
    ],
)
def test_child_fallback_chain_matrix(pinned, declared, expected):
    cfg = {} if declared == "absent" else {"fallback_providers": declared}
    assert _resolve_child_fallback_chain(_parent(list(PARENT_CHAIN)), cfg, pinned=pinned) == expected


@pytest.mark.parametrize(("pinned", "expected"), [(True, None), (False, PARENT_CHAIN)])
def test_floor_off_restores_the_pin_rule(pinned, expected):
    cfg = {"fallback_floor": False}
    assert _resolve_child_fallback_chain(_parent(list(PARENT_CHAIN)), cfg, pinned=pinned) == expected


def test_floor_can_be_replaced_and_is_never_repeated():
    other = {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash"}
    assert _resolve_child_fallback_chain(_parent(), {"fallback_floor": other}, pinned=True) == [other]
    assert _resolve_child_fallback_chain(_parent(PARENT_CHAIN + [FLOOR]), {}, pinned=False) == PARENT_CHAIN + [FLOOR]


def test_a_child_already_on_the_floor_route_gets_no_floor_rung():
    """Retrying the same route is not a fallback (the provider may be named or its billing class)."""
    for provider in ("deepseek", "DeepSeek"):
        assert _resolve_child_fallback_chain(
            _parent(), {}, pinned=True, primaries=[{"provider": provider, "model": "deepseek-flash"}]) is None


def _spawn_kwargs(parent, cfg, **overrides):
    model = overrides.pop("model", None)
    with patch("tools.delegate_tool_config._load_config", return_value=cfg), patch("run_agent.AIAgent") as MockAgent:
        MockAgent.return_value = MagicMock()
        _build_child_agent(task_index=0, goal="matrix wiring", context=None, toolsets=None, model=model,
                           max_iterations=10, parent_agent=parent, task_count=1, **overrides)
    return MockAgent.call_args[1]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, PARENT_CHAIN + [FLOOR]),                                          # unpinned inherits, then the floor
        ({"model": "deepseek-chat"}, [FLOOR]),                                 # model-only pin (#80450 model arm)
        ({"override_provider": "minimax", "override_base_url": "https://api.minimax.example/v1",
          "override_api_key": "sk-mm"}, [FLOOR]),                              # provider pin
        ({"model": "deepseek-flash", "override_provider": "deepseek",
          "override_base_url": "https://api.deepseek.com/v1", "override_api_key": "sk-ds"}, None),  # pinned to the floor
    ],
)
def test_pin_is_derived_from_provider_base_url_or_model(overrides, expected):
    assert _spawn_kwargs(_parent(list(PARENT_CHAIN)), {}, **overrides)["fallback_model"] == expected


def test_declared_chain_flows_through_real_profile_config_loader(
    tmp_path, monkeypatch
):
    """The public key must survive DEFAULT_CONFIG/profile loading without
    patching ``_load_config`` and reach the child constructor."""
    import hermes_yaml as yaml

    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    token = set_hermes_home_override(tmp_path)
    try:
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump(
                {"delegation": {"fallback_providers": list(DECLARED_CHAIN)}}
            ),
            encoding="utf-8",
        )
        with patch("run_agent.AIAgent") as mock_agent:
            mock_agent.return_value = MagicMock()
            _build_child_agent(
                task_index=0,
                goal="real config loader",
                context=None,
                toolsets=None,
                model=None,
                max_iterations=10,
                parent_agent=_parent(list(PARENT_CHAIN)),
                task_count=1,
            )
    finally:
        reset_hermes_home_override(token)

    child_kwargs = mock_agent.call_args.kwargs
    assert child_kwargs["fallback_model"] == DECLARED_CHAIN + [FLOOR]


def test_explicit_empty_chain_survives_real_profile_config_loader(tmp_path, monkeypatch):
    """An explicit [] remains an authoritative disable after config loading."""
    import hermes_yaml as yaml

    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    token = set_hermes_home_override(tmp_path)
    try:
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"delegation": {"fallback_providers": []}}),
            encoding="utf-8",
        )
        with patch("run_agent.AIAgent") as mock_agent:
            mock_agent.return_value = MagicMock()
            _build_child_agent(
                task_index=0,
                goal="explicit disable",
                context=None,
                toolsets=None,
                model=None,
                max_iterations=10,
                parent_agent=_parent(list(PARENT_CHAIN)),
                task_count=1,
            )
    finally:
        reset_hermes_home_override(token)

    assert mock_agent.call_args.kwargs["fallback_model"] is None


def test_pinned_review_does_not_borrow_general_worker_chain(tmp_path, monkeypatch):
    """The public /review route owns its fallback policy as well as its model."""
    import hermes_yaml as yaml

    from agent.review_engine import start_review
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "delegation": {
                    "fallback_providers": [
                        {"provider": "deepseek", "model": "worker-fallback"}
                    ]
                },
                "auxiliary": {
                    "review": {
                        "provider": "custom",
                        "model": "review-model",
                        "base_url": "http://127.0.0.1:18479/v1",
                        "api_key": "test-only",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    parent = _parent(list(PARENT_CHAIN))
    parent.session_id = "review-80479-parent"
    captured = {}

    class ReachedConstructor(RuntimeError):
        pass

    def capture(**kwargs):
        captured.update(kwargs)
        raise ReachedConstructor()

    token = set_hermes_home_override(tmp_path)
    try:
        with patch("run_agent.AIAgent", side_effect=capture):
            with pytest.raises(ReachedConstructor):
                start_review(
                    parent,
                    [{"role": "user", "content": "Check the last result"}],
                )
    finally:
        reset_hermes_home_override(token)

    assert captured["model"] == "review-model"
    assert captured["base_url"] == "http://127.0.0.1:18479/v1"
    assert captured["fallback_model"] is None


def test_declared_child_chain_activates_on_primary_failure():
    """The selected chain is accepted by the real fallback activation rail."""
    from agent.error_classifier import FailoverReason
    from run_agent import AIAgent

    chain = _resolve_child_fallback_chain(
        _parent(list(PARENT_CHAIN)),
        {"fallback_providers": list(DECLARED_CHAIN)},
        pinned=True,
    )
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        child = AIAgent(
            api_key="primary-test-key",
            base_url="https://primary.example/v1",
            model="primary-model",
            provider="custom",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            fallback_model=chain,
        )
    fallback_client = MagicMock()
    fallback_client.base_url = "https://fallback.example/v1"
    fallback_client.api_key = "fallback-test-key"
    with (
        patch(
            "agent.auxiliary_client.resolve_provider_client",
            return_value=(fallback_client, "deepseek-chat"),
        ),
        patch(
            "hermes_cli.model_normalize.normalize_model_for_provider",
            side_effect=lambda model, _provider: model,
        ),
    ):
        assert child._try_activate_fallback(FailoverReason.rate_limit) is True

    assert child.model == "deepseek-chat"
    assert child.provider == "deepseek"


if __name__ == "__main__":
    unittest.main()


def test_review_can_opt_into_the_floor(tmp_path, monkeypatch):
    """A pinned /review fails loudly by default (verifier integrity, G14); auxiliary.review.fallback_floor
    turns the floor on for an owner who prefers a weaker review to none."""
    import hermes_yaml as yaml

    from agent.review_engine import start_review
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.delenv("HERMES_IGNORE_USER_CONFIG", raising=False)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"auxiliary": {"review": {
        "provider": "custom", "model": "review-model", "base_url": "http://127.0.0.1:18479/v1",
        "api_key": "test-only", "fallback_floor": True}}}), encoding="utf-8")
    parent = _parent(list(PARENT_CHAIN))
    parent.session_id = "review-floor-parent"
    captured = {}

    class ReachedConstructor(RuntimeError):
        pass

    def capture(**kwargs):
        captured.update(kwargs)
        raise ReachedConstructor()

    token = set_hermes_home_override(tmp_path)
    try:
        with patch("run_agent.AIAgent", side_effect=capture):
            with pytest.raises(ReachedConstructor):
                start_review(parent, [{"role": "user", "content": "Check the last result"}])
    finally:
        reset_hermes_home_override(token)
    assert captured["fallback_model"] == [FLOOR]


def test_child_result_names_the_model_that_actually_answered():
    """ADR-309 D6: every child can now reach the floor, so a fallback that fired is reported to the
    parent on both the normal and the fabricated (failed) result entry."""
    from types import SimpleNamespace

    from tools.delegate_tool_child_run import _fabricated_entry, _fallback_report

    fell_back = SimpleNamespace(_fallback_activated=True, _primary_runtime={"model": "gpt-6-luna"},
                                model="deepseek-flash", provider="deepseek", _delegate_route=None)
    expected = {"requested_model": "gpt-6-luna", "used_model": "deepseek-flash", "used_provider": "deepseek"}
    assert _fallback_report(fell_back) == expected
    assert _fabricated_entry(0, "failed", "boom", fell_back)["fallback"] == expected
    on_route = SimpleNamespace(_fallback_activated=False, model="gpt-6-luna", provider="openai-codex")
    assert _fallback_report(on_route) is None
    assert "fallback" not in _fabricated_entry(0, "failed", "boom", on_route)
