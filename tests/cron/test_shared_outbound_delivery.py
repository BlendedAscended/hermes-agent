"""A satellite cron may share an exact output target without taking inbound ownership."""
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import hermes_yaml as yaml
import pytest

from cron.scheduler_delivery import _resolve_target_transport
from cron.scheduler_preflight import (
    SharedRouteAdapters,
    _preflight_check_delivery,
    _primary_profile_routes_for_current_home,
)
from gateway.config import Platform
from gateway.profile_routing import match_profile_route
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture
def shared_home(tmp_path, monkeypatch):
    root = tmp_path / "root"
    home = root / "profiles" / "delivery"
    home.mkdir(parents=True)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: root)
    record = {"pid": 123, "served_profiles": ["default", "delivery"],
              "updated_at": datetime.now(UTC).isoformat(),
              "platforms": {"slack": {"state": "connected"}}}
    monkeypatch.setattr("gateway.status.multiplexer_liveness_for_profile", lambda _: (123, record))
    config = {"cron": {"shared_delivery_targets": [
        {"name": "brief-output", "profile": "delivery", "platform": "slack", "chat_id": "C12345678"}]}}
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    satellite = MagicMock()
    satellite.get_connected_platforms.return_value = []
    satellite.platforms = {}
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: satellite)
    token = set_hermes_home_override(str(home))
    try:
        yield root, record, config, satellite
    finally:
        reset_hermes_home_override(token)


def test_output_grant_passes_native_preflight_and_transport_without_inbound_route(shared_home):
    root, _, config, satellite = shared_home
    from gateway.config_loader import read_yaml_layers
    from gateway.profile_routing import parse_profile_routes

    # The gateway's own route reader remains empty; this grant cannot redirect inbound messages.
    loaded = read_yaml_layers(root)
    assert match_profile_route(parse_profile_routes(loaded.get("profile_routes")), "slack", chat_id="C12345678") is None
    assert _preflight_check_delivery({"deliver": "slack:C12345678"}) is None
    adapter = object()
    shared = SharedRouteAdapters({Platform.SLACK: adapter}, _primary_profile_routes_for_current_home())
    transport, error = _resolve_target_transport(
        {"id": "brief"}, Platform.SLACK, "slack", {"platform": "slack", "chat_id": "C12345678"},
        shared, satellite)
    assert error is None and transport[2] is adapter
    for target in ("slack:C87654321", "slack:C12345678:123.456", "telegram:C12345678"):
        assert _preflight_check_delivery({"deliver": target}) is not None
    assert shared.get(Platform.SLACK, {"chat_id": "C87654321"}) is None
    assert shared.get(Platform.SLACK, {"chat_id": "C12345678", "thread_id": "123.456"}) is None
    assert shared.get(Platform.SLACK) is None
    config["cron"]["shared_delivery_targets"][0]["enabled"] = False
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    assert _preflight_check_delivery({"deliver": "slack:C12345678"}) is not None


@pytest.mark.parametrize("mutate", [
    pytest.param(lambda record, entry: record.update(updated_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat()), id="stale"),
    pytest.param(lambda record, entry: record.update(served_profiles=["default"]), id="unserved"),
    pytest.param(lambda record, entry: record["platforms"]["slack"].update(state="disconnected"), id="disconnected"),
    pytest.param(lambda record, entry: record.update(pid=456), id="wrong-pid"),
    pytest.param(lambda record, entry: entry.update(profile="sales"), id="wrong-profile"),
    pytest.param(lambda record, entry: entry.pop("chat_id"), id="broad"),
    pytest.param(lambda record, entry: entry.update(user_id="some-user"), id="inbound-only"),
])
def test_output_grant_needs_live_serving_primary_and_exact_scope(shared_home, mutate):
    root, record, config, _ = shared_home
    mutate(record, config["cron"]["shared_delivery_targets"][0])
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    assert _preflight_check_delivery({"deliver": "slack:C12345678"}) is not None
    shared = SharedRouteAdapters({Platform.SLACK: object()}, _primary_profile_routes_for_current_home())
    assert shared.get(Platform.SLACK, {"chat_id": "C12345678"}) is None


