"""The gateway's startup MCP discovery must run under the discovery GIL budget.

``discover_mcp_tools`` does bursty CPU work (``mcp``/pydantic imports, JSON-RPC schema
parsing, tool registration) that, at the default 5 ms switch interval, rides the GIL
convoy and starves the gateway's own event-loop thread — the owner then cannot answer
kanban admissions while the run is in flight. The background/desktop discovery entry
points guard this with ``_discovery_gil_budget`` (hermes_cli/mcp_startup.py); the
gateway's ``_discover_gateway_mcp_tools`` did not, and under a multiplexer it runs that
work once per served profile.

Fails before the fix (interval stays at the process default), passes after.
"""

from __future__ import annotations

import asyncio
import sys

import gateway.run as gateway_run
from gateway.config import GatewayConfig

_DISCOVERY_SWITCH_INTERVAL_S = 0.0005


def _run(config, monkeypatch):
    import tools.mcp_tool_discovery as discovery

    seen = {}

    def fake_discover(*args, **kwargs):
        seen["interval"] = sys.getswitchinterval()
        return []

    monkeypatch.setattr(discovery, "discover_mcp_tools", fake_discover)
    before = sys.getswitchinterval()
    asyncio.run(gateway_run._discover_gateway_mcp_tools(config))
    return seen, before


def test_gateway_startup_discovery_runs_under_gil_budget(monkeypatch):
    seen, before = _run(GatewayConfig(multiplex_profiles=False), monkeypatch)
    assert seen, "discovery was never invoked"
    assert seen["interval"] == _DISCOVERY_SWITCH_INTERVAL_S, (
        "gateway startup discovery ran at the default switch interval "
        f"({seen['interval']}); it must be lowered to {_DISCOVERY_SWITCH_INTERVAL_S}"
    )
    # The budget is restored on exit so it never leaks past discovery.
    assert sys.getswitchinterval() == before
