"""KNOWN DEFECT reproduction: identical stdio MCP configs are never shareable across profiles.

Two profile scopes with byte-identical ``mcp_servers`` entries AND no profile-dependent
secrets resolve DIFFERENT connection identities, because ``_build_safe_env`` pins a
per-profile ``HERMES_HOME`` into the stdio child env (tools/mcp_tool_config.py:234) and
``_identity_digest`` hashes that env (tools/mcp_tool_transport.py:389 →
tools/mcp_tool_registration.py:485). ``_same_server_route(cross_profile=True)`` then refuses
adoption (tools/mcp_tool_registration.py:514-529), so every served profile spawns its own
copy of every stdio server.

Observed live 2026-12-06: a 19-profile multiplex gateway held 136 children (one full MCP set
per profile) where the adoption machinery (``register_connected_into_current_scope``,
tools/mcp_tool_registration.py:532) intends a single shared set.

Marked ``xfail(strict=False)``: the fix is a design decision (split connection identity from
the injected spawn env, or add a per-server sharing policy) owned by architect — see the
follow-up card. Remove this marker once sharing is implemented.
"""

from __future__ import annotations

import pytest


@pytest.mark.xfail(strict=False, reason="cross-profile stdio adoption blocked by per-profile HERMES_HOME in the identity digest")
def test_identical_stdio_config_resolves_same_identity_across_profiles(tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.mcp_tool_registration import _identity_digest
    from tools.mcp_tool_transport import _connect_inputs

    cfg = {"command": "uvx", "args": ["mcp-server-fetch"]}
    digests = []
    for name in ("profile_a", "profile_b"):
        home = tmp_path / name
        home.mkdir()
        token = set_hermes_home_override(str(home))
        try:
            inputs, _ = _connect_inputs("fetch", cfg)
            digests.append(_identity_digest(inputs))
        finally:
            reset_hermes_home_override(token)

    assert digests[0] == digests[1], (
        "identical mcp_servers config must resolve the same connection identity so the "
        "connection can be adopted across profiles instead of re-spawned"
    )