def test_explicit_thread_grant_does_not_authorize_channel_or_another_thread(shared_home):
    root, _, config, _ = shared_home
    config["cron"]["shared_delivery_targets"][0]["thread_id"] = "123.456"
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    assert _preflight_check_delivery({"deliver": "slack:C12345678:123.456"}) is None
    assert _preflight_check_delivery({"deliver": "slack:C12345678"}) is not None
    assert _preflight_check_delivery({"deliver": "slack:C12345678:999.000"}) is not None


def test_outbound_grant_passes_when_another_profile_owns_inbound_channel(shared_home):
    root, _, config, _ = shared_home
    config["profile_routes"] = [
        {"name": "sales-scan", "platform": "slack", "profile": "sales", "chat_id": "C12345678", "enabled": True},
    ]
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    from gateway.config_loader import read_yaml_layers
    from gateway.profile_routing import match_profile_route, parse_profile_routes

    loaded = read_yaml_layers(root)
    assert match_profile_route(parse_profile_routes(loaded.get("profile_routes")), "slack", chat_id="C12345678").profile == "sales"
    assert _preflight_check_delivery({"deliver": "local", "failure_deliver": "slack:C12345678"}) is None
    assert _preflight_check_delivery({"deliver": "slack:C12345678:123.456"}) is not None
    adapter = object()
    shared = SharedRouteAdapters({Platform.SLACK: adapter}, _primary_profile_routes_for_current_home())
    assert shared.get(Platform.SLACK, {"chat_id": "C12345678"}) is adapter
    assert shared.get(Platform.SLACK, {"chat_id": "C12345678", "thread_id": "123.456"}) is None


def test_prepare_target_delivery_preserves_exact_grant_thread_and_marks_strict(shared_home, monkeypatch):
    """Exact OutboundDeliveryRoute grants must keep exact thread_id and stamp strict_exact_thread."""
    from types import SimpleNamespace
    from cron import scheduler_delivery as sd
    from gateway.config import GatewayConfig, PlatformConfig

    root, _, config, _ = shared_home
    config.setdefault("cron", {}).setdefault("shared_delivery_targets", []).append(
        {"name": "thread-grant", "platform": "slack", "chat_id": "C12345678", "thread_id": "123.456", "profile": "delivery"}
    )
    config["profile_routes"] = [
        {"name": "sales-scan", "platform": "slack", "profile": "sales", "chat_id": "C12345678", "enabled": True},
        {"name": "delivery-direct", "platform": "slack", "profile": "delivery", "chat_id": "C99999999", "enabled": True},
    ]
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    shared = SharedRouteAdapters(
        {Platform.SLACK: SimpleNamespace(supports_inchannel_continuable=True)},
        _primary_profile_routes_for_current_home(),
    )
    gw_cfg = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=False, extra={"cron_continuable_surface": "in_channel"})})
    loop = SimpleNamespace(is_running=lambda: True)

    opened_calls = []
    monkeypatch.setattr(sd, "_open_continuable_cron_thread", lambda *a, **kw: opened_calls.append((a, kw)) or "999.888")

    # Threaded exact grant: in_channel flatten must NOT clear thread_id, and strict_exact_thread is stamped.
    td_exact = sd._prepare_target_delivery(
        {"id": "job-exact-thread", "deliver": "slack:C12345678:123.456"},
        {"platform": "slack", "chat_id": "C12345678", "thread_id": "123.456"},
        adapters=shared,
        loop=loop,
        config=gw_cfg,
        notify_delivery=True,
        mirror_enabled=True,
        mirror_text="hello",
        delivery_errors=[],
    )
    assert td_exact is not None
    assert td_exact.exact_outbound_grant is True
    assert td_exact.thread_id == "123.456"
    route_thread_id, route_meta, media_meta = sd._live_route_metadata(td_exact)
    assert route_thread_id == "123.456"
    assert route_meta.get("strict_exact_thread") is True
    assert media_meta.get("strict_exact_thread") is True
    assert opened_calls == []

    # Unthreaded exact grant: _open_continuable_cron_thread must NOT redirect root delivery into a new thread.
    gw_cfg_thread = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=False, extra={"cron_continuable_surface": "thread"})})
    td_root = sd._prepare_target_delivery(
        {"id": "job-exact-root", "deliver": "slack:C12345678"},
        {"platform": "slack", "chat_id": "C12345678"},
        adapters=shared,
        loop=loop,
        config=gw_cfg_thread,
        notify_delivery=True,
        mirror_enabled=True,
        mirror_text="hello",
        delivery_errors=[],
    )
    assert td_root is not None
    assert td_root.exact_outbound_grant is True
    assert td_root.thread_id is None
    assert opened_calls == []

    # Standard inbound ProfileRoute ownership retains existing non-strict behavior.
    td_route = sd._prepare_target_delivery(
        {"id": "job-normal-route", "deliver": "slack:C99999999"},
        {"platform": "slack", "chat_id": "C99999999"},
        adapters=shared,
        loop=loop,
        config=gw_cfg,
        notify_delivery=True,
        mirror_enabled=True,
        mirror_text="hello",
        delivery_errors=[],
    )
    assert td_route is not None
    assert td_route.exact_outbound_grant is False
    _, normal_route_meta, normal_media_meta = sd._live_route_metadata(td_route)
    assert "strict_exact_thread" not in normal_route_meta
    assert "strict_exact_thread" not in normal_media_meta


def test_exact_grant_fails_closed_without_standalone_fallback(shared_home, monkeypatch):
    """If live delivery fails on an exact outbound grant, cron must NOT run _standalone_send."""
    import asyncio
    from concurrent.futures import Future
    from types import SimpleNamespace
    from cron import scheduler_delivery as sd
    from gateway.platforms.base import SendResult

    root, _, config, _ = shared_home
    config.setdefault("cron", {}).setdefault("shared_delivery_targets", []).append(
        {"name": "thread-grant", "platform": "slack", "chat_id": "C12345678", "thread_id": "123.456", "profile": "delivery"}
    )
    config["profile_routes"] = [
        {"name": "sales-scan", "platform": "slack", "profile": "sales", "chat_id": "C12345678", "enabled": True},
    ]
    (root / "config.yaml").write_text(yaml.safe_dump(config))

    class FailingAdapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=False, error="thread not found", retryable=False)

    shared = SharedRouteAdapters({Platform.SLACK: FailingAdapter()}, _primary_profile_routes_for_current_home())
    loop = SimpleNamespace(is_running=lambda: True)

    def fake_run_coro(coro, _loop):
        fut = Future()
        fut.set_result(asyncio.run(coro))
        return fut

    standalone_calls = []
    monkeypatch.setattr(sd, "_standalone_send", lambda *a, **kw: standalone_calls.append((a, kw)) or (None, "should-not-run"))
    monkeypatch.setattr("agent.async_utils.safe_schedule_threadsafe", fake_run_coro)

    err = sd._deliver_result(
        {"id": "job-fail-closed", "name": "fail-closed", "deliver": "slack:C12345678:123.456"},
        "hello",
        adapters=shared,
        loop=loop,
    )
    assert err is not None
    assert "thread not found" in err.lower()
    assert standalone_calls == []


def test_slack_strict_exact_thread_suppresses_reply_broadcast():
    """strict_exact_thread forbids Slack reply_broadcast so thread grants never leak to main channel."""
    import asyncio
    from unittest.mock import AsyncMock
    from gateway.config import PlatformConfig
    from plugins.platforms.slack.adapter import SlackAdapter

    adapter = SlackAdapter(PlatformConfig(enabled=True, token="xoxb-test", extra={"reply_broadcast": True}))
    adapter._dm_target = AsyncMock(side_effect=lambda cid, _md=None: cid)
    adapter._clear_thread_status_quietly = AsyncMock()
    adapter._outbound_blocked = lambda *a, **kw: None
    adapter._resolve_team_id = lambda *_a, **_kw: "T1"
    adapter._record_sent_message = lambda *a, **kw: None
    adapter.format_message = lambda c: c
    adapter.truncate_message = lambda s, _n: [s]

    captured = []

    async def fake_post(_client_fn, _method, kwargs, _op):
        captured.append(dict(kwargs))
        return {"ts": "123.999"}

    adapter._call_with_block_fallback = fake_post

    asyncio.run(adapter.send("C12345678", "strict", metadata={"thread_id": "123.456", "strict_exact_thread": True}))
    assert captured[-1]["thread_ts"] == "123.456"
    assert "reply_broadcast" not in captured[-1]

    asyncio.run(adapter.send("C12345678", "normal", metadata={"thread_id": "123.456"}))
    assert captured[-1]["thread_ts"] == "123.456"
    assert captured[-1].get("reply_broadcast") is True


def test_telegram_strict_exact_thread_forbids_root_fallback():
    """strict_exact_thread blocks Telegram thread-not-found / topic_gone fallback to chat root."""
    import asyncio
    from types import SimpleNamespace
    from gateway.platforms.base import SendResult
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from plugins.platforms.telegram.telegram_album import _stale_topic
    from plugins.platforms.telegram.telegram_dm_topic_send import dead_topic_may_reroute

    class FakeNetError(Exception):
        pass

    class FakeBadReq(FakeNetError):
        pass

    class FakeTimedOut(FakeNetError):
        pass

    # Helper gates for media/DM-topic and album fallback
    assert dead_topic_may_reroute("12345", {"strict_exact_thread": True}) is False
    assert dead_topic_may_reroute("12345", {}) is True

    album_adapter = SimpleNamespace(
        _is_bad_request_error=lambda e: isinstance(e, FakeBadReq),
        _is_thread_not_found_error=lambda e: "thread not found" in str(e).lower(),
        _metadata_thread_id=lambda md: (md or {}).get("thread_id"),
        _dm_topic_fallback=lambda _md: False,
    )
    assert _stale_topic(album_adapter, FakeBadReq("Message thread not found"), {"thread_id": "42", "strict_exact_thread": True}) is False
    assert _stale_topic(album_adapter, FakeBadReq("Message thread not found"), {"thread_id": "42"}) is True

    # _send_chunk_with_retries must never drop message_thread_id on strict_exact_thread
    tg = object.__new__(TelegramAdapter)
    tg.platform = Platform.TELEGRAM
    tg._reply_to_mode = "off"
    tg._chunk_reply_routing = lambda *_a, **_kw: (False, False, None)
    tg._thread_kwargs_for_send = lambda _cid, tid, *_a, **_kw: {"message_thread_id": int(tid)} if tid else {}
    tg._link_preview_kwargs = dict
    tg._notification_kwargs = lambda _md: {}
    pruned = []
    tg._prune_stale_dm_topic_binding = lambda *a, **kw: pruned.append((a, kw))

    seen_threads = []

    async def fake_send_chunk(_chunk, send_kwargs):
        seen_threads.append(send_kwargs.get("message_thread_id"))
        raise FakeBadReq("Bad Request: message thread not found")

    tg._send_chunk_markdown_or_plain = fake_send_chunk
    res = asyncio.run(tg._send_chunk_with_retries(
        "-100123", "hello", 0, None, {"thread_id": "77", "strict_exact_thread": True},
        "77", False, (FakeNetError, FakeBadReq, FakeTimedOut),
    ))
    assert isinstance(res, SendResult)
    assert res.success is False
    assert res.retryable is False
    assert all(tid == 77 for tid in seen_threads)
    assert pruned == []

    # Control message fallback helper must also fail closed when strict_exact_thread is True
    tg._is_bad_request_error = lambda e: isinstance(e, FakeBadReq)
    tg._is_thread_not_found_error = lambda e: "thread not found" in str(e).lower()
    ctrl_calls = []

    async def fake_ctrl_send(**kwargs):
        ctrl_calls.append(dict(kwargs))
        raise FakeBadReq("Bad Request: message thread not found")

    tg._bot = SimpleNamespace(send_message=fake_ctrl_send)
    try:
        asyncio.run(tg._send_message_with_thread_fallback(
            strict_exact_thread=True, chat_id=-100123, text="hi", message_thread_id=77,
        ))
        assert False, "expected BadRequest without root fallback"
    except FakeBadReq:
        pass
    assert len(ctrl_calls) == 1
    assert ctrl_calls[0]["message_thread_id"] == 77


def test_outbound_grant_precedence_no_replay_enqueue_and_no_flat_seed_when_threaded(shared_home, monkeypatch):
    """Exact outbound grants beat matching inbound routes, skip ledger replay, and never seed flat when threaded."""
    import asyncio
    from concurrent.futures import Future
    from types import SimpleNamespace
    from cron import scheduler_delivery as sd
    from cron.shared_delivery import OutboundDeliveryRoute
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.platforms.base import SendResult

    root, _, config, _ = shared_home
    config.setdefault("cron", {}).setdefault("shared_delivery_targets", []).append(
        {"name": "thread-grant", "platform": "slack", "chat_id": "C12345678", "thread_id": "123.456", "profile": "delivery"}
    )
    # Matching inbound thread route on the same profile must NOT shadow the OutboundDeliveryRoute
    config["profile_routes"] = [
        {"name": "delivery-thread-inbound", "platform": "slack", "profile": "delivery", "chat_id": "C12345678", "thread_id": "123.456", "enabled": True},
        {"name": "sales-scan", "platform": "slack", "profile": "sales", "chat_id": "C12345678", "enabled": True},
    ]
    (root / "config.yaml").write_text(yaml.safe_dump(config))

    sent_calls = []

    class TrackingAdapter:
        supports_inchannel_continuable = True

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            sent_calls.append((chat_id, dict(metadata or {})))
            return SendResult(success=True, message_id="999.001")

    shared = SharedRouteAdapters({Platform.SLACK: TrackingAdapter()}, _primary_profile_routes_for_current_home())
    matched_route = shared.authorized_route(Platform.SLACK, {"chat_id": "C12345678", "thread_id": "123.456"})
    assert isinstance(matched_route, OutboundDeliveryRoute)

    # 1. Continuable in_channel origin on threaded exact grant preserves wire thread & skips flat seed
    seed_channel_calls = []
    monkeypatch.setattr(sd, "_seed_cron_channel_session", lambda *a, **kw: seed_channel_calls.append((a, kw)) or True)
    monkeypatch.setattr(sd, "_seed_cron_thread_session", lambda *a, **kw: True)
    monkeypatch.setattr(sd, "_maybe_mirror_cron_delivery", lambda *a, **kw: None)

    loop = SimpleNamespace(is_running=lambda: True)

    def fake_run_coro(coro, _loop):
        fut = Future()
        fut.set_result(asyncio.run(coro))
        return fut

    monkeypatch.setattr("agent.async_utils.safe_schedule_threadsafe", fake_run_coro)
    monkeypatch.setattr(
        sd,
        "load_gateway_config" if hasattr(sd, "load_gateway_config") else "_unused_attr",
        lambda: GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=False, extra={"cron_continuable_surface": "in_channel"})}),
        raising=False,
    )
    monkeypatch.setattr(
        "gateway.config.load_gateway_config",
        lambda: GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=False, extra={"cron_continuable_surface": "in_channel"})}),
    )

    err = sd._deliver_result(
        {
            "id": "job-threaded-origin",
            "name": "threaded-origin",
            "deliver": "slack:C12345678:123.456",
            "origin": {
                "platform": "slack",
                "chat_id": "C12345678",
                "thread_id": "123.456",
                "chat_type": "channel",
                "user_id": "U12345",
            },
        },
        "hello",
        adapters=shared,
        loop=loop,
    )
    assert err is None
    assert sent_calls[-1][1].get("thread_id") == "123.456"
    assert sent_calls[-1][1].get("strict_exact_thread") is True
    assert seed_channel_calls == []

    # 2. Retryable live failure on exact grant must NOT queue into un-scoped reconnect replay ledger
    class DegradedAdapter:
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=False, error="send_path_degraded", retryable=True)

    shared_degraded = SharedRouteAdapters({Platform.SLACK: DegradedAdapter()}, _primary_profile_routes_for_current_home())
    ledger_calls = []
    monkeypatch.setattr(sd, "_queue_for_live_reconnect", lambda *a, **kw: ledger_calls.append((a, kw)))
    standalone_calls = []
    monkeypatch.setattr(sd, "_standalone_send", lambda *a, **kw: standalone_calls.append((a, kw)) or (None, "no"))

    err2 = sd._deliver_result(
        {"id": "job-degraded", "name": "degraded", "deliver": "slack:C12345678:123.456"},
        "hello",
        adapters=shared_degraded,
        loop=loop,
    )
    assert err2 is not None
    assert standalone_calls == []
    assert ledger_calls == []


def test_mattermost_google_chat_discord_honor_strict_exact_thread(monkeypatch, tmp_path):
    """Mattermost, Google Chat media, and Discord forum sends refuse destination mutation under strict_exact_thread."""
    import asyncio
    import sys
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from plugins.platforms.mattermost.adapter import MattermostAdapter
    from plugins.platforms.google_chat.adapter import GoogleChatAdapter
    from plugins.platforms.discord.adapter import DiscordAdapter

    # Mattermost: never drop root_id for notify posts when strict_exact_thread=True
    mm = object.__new__(MattermostAdapter)
    mm.warning_text = lambda w, _orig: w
    mm._last_post_status = 404
    mm._last_post_error = "root_id not found"
    mm_posts = []

    async def fake_mm_post(path, payload):
        mm_posts.append((path, dict(payload)))
        return {} if "root_id" in payload else {"id": "flat1"}

    mm._api_post = fake_mm_post
    res_strict = asyncio.run(mm._post_preserving_thread(
        "ch1", {"channel_id": "ch1", "root_id": "r1", "message": "hi"},
        {"notify": True, "strict_exact_thread": True},
    ))
    assert res_strict == {}
    assert len(mm_posts) == 1
    res_normal = asyncio.run(mm._post_preserving_thread(
        "ch1", {"channel_id": "ch1", "root_id": "r1", "message": "hi"},
        {"notify": True},
    ))
    assert res_normal == {"id": "flat1"}
    assert len(mm_posts) == 3

    # Google Chat: strict_exact_thread skips _last_inbound_thread fallback even on media metadata without job_id
    gc = object.__new__(GoogleChatAdapter)
    gc._last_inbound_thread = {"spaces/AAA": "spaces/AAA/threads/stale"}
    assert gc._resolve_thread_id(None, {"strict_exact_thread": True}, chat_id="spaces/AAA") is None
    assert gc._resolve_thread_id(None, {}, chat_id="spaces/AAA") == "spaces/AAA/threads/stale"

    # Discord: forum parent refuses creating a new post under strict_exact_thread across text & media
    dc = object.__new__(DiscordAdapter)
    dc.platform = Platform.DISCORD
    dc._client = object()
    dc._is_forum_parent = lambda ch: getattr(ch, "is_forum", False)
    dc._resolve_channel = AsyncMock(return_value=type("ForumCh", (), {"id": 42, "is_forum": True})())
    dc._send_to_forum = AsyncMock(side_effect=AssertionError("must not create forum thread"))
    dc._forum_post_file = AsyncMock(side_effect=AssertionError("must not create forum thread with file"))
    monkeypatch.setattr("plugins.platforms.discord.adapter.is_safe_url", lambda _u: True)
    monkeypatch.setitem(sys.modules, "discord", SimpleNamespace(File=lambda *a, **kw: None))
    strict_md = {"strict_exact_thread": True}
    dc_res = asyncio.run(dc.send("42", "hello", metadata=strict_md))
    assert dc_res.success is False and dc_res.retryable is False
    assert "strict_exact_thread" in (dc_res.error or "")

    for coro in (
        dc._send_file_attachment("42", __file__, "cap", metadata=strict_md),
        dc.send_multiple_images("42", [("https://example.test/a.png", "cap")], metadata=strict_md),
        dc.send_voice("42", __file__, "cap", metadata=strict_md),
        dc._send_url_media(
            "42", "https://example.test/a.png", "cap",
            kind="image", filename_for=lambda _h: "a.png", fallback=AsyncMock(),
            metadata=strict_md, error_metadata=strict_md,
        ),
    ):
        mres = asyncio.run(coro)
        assert mres.success is False and mres.retryable is False
    dc._forum_post_file.assert_not_awaited()

    # Google Chat send boundaries: REPLY_MESSAGE_OR_FAIL and skip space-wide typing card reuse
    gc.pause_typing_for_chat = lambda _cid: None
    gc.resume_typing_for_chat = lambda _cid: None
    gc.format_message = lambda s: s
    gc._chunk_text = lambda s: [s]
    gc._typing_messages = {"spaces/AAA": "spaces/AAA/messages/other-thread-typing"}
    gc._patch_message = AsyncMock(side_effect=AssertionError("must not patch typing card on strict_exact_thread"))
    gc._consume_typing_card_with_text = AsyncMock(side_effect=AssertionError("must not consume typing card on strict_exact_thread"))
    gc._track_outbound_thread = lambda *_a, **_kw: None
    create_calls = []

    class FakeMsgApi:
        def create(self, **kw):
            create_calls.append(dict(kw))
            return type("Exec", (), {"execute": lambda _self, **_ek: {"name": "spaces/AAA/messages/1"}})()

    class FakeMediaApi:
        def upload(self, **_kw):
            return type("Exec", (), {"execute": lambda _self, **_ek: {"attachmentDataRef": {"resourceName": "ref1"}}})()

    fake_gc_api = type(
        "Api",
        (),
        {
            "spaces": lambda _s: type("Sp", (), {"messages": lambda _m: FakeMsgApi()})(),
            "media": lambda _s: FakeMediaApi(),
        },
    )()
    gc._new_authed_http = lambda: object()
    gc._chat_api = fake_gc_api
    gc._last_sender_by_chat = {}
    gc._acquire_user_chat_api = AsyncMock(return_value=(fake_gc_api, "u@example.com"))
    monkeypatch.setattr("plugins.platforms.google_chat.adapter.MediaFileUpload", lambda *a, **kw: object())
    monkeypatch.setitem(sys.modules, "discord", SimpleNamespace(File=lambda *a, **kw: None))

    async def immediate_thread(fn, **_kw):
        return fn()

    gc._call_with_retry = immediate_thread

    strict_gc_md = {"thread_id": "spaces/AAA/threads/pin", "strict_exact_thread": True}
    gc_send = asyncio.run(gc.send("spaces/AAA", "hello", metadata=strict_gc_md))
    assert gc_send.success is True
    assert gc._typing_messages["spaces/AAA"] == "spaces/AAA/messages/other-thread-typing"
    assert create_calls[-1]["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
    assert asyncio.run(gc.send_image("spaces/AAA", "https://example.test/p.png", metadata=strict_gc_md)).success is True
    assert create_calls[-1]["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
    assert asyncio.run(gc.send_card("spaces/AAA", {"sections": []}, metadata=strict_gc_md)).success is True
    assert create_calls[-1]["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
    gc_doc = tmp_path / "doc.txt"
    gc_doc.write_text("hi")
    assert asyncio.run(gc.send_document("spaces/AAA", str(gc_doc), "cap", metadata=strict_gc_md)).success is True
    assert create_calls[-1]["messageReplyOption"] == "REPLY_MESSAGE_OR_FAIL"
    gc._consume_typing_card_with_text.assert_not_awaited()

    # Non-strict preserves REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    gc._typing_messages.clear()
    asyncio.run(gc.send("spaces/AAA", "normal", metadata={"thread_id": "spaces/AAA/threads/pin"}))
    assert create_calls[-1]["messageReplyOption"] == "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"


def test_mattermost_off_mode_feishu_audio_teams_and_telegram_named_topic_strict(tmp_path):
    """Mattermost off-mode, Feishu audio 99992402, Teams reply/media, and Telegram named DM topic enforce strict_exact_thread."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.delivery import DeliveryRouter, DeliverySendError, DeliveryTarget, DeliveryTransport
    from gateway.config import GatewayConfig, PlatformConfig
    from plugins.platforms.mattermost.adapter import MattermostAdapter
    from plugins.platforms.feishu.adapter import FeishuAdapter
    from plugins.platforms.teams.adapter import TeamsAdapter

    # 1. Mattermost: reply_mode='off' still preserves root_id under strict_exact_thread
    mm = object.__new__(MattermostAdapter)
    mm._reply_mode = "off"
    mm._resolve_root_id = AsyncMock(side_effect=lambda cid: f"root:{cid}")
    seen_mm = []

    async def fake_mm_preserve(chat_id, payload, metadata):
        seen_mm.append((chat_id, dict(payload)))
        return {"id": "p1"}

    mm._post_preserving_thread = fake_mm_preserve
    asyncio.run(mm._post_message("ch1", "hi", None, {"thread_id": "t1", "strict_exact_thread": True}))
    assert seen_mm[-1][1].get("root_id") == "root:t1"
    asyncio.run(mm._post_message("ch1", "hi", None, {"thread_id": "t1"}))
    assert "root_id" not in seen_mm[-1][1]

    # 2. Feishu: audio 99992402 does NOT drop thread/metadata when strict_exact_thread=True
    fe = object.__new__(FeishuAdapter)
    fe.platform = Platform.FEISHU
    fe._domain_name = "feishu"
    audio_file = tmp_path / "voice.ogg"
    audio_file.write_bytes(b"OggS")
    fe._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(file=SimpleNamespace(create=object()))))
    fe._resolve_outbound_file_routing = lambda **_kw: ("opus", "audio")
    fe._build_file_upload_body = lambda **_kw: object()
    fe._build_file_upload_request = lambda _b: object()
    fe._run_blocking = AsyncMock(return_value={"file_key": "fk1"})
    fe._extract_response_field = lambda _r, _k: "fk1"
    fe._response_succeeded = lambda r: getattr(r, "code", 0) == 0
    fe._fetch_last_message_in_thread = AsyncMock(return_value=None)
    fe_send_calls = []

    async def fake_fe_send(**kw):
        fe_send_calls.append(dict(kw))
        return SimpleNamespace(code=99992402, msg="thread err")

    fe._feishu_send_with_retry = fake_fe_send
    fe._finalize_send_result = lambda r, _m: SimpleNamespace(success=False, error=str(r.code))
    fe_res = asyncio.run(fe._send_uploaded_file_message(
        chat_id="oc_1", file_path=str(audio_file), reply_to=None,
        metadata={"thread_id": "om_thr", "strict_exact_thread": True},
        outbound_message_type="audio",
    ))
    assert fe_res.success is False
    assert len(fe_send_calls) == 1
    assert all(c.get("metadata") is not None for c in fe_send_calls)

    # 3. Teams: uses reply() with pinned digit thread_id without flat fallback; rejects non-digit/zero/media
    tm = object.__new__(TeamsAdapter)
    tm.platform = Platform("teams")
    tm.format_message = lambda s: s
    tm.truncate_message = lambda s: [s]
    tm._remember_sent = lambda _r: None
    tm._app = SimpleNamespace(
        reply=AsyncMock(side_effect=RuntimeError("thread forbidden")),
        send=AsyncMock(side_effect=AssertionError("must not flat-send on strict_exact_thread")),
    )
    tm_res = asyncio.run(tm.send("19:chat", "hi", metadata={"thread_id": "1700123", "strict_exact_thread": True}))
    assert tm_res.success is False and tm_res.retryable is False
    tm._app.reply.assert_awaited_once_with("19:chat", "1700123", "hi")
    for bad_thread in ("label", "0"):
        bad_res = asyncio.run(tm.send("19:chat", "hi", metadata={"thread_id": bad_thread, "strict_exact_thread": True}))
        assert bad_res.success is False and bad_res.retryable is False
    tm._app.reply.assert_awaited_once()
    tm._app.send.assert_not_awaited()
    tm_media = asyncio.run(tm.send_document("19:chat", str(audio_file), metadata={"thread_id": "1700123", "strict_exact_thread": True}))
    assert tm_media.success is False and tm_media.retryable is False

    # 4. Telegram DeliveryRouter & scheduler media-only branch: strict_exact_thread refuses named private DM topic
    from cron import scheduler_delivery as sd
    router = DeliveryRouter(GatewayConfig(), {})
    t_adapter = SimpleNamespace(_ensure_dm_topic=AsyncMock(side_effect=AssertionError("must not create topic")))
    transport = DeliveryTransport(t_adapter, PlatformConfig(enabled=True), Platform.TELEGRAM)
    try:
        asyncio.run(router._deliver_to_platform(
            DeliveryTarget(platform=Platform.TELEGRAM, chat_id="12345", thread_id="named-topic", is_explicit=True),
            "hello",
            {"job_id": "j1", "strict_exact_thread": True},
            transport=transport,
        ))
        assert False, "expected DeliverySendError for named DM topic under strict_exact_thread"
    except DeliverySendError as exc:
        assert exc.send_retryable is False

    td_named = sd._TargetDelivery(
        job={"id": "j-named-media", "name": "named-media"},
        platform=Platform.TELEGRAM,
        platform_name="telegram",
        chat_id="12345",
        thread_id="named-topic",
        transport=transport,
        pconfig=PlatformConfig(enabled=True),
        runtime_adapter=t_adapter,
        target_adapters={Platform.TELEGRAM: t_adapter},
        config=GatewayConfig(),
        loop=SimpleNamespace(is_running=lambda: True),
        notify_delivery=True,
        origin={},
        origin_target=False,
        origin_user_id=None,
        is_dm_target=True,
        mirror_text="",
        mirror_this_target=False,
        in_channel_surface=False,
        inchannel_continuable=False,
        opened_thread_id=None,
        live_adapter_ready=True,
        exact_outbound_grant=True,
    )
    media_errs: list[str] = []
    assert sd._deliver_via_live_adapter(
        td_named,
        "",
        [str(audio_file)],
        target_errors=[],
        delivery_errors=media_errs,
        unverified_targets=[],
    ) is False
    assert td_named.live_retryable is False
    assert any("named Telegram DM topic" in e for e in media_errs)
    t_adapter._ensure_dm_topic.assert_not_awaited()
