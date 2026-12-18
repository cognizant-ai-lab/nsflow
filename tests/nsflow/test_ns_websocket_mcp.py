# Copyright © 2025 Cognizant Technology Solutions Corp, www.cognizant.com.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# END COPYRIGHT
"""
Tests for the MCP OAuth token-injection path in NsWebsocketUtils:

  * ``_normalize_mcp_url`` - URL canonicalization used only for matching.
  * ``get_network_mcp_urls`` - discovering the MCP URLs a network references.
  * ``inject_mcp_auth_headers`` - merging fresh Bearer tokens into sly_data,
    matching connections to referenced URLs by their normalized form.

The class' real ``__init__`` needs an active config registry and a live
WebSocket, so instances are built with ``__new__`` and only the few attributes
these methods touch are set. External dependencies (token storage, the OAuth
manager, the network loader) are patched.
"""

# pylint: disable=too-many-lines

import asyncio
import time
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import nsflow.backend.utils.agentutils.ns_websocket_utils as nw
import nsflow.backend.utils.mcp.mcp_oauth_manager as om

# pylint: disable=protected-access,invalid-name  # aliases of private methods under test, named like constants
NORM = nw.NsWebsocketUtils._normalize_mcp_url


REDACT = nw.NsWebsocketUtils.redact_sly_data_for_surface
MERGE = nw.NsWebsocketUtils._merge_user_sly_data
# pylint: enable=protected-access,invalid-name


def _utils(agent_name="net"):
    """Build a NsWebsocketUtils without running its heavy constructor."""
    inst = nw.NsWebsocketUtils.__new__(nw.NsWebsocketUtils)
    inst.agent_name = agent_name
    return inst


# --------------------------- _normalize_mcp_url --------------------------- #


def test_normalize_trailing_slash():
    """A trailing slash is normalized away."""
    assert NORM("https://api.example.com/mcp/") == NORM("https://api.example.com/mcp")


def test_normalize_host_case():
    """Host casing is normalized to lower case."""
    assert NORM("https://API.Example.COM/mcp") == NORM("https://api.example.com/mcp")


def test_normalize_strips_default_https_port():
    """The default HTTPS port :443 is stripped during normalization."""
    assert NORM("https://api.example.com:443/mcp") == NORM("https://api.example.com/mcp")


def test_normalize_strips_default_http_port():
    """The default HTTP port :80 is stripped during normalization."""
    assert NORM("http://api.example.com:80/mcp") == NORM("http://api.example.com/mcp")


def test_normalize_preserves_nondefault_port():
    """A non-default port identifies a distinct endpoint and is preserved."""
    # :8443 genuinely identifies a different endpoint and must not be folded away.
    assert NORM("https://api.example.com:8443/mcp") != NORM("https://api.example.com/mcp")


def test_normalize_different_host_differs():
    """Different hosts normalize to different values."""
    assert NORM("https://a.example.com/mcp") != NORM("https://b.example.com/mcp")


def test_normalize_preserves_query():
    """A query string is preserved during normalization."""
    assert NORM("https://api.example.com/mcp?v=1") != NORM("https://api.example.com/mcp")


def test_normalize_bad_input_falls_back_to_stripped_original():
    """A non-URL string normalizes to its stripped self."""
    # A non-URL string should simply normalize to itself (exact-string behavior).
    assert NORM("  not a url  ") == "not a url"


# --------------------------- get_network_mcp_urls --------------------------- #


def _patch_network(monkeypatch, *, config=None, raise_exc=None, network_none=False):
    fake_anu = MagicMock()
    if raise_exc is not None:
        fake_anu.return_value.get_agent_network.side_effect = raise_exc
    elif network_none:
        fake_anu.return_value.get_agent_network.return_value = None
    else:
        net = MagicMock()
        net.get_config.return_value = config
        fake_anu.return_value.get_agent_network.return_value = net
    monkeypatch.setattr(nw, "AgentNetworkUtils", fake_anu)


def test_get_urls_ignores_tool_refs_without_schema(monkeypatch):
    """Tool-referenced MCP URLs absent from the sly_data_schema need no auth and are not collected."""
    # MCP servers a network merely references (dict `url` or a bare string in a
    # `tools` list) but does NOT declare in its sly_data_schema need no auth, so
    # they are not collected - only the schema is the auth contract.
    config = {
        "tools": [
            {"name": "a", "url": "https://no-auth.example.com/mcp"},
            {"name": "b", "tools": ["https://also-no-auth.example.com/mcp", "helper"]},
        ]
    }
    _patch_network(monkeypatch, config=config)
    assert _utils().get_network_mcp_urls() == set()


def _schema_tool(url):
    """A front-man tool declaring an http_headers sly_data_schema for `url`."""
    return {
        "name": "front",
        "function": {
            "sly_data_schema": {
                "type": "object",
                "properties": {
                    "http_headers": {
                        "type": "object",
                        "properties": {url: {"type": "object"}},
                    }
                },
            }
        },
    }


def test_get_urls_from_sly_data_schema(monkeypatch):
    """http_headers property keys in the schema are collected as MCP URLs."""
    # The schema's http_headers properties keys are collected as MCP URLs.
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    assert _utils().get_network_mcp_urls() == {"https://api.githubcopilot.com/mcp"}


def test_get_urls_only_from_schema_not_tool_refs(monkeypatch):
    """Only schema-declared URLs are collected, not tool-referenced ones."""
    # Only the schema-declared URL is collected; a separate MCP url merely
    # referenced by a tool (and absent from the schema) is not.
    schema = _schema_tool("https://api.githubcopilot.com/mcp")
    config = {"tools": [schema, {"name": "getter", "url": "https://other.example.com/mcp"}]}
    _patch_network(monkeypatch, config=config)
    assert _utils().get_network_mcp_urls() == {"https://api.githubcopilot.com/mcp"}


def test_get_urls_tolerates_partial_schema(monkeypatch):
    """A malformed or partial sly_data_schema is skipped rather than raising."""
    # A malformed/partial sly_data_schema is skipped, not raised on.
    config = {
        "tools": [
            {"name": "a", "function": {"sly_data_schema": "not-a-dict"}},
            {"name": "b", "function": {"sly_data_schema": {"properties": {"http_headers": 5}}}},
            {"name": "c", "function": {}},
        ]
    }
    _patch_network(monkeypatch, config=config)
    assert _utils().get_network_mcp_urls() == set()


def test_get_urls_schema_key_with_preserved_hocon_quotes(monkeypatch):
    """A schema key carrying HOCON-preserved quotes is still collected."""
    # neuro-san's HOCON restorer preserves the surrounding quotes a URL key must
    # carry, so the parsed key is '"https://.../mcp"'. It must still be collected.
    config = {"tools": [_schema_tool('"https://api.githubcopilot.com/mcp"')]}
    _patch_network(monkeypatch, config=config)
    assert _utils().get_network_mcp_urls() == {"https://api.githubcopilot.com/mcp"}


def test_get_urls_ignores_schema_required_array(monkeypatch):
    """URLs appearing only in a sibling required array are not collected."""
    # Discovery collects the http_headers property keys, NOT URLs that only
    # appear in a sibling JSON-schema `required` array.
    tool = _schema_tool("https://declared.example.com/mcp")
    tool["function"]["sly_data_schema"]["properties"]["http_headers"]["required"] = [
        "https://only-in-required.example.com/mcp",
    ]
    _patch_network(monkeypatch, config={"tools": [tool]})
    assert _utils().get_network_mcp_urls() == {"https://declared.example.com/mcp"}


def test_get_urls_remote_or_missing_network_returns_none(monkeypatch):
    """An unreadable or remote network yields None for the caller fallback."""
    # get_agent_network raising (invalid/remote/unreadable) -> None (caller fallback).
    _patch_network(monkeypatch, raise_exc=FileNotFoundError("not local"))
    assert _utils().get_network_mcp_urls() is None


# --------------------------- collect_required_mcp_urls --------------------------- #


def _two_url_tool(url_a, url_b, required=None):
    """A front-man tool declaring two http_headers URLs, optionally with a required array."""
    tool = _schema_tool(url_a)
    http_headers = tool["function"]["sly_data_schema"]["properties"]["http_headers"]
    http_headers["properties"][url_b] = {"type": "object"}
    if required is not None:
        http_headers["required"] = required
    return tool


def test_required_defaults_to_all_declared(monkeypatch):
    """With no required array, every declared URL is required (backward-compatible)."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_network(monkeypatch, config={"tools": [_two_url_tool(url_a, url_b)]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a, url_b}


def test_required_honors_required_array(monkeypatch):
    """A required array narrows gating to its URLs, while injection still sees both."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_network(monkeypatch, config={"tools": [_two_url_tool(url_a, url_b, required=[url_a])]})
    # Only the required URL gates...
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a}
    # ...but both are still injection targets (opportunistic auth for the optional one).
    assert _utils().get_network_mcp_urls() == {url_a, url_b}


def test_required_empty_array_requires_nothing(monkeypatch):
    """An empty required array makes every declared URL optional (gate nothing)."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_network(monkeypatch, config={"tools": [_two_url_tool(url_a, url_b, required=[])]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == set()
    assert _utils().get_network_mcp_urls() == {url_a, url_b}


def test_required_ignores_undeclared_entry(monkeypatch):
    """A required URL not declared under properties is ignored (nothing to inject for it)."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    tool = _two_url_tool(url_a, url_b, required=[url_a, "https://ghost.example.com/mcp"])
    _patch_network(monkeypatch, config={"tools": [tool]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a}


def test_required_matches_normalized(monkeypatch):
    """A required entry differing only cosmetically from its properties key still gates."""
    # properties key has no trailing slash; required lists the trailing-slash
    # form. Matching normalizes both, and the declared (canonical) form gates.
    declared = "https://a.example.com/mcp"
    tool = _two_url_tool(declared, "https://b.example.com/mcp", required=["https://A.example.com/mcp/"])
    _patch_network(monkeypatch, config={"tools": [tool]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {declared}


def test_required_non_list_gates_all(monkeypatch):
    """A malformed (non-list) required value falls back to gating on all declared URLs."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_network(monkeypatch, config={"tools": [_two_url_tool(url_a, url_b, required="oops")]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a, url_b}


def test_required_all_unmatched_gates_all(monkeypatch):
    """A non-empty required array that matches no declared URL fails closed (gate on all)."""
    # Every required entry is a typo / wrong URL, so none match declared. Rather
    # than silently gating nothing, fall back to requiring all declared URLs -
    # only an explicit `required: []` opts out of gating.
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    tool = _two_url_tool(url_a, url_b, required=["https://typo.example.com/mcp"])
    _patch_network(monkeypatch, config={"tools": [tool]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a, url_b}


def test_required_is_per_tool(monkeypatch):
    """A tool without a required array still gates on all its URLs even if another tool narrows."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    narrowed = _two_url_tool(url_a, url_b, required=[url_a])
    default = _schema_tool("https://c.example.com/mcp")
    _patch_network(monkeypatch, config={"tools": [narrowed, default]})
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") == {url_a, "https://c.example.com/mcp"}


def test_required_none_when_network_unreadable(monkeypatch):
    """An unreadable network yields None so the caller does not gate on it."""
    _patch_network(monkeypatch, raise_exc=FileNotFoundError("remote"))
    assert nw.NsWebsocketUtils.collect_required_mcp_urls("net") is None


# --------------------------- missing_mcp_connections --------------------------- #


def _patch_connections(monkeypatch, urls, reauth_urls=()):
    """Stub stored connections: ``urls`` are usable, ``reauth_urls`` are marked needs_reauth."""
    connections = [{"server_url": u, "needs_reauth": False} for u in urls]
    connections += [{"server_url": u, "needs_reauth": True} for u in reauth_urls]
    monkeypatch.setattr(
        nw.FileTokenStorage,
        "list_connections",
        MagicMock(return_value=connections),
    )


def test_missing_mcp_connections_reports_unconnected(monkeypatch):
    """Only required MCP URLs without a connection are reported as missing."""
    # One required MCP URL is connected and one is not; only the unconnected one is reported.
    tool = _schema_tool("https://api.githubcopilot.com/mcp")
    tool["function"]["sly_data_schema"]["properties"]["http_headers"]["properties"][
        "https://connected.example.com/mcp"
    ] = {"type": "object"}
    _patch_network(monkeypatch, config={"tools": [tool]})
    _patch_connections(monkeypatch, ["https://connected.example.com/mcp"])
    assert nw.NsWebsocketUtils.missing_mcp_connections("net") == ["https://api.githubcopilot.com/mcp"]


def test_missing_mcp_connections_skips_optional_url(monkeypatch):
    """A declared-but-not-required URL with no connection does not gate the network."""
    # `required` lists only url_a, so an unconnected url_b (optional - it may
    # authenticate another way, or need no auth) must NOT be reported as missing.
    url_a, url_b = "https://required.example.com/mcp", "https://optional.example.com/mcp"
    tool = _two_url_tool(url_a, url_b, required=[url_a])
    _patch_network(monkeypatch, config={"tools": [tool]})
    _patch_connections(monkeypatch, [])  # neither is connected
    assert nw.NsWebsocketUtils.missing_mcp_connections("net") == [url_a]


def test_missing_mcp_connections_matches_normalized(monkeypatch):
    """A connection stored with a trailing slash satisfies the requirement."""
    # A connection stored with a trailing slash still satisfies the requirement.
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    _patch_connections(monkeypatch, ["https://api.githubcopilot.com/mcp/"])
    assert nw.NsWebsocketUtils.missing_mcp_connections("net") == []


def test_missing_mcp_connections_none_when_network_unreadable(monkeypatch):
    """An unreadable network yields None instead of a missing list."""
    _patch_network(monkeypatch, raise_exc=FileNotFoundError("remote"))
    assert nw.NsWebsocketUtils.missing_mcp_connections("net") is None


def test_missing_mcp_connections_treats_needs_reauth_as_missing(monkeypatch):
    """A connection whose refresh failed gates exactly like a never-connected server."""
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    _patch_connections(monkeypatch, [], reauth_urls=["https://api.githubcopilot.com/mcp"])
    assert nw.NsWebsocketUtils.missing_mcp_connections("net") == ["https://api.githubcopilot.com/mcp"]


def test_mcp_connection_gaps_reports_reauth_subset(monkeypatch):
    """gaps distinguishes first-time connects from expired connections to reconnect."""
    tool = _schema_tool("https://expired.example.com/mcp")
    tool["function"]["sly_data_schema"]["properties"]["http_headers"]["properties"]["https://new.example.com/mcp"] = {
        "type": "object"
    }
    _patch_network(monkeypatch, config={"tools": [tool]})
    _patch_connections(monkeypatch, [], reauth_urls=["https://expired.example.com/mcp"])
    gaps = nw.NsWebsocketUtils.mcp_connection_gaps("net")
    assert gaps == {
        "missing": ["https://expired.example.com/mcp", "https://new.example.com/mcp"],
        "needs_reauth": ["https://expired.example.com/mcp"],
    }


def test_gaps_fresh_refreshes_stored_urls(monkeypatch):
    """
    mcp_connection_gaps_fresh runs get_fresh_token for each required URL that
    has a stored connection - keyed by the STORED url (normalized match),
    exactly like injection, so a cosmetic trailing-slash difference still hits
    the right token-store entry - then reports the gaps.
    """
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    _patch_connections(monkeypatch, ["https://api.githubcopilot.com/mcp/"])
    get_token = AsyncMock(return_value="Bearer tok")
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)

    gaps = asyncio.run(nw.NsWebsocketUtils.mcp_connection_gaps_fresh("net"))

    get_token.assert_awaited_once_with("https://api.githubcopilot.com/mcp/")
    assert gaps == {"missing": [], "needs_reauth": []}


def test_gaps_fresh_skips_marked_connections(monkeypatch):
    """
    A connection already marked needs_reauth is not re-probed on selection
    (only a reconnect can recover it; re-probing would stall the gate on a dead
    server every time) - it is reported straight from the stored state.
    """
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    _patch_connections(monkeypatch, [], reauth_urls=["https://api.githubcopilot.com/mcp"])
    get_token = AsyncMock()
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)

    gaps = asyncio.run(nw.NsWebsocketUtils.mcp_connection_gaps_fresh("net"))

    get_token.assert_not_awaited()
    assert gaps == {
        "missing": ["https://api.githubcopilot.com/mcp"],
        "needs_reauth": ["https://api.githubcopilot.com/mcp"],
    }


def test_gaps_fresh_tolerates_refresh_errors(monkeypatch):
    """A get_fresh_token failure must not break the gate - gaps still compute."""
    config = {"tools": [_schema_tool("https://api.githubcopilot.com/mcp")]}
    _patch_network(monkeypatch, config=config)
    _patch_connections(monkeypatch, ["https://api.githubcopilot.com/mcp"])
    get_token = AsyncMock(side_effect=RuntimeError("disk full"))
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)

    gaps = asyncio.run(nw.NsWebsocketUtils.mcp_connection_gaps_fresh("net"))

    assert gaps == {"missing": [], "needs_reauth": []}


# ----------------- inject_mcp_auth_headers: Agent Network Designer ----------------- #


def test_designer_injects_all_connected_tokens(monkeypatch):
    """
    The Agent Network Designer gets every connected MCP token - even ones its own
    sly_data_schema does not declare - so it can offer them when generating
    networks. It must not scope them via get_network_mcp_urls.
    """
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_connections(monkeypatch, [url_a, url_b])
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", AsyncMock(return_value="Bearer tok"))
    inst = _utils(agent_name=nw.AGENT_NETWORK_DESIGNER_NAME)
    # A scoped schema result would drop url_b; the designer branch must ignore it.
    inst.get_network_mcp_urls = MagicMock(return_value={url_a})

    sly_data = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly_data))

    assert sly_data["http_headers"] == {
        url_a: {"Authorization": "Bearer tok"},
        url_b: {"Authorization": "Bearer tok"},
    }
    inst.get_network_mcp_urls.assert_not_called()


def test_non_designer_injection_stays_schema_scoped(monkeypatch):
    """A normal network only gets tokens for the URLs its sly_data_schema declares."""
    url_a, url_b = "https://a.example.com/mcp", "https://b.example.com/mcp"
    _patch_connections(monkeypatch, [url_a, url_b])
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", AsyncMock(return_value="Bearer tok"))
    inst = _utils(agent_name="net")
    inst.get_network_mcp_urls = MagicMock(return_value={url_a})  # only url_a is declared

    sly_data = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly_data))

    assert sly_data["http_headers"] == {url_a: {"Authorization": "Bearer tok"}}


def test_designer_skips_needs_reauth_connections(monkeypatch):
    """
    The designer's inject-all path still honors the needs_reauth filter: a
    connection whose refresh already failed definitively is not injected, so
    inject-all never means inject-broken.
    """
    good, dead = "https://good.example.com/mcp", "https://dead.example.com/mcp"
    _patch_connections(monkeypatch, [good], reauth_urls=[dead])
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", AsyncMock(return_value="Bearer tok"))
    inst = _utils(agent_name=nw.AGENT_NETWORK_DESIGNER_NAME)

    sly_data = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly_data))

    assert sly_data["http_headers"] == {good: {"Authorization": "Bearer tok"}}


def test_designer_preserves_user_supplied_authorization(monkeypatch):
    """
    The designer's inject-all path leaves a user-supplied Authorization untouched
    (never overwriting it with a freshly fetched token) while still injecting the
    other connected servers.
    """
    url_user, url_auto = "https://user.example.com/mcp", "https://auto.example.com/mcp"
    _patch_connections(monkeypatch, [url_user, url_auto])
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", AsyncMock(return_value="Bearer fresh"))
    inst = _utils(agent_name=nw.AGENT_NETWORK_DESIGNER_NAME)

    sly_data = {"http_headers": {url_user: {"Authorization": "Bearer user-token"}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly_data))

    assert sly_data["http_headers"][url_user] == {"Authorization": "Bearer user-token"}
    assert sly_data["http_headers"][url_auto] == {"Authorization": "Bearer fresh"}


def test_gaps_fresh_none_when_network_unreadable(monkeypatch):
    """An unreadable network yields None (caller reports nothing missing)."""
    _patch_network(monkeypatch, raise_exc=FileNotFoundError("remote"))
    assert asyncio.run(nw.NsWebsocketUtils.mcp_connection_gaps_fresh("net")) is None


def test_get_urls_network_none_returns_none(monkeypatch):
    """A None agent network yields None from get_network_mcp_urls."""
    _patch_network(monkeypatch, network_none=True)
    assert _utils().get_network_mcp_urls() is None


# --------------------------- inject_mcp_auth_headers --------------------------- #


def _patch_injection(monkeypatch, *, connections, referenced, token="Bearer tok", get_token=None):
    """
    Patch storage list, the network's referenced URLs, and the token fetch.

    ``get_token`` overrides the default constant-token AsyncMock with a custom
    coroutine when a test needs URL-dependent behavior (hang, raise, count).
    """
    monkeypatch.setattr(
        nw.FileTokenStorage,
        "list_connections",
        MagicMock(return_value=[{"server_url": u} for u in connections]),
    )
    if get_token is None:
        get_token = AsyncMock(return_value=token)
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)
    inst = _utils()
    inst.get_network_mcp_urls = lambda: (None if referenced is None else set(referenced))
    return inst, get_token


def test_inject_exact_match(monkeypatch):
    """An exactly matching connection injects a Bearer header and fetches the token."""
    url = "https://api.example.com/mcp"
    inst, get_token = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly["http_headers"][url] == {"Authorization": "Bearer tok"}
    get_token.assert_awaited_once_with(url)


def test_inject_trailing_slash_mismatch(monkeypatch):
    """The header is keyed by the referenced URL while the token is fetched by the stored URL."""
    stored = "https://api.example.com/mcp"
    referenced = "https://api.example.com/mcp/"  # network uses the trailing-slash form
    inst, get_token = _patch_injection(monkeypatch, connections=[stored], referenced=[referenced])
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    # Header is keyed by the URL the NETWORK references (what the adapter looks up)...
    assert referenced in sly["http_headers"]
    assert stored not in sly["http_headers"]
    # ...but the token is fetched using the STORED connection URL.
    get_token.assert_awaited_once_with(stored)


def test_inject_skips_needs_reauth_connections(monkeypatch):
    """A connection marked needs_reauth is neither probed nor injected."""
    url = "https://api.example.com/mcp"
    monkeypatch.setattr(
        nw.FileTokenStorage,
        "list_connections",
        MagicMock(return_value=[{"server_url": url, "needs_reauth": True}]),
    )
    get_token = AsyncMock(return_value="Bearer tok")
    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)
    inst = _utils()
    inst.get_network_mcp_urls = lambda: {url}
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly == {}  # pylint: disable=use-implicit-booleaness-not-comparison  # assert dict is exactly empty
    get_token.assert_not_awaited()


def test_inject_no_match_does_nothing(monkeypatch):
    """No matching connection means no header is injected and no token fetched."""
    inst, get_token = _patch_injection(
        monkeypatch,
        connections=["https://connected.example.com/mcp"],
        referenced=["https://other.example.com/mcp"],
    )
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly == {}  # pylint: disable=use-implicit-booleaness-not-comparison  # assert dict is exactly empty
    get_token.assert_not_awaited()


def test_inject_fallback_injects_all_connections(monkeypatch):
    """When referenced URLs are unknown, every connection is injected."""
    # referenced is None (HOCON not locally readable) -> inject every connection.
    conns = ["https://a.example.com/mcp", "https://b.example.com/mcp"]
    inst, _ = _patch_injection(monkeypatch, connections=conns, referenced=None)
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert set(sly["http_headers"]) == set(conns)


def test_inject_preserves_user_authorization(monkeypatch):
    """A user-supplied Authorization header is never overwritten."""
    url = "https://api.example.com/mcp"
    inst, get_token = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {"http_headers": {url: {"Authorization": "Bearer user-token"}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    # User-supplied Authorization wins; we never fetch/overwrite.
    assert sly["http_headers"][url]["Authorization"] == "Bearer user-token"
    get_token.assert_not_awaited()


def test_inject_no_token_available_skips(monkeypatch):
    """A None token (needs re-auth) results in nothing injected."""
    url = "https://api.example.com/mcp"
    inst, _ = _patch_injection(monkeypatch, connections=[url], referenced=[url], token=None)
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    # get_fresh_token returned None (expired/needs re-auth) -> nothing injected.
    assert sly.get("http_headers", {}) == {}


def test_inject_coerces_non_dict_http_headers(monkeypatch):
    """A non-dict http_headers value is coerced to a dict before injection."""
    url = "https://api.example.com/mcp"
    inst, _ = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {"http_headers": "oops-not-a-dict"}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert isinstance(sly["http_headers"], dict)
    # inject_mcp_auth_headers coerces the str to a dict in place (asserted above);
    # pylint still infers the original str literal here, so the index check is a false positive.
    assert sly["http_headers"][url] == {"Authorization": "Bearer tok"}  # pylint: disable=invalid-sequence-index


def test_inject_no_connections_returns_early(monkeypatch):
    """With no connections, injection returns early without fetching a token."""
    inst, get_token = _patch_injection(monkeypatch, connections=[], referenced=["https://x/mcp"])
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly == {}  # pylint: disable=use-implicit-booleaness-not-comparison  # assert dict is exactly empty
    get_token.assert_not_awaited()


def test_inject_preserves_other_existing_headers(monkeypatch):
    """An existing unrelated header on the URL is merged, not clobbered."""
    url = "https://api.example.com/mcp"
    inst, _ = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    # An unrelated header dict already on this URL should be merged, not clobbered.
    sly = {"http_headers": {url: {"X-Custom": "keep-me"}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly["http_headers"][url]["X-Custom"] == "keep-me"
    assert sly["http_headers"][url]["Authorization"] == "Bearer tok"


def test_inject_respects_lowercase_user_authorization(monkeypatch):
    """A user 'authorization' (any casing) wins; we don't override or duplicate it."""
    url = "https://api.example.com/mcp"
    inst, get_token = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {"http_headers": {url: {"authorization": "Bearer user-token"}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly["http_headers"][url] == {"authorization": "Bearer user-token"}
    get_token.assert_not_awaited()


def test_inject_replaces_differently_cased_sentinel_without_duplicate(monkeypatch):
    """A redacted sentinel under odd casing is replaced and not left as a duplicate."""
    url = "https://api.example.com/mcp"
    inst, get_token = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {"http_headers": {url: {"authorization": nw.REDACTED_VALUE}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    headers = sly["http_headers"][url]
    # Exactly one Authorization header, canonical casing, real token.
    assert headers == {"Authorization": "Bearer tok"}
    get_token.assert_awaited_once_with(url)


def test_inject_ignores_redaction_sentinel(monkeypatch):
    """A round-tripped redacted Authorization is replaced with a fresh token.

    The UI can echo back a previously surfaced (masked) sly_data. The sentinel
    must not be treated as a real user-supplied token and sent to the agent.
    """
    url = "https://api.example.com/mcp"
    inst, get_token = _patch_injection(monkeypatch, connections=[url], referenced=[url])
    sly = {"http_headers": {url: {"Authorization": nw.REDACTED_VALUE}}}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    assert sly["http_headers"][url]["Authorization"] == "Bearer tok"
    get_token.assert_awaited_once_with(url)


def test_inject_hung_fetch_is_bounded_and_others_still_inject(monkeypatch):
    """
    A hung token fetch stops being waited on at TOKEN_FETCH_TIMEOUT_SECONDS
    instead of stalling the chat message, and it only forfeits its own token -
    the other server's token is still injected (#255).
    """
    url_hang, url_fast = "https://hang.example.com/mcp", "https://fast.example.com/mcp"

    async def get_token(url):
        if url == url_hang:
            await asyncio.sleep(10)  # would stall the old sequential, unbounded loop
        return "Bearer tok"

    inst, _ = _patch_injection(
        monkeypatch, connections=[url_hang, url_fast], referenced=[url_hang, url_fast], get_token=get_token
    )
    monkeypatch.setattr(om, "TOKEN_FETCH_TIMEOUT_SECONDS", 0.05)

    sly = {}
    start = time.monotonic()
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    elapsed = time.monotonic() - start

    assert sly["http_headers"] == {url_fast: {"Authorization": "Bearer tok"}}
    assert elapsed < 5  # bounded by the (patched) timeout, not the 10s hang


def test_inject_timeout_does_not_cancel_fetch(monkeypatch):
    """
    Giving up the wait must NOT cancel the fetch itself: cancelling a silent
    refresh mid-flight can burn a rotation provider's single-use refresh token
    before the rotated one is persisted, and can cancel the storage write
    mid-flight. The abandoned fetch runs to completion in the background.
    """
    url = "https://slow.example.com/mcp"
    events = []

    async def get_token(_url):
        try:
            await asyncio.sleep(0.2)  # outlives the 0.05s wait budget below
        except asyncio.CancelledError:
            events.append("cancelled")
            raise
        events.append("completed")
        return "Bearer tok"

    inst, _ = _patch_injection(monkeypatch, connections=[url], referenced=[url], get_token=get_token)
    monkeypatch.setattr(om, "TOKEN_FETCH_TIMEOUT_SECONDS", 0.05)

    async def main():
        sly = {}
        await inst.inject_mcp_auth_headers(sly)
        assert sly["http_headers"] == {}  # nothing resolved within the wait budget
        await asyncio.sleep(0.5)  # keep the loop alive for the abandoned fetch

    asyncio.run(main())
    assert events == ["completed"]  # finished in the background, never cancelled


def test_bounded_fetch_coalesces_concurrent_callers(monkeypatch):
    """
    Concurrent bounded fetches for the same URL share ONE in-flight task, each
    caller waiting with its own budget. Without coalescing, every caller would
    spawn another task queued on the same per-server refresh lock - each
    holding a fetch-semaphore slot - so a few messages against one hung server
    would starve every other server's fetches and grow an abandoned backlog.
    """
    url = "https://hang.example.com/mcp"
    calls = {"n": 0}

    async def get_token(_url):
        calls["n"] += 1
        if calls["n"] == 1:
            await asyncio.sleep(0.2)  # outlives both callers' 0.05s wait budgets
        return "Bearer tok"

    monkeypatch.setattr(nw.mcp_oauth_manager, "get_fresh_token", get_token)
    monkeypatch.setattr(om, "TOKEN_FETCH_TIMEOUT_SECONDS", 0.05)

    async def main():
        results = await asyncio.gather(
            nw.mcp_oauth_manager.get_fresh_token_bounded(url),
            nw.mcp_oauth_manager.get_fresh_token_bounded(url),
        )
        assert results == [None, None]  # both callers gave up waiting
        await asyncio.sleep(0.5)  # let the shared background fetch finish
        # A later call after completion starts a FRESH fetch (no stale reuse).
        assert await nw.mcp_oauth_manager.get_fresh_token_bounded(url) == "Bearer tok"

    asyncio.run(main())
    assert calls["n"] == 2  # 1 shared by the two concurrent callers + 1 fresh


def test_inject_fetches_tokens_concurrently(monkeypatch):
    """
    Token fetches for multiple targets overlap instead of running one-by-one,
    so per-server latency does not accumulate across connections (#255).
    """
    urls = [f"https://s{i}.example.com/mcp" for i in range(3)]  # under the concurrency cap
    in_flight = {"now": 0, "max": 0}

    async def get_token(_url):
        in_flight["now"] += 1
        in_flight["max"] = max(in_flight["max"], in_flight["now"])
        await asyncio.sleep(0.01)
        in_flight["now"] -= 1
        return "Bearer tok"

    inst, _ = _patch_injection(monkeypatch, connections=urls, referenced=urls, get_token=get_token)

    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))

    assert in_flight["max"] == len(urls)  # all fetches were in flight together
    assert set(sly["http_headers"]) == set(urls)


def test_inject_concurrent_fetches_capped(monkeypatch):
    """
    The fetch fan-out is capped at MAX_CONCURRENT_TOKEN_FETCHES so a pile of
    simultaneously expired tokens can't stampede every auth server at once;
    the queued fetches still run and inject once a slot frees up.
    """
    urls = [f"https://s{i}.example.com/mcp" for i in range(om.MAX_CONCURRENT_TOKEN_FETCHES + 2)]
    in_flight = {"now": 0, "max": 0}

    async def get_token(_url):
        in_flight["now"] += 1
        in_flight["max"] = max(in_flight["max"], in_flight["now"])
        await asyncio.sleep(0.01)
        in_flight["now"] -= 1
        return "Bearer tok"

    inst, _ = _patch_injection(monkeypatch, connections=urls, referenced=urls, get_token=get_token)

    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))

    assert in_flight["max"] == om.MAX_CONCURRENT_TOKEN_FETCHES
    assert set(sly["http_headers"]) == set(urls)  # the queued fetches were not dropped


def test_inject_one_failing_fetch_does_not_break_others(monkeypatch):
    """
    An exception from one server's fetch is contained to that server; the other
    token is still injected. (Under the old sequential loop, the exception
    aborted the entire injection via the outer catch-all.)
    """
    url_bad, url_good = "https://bad.example.com/mcp", "https://good.example.com/mcp"

    async def get_token(url):
        if url == url_bad:
            raise RuntimeError("refresh exploded")
        return "Bearer tok"

    inst, _ = _patch_injection(
        monkeypatch, connections=[url_bad, url_good], referenced=[url_bad, url_good], get_token=get_token
    )

    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))

    assert sly["http_headers"] == {url_good: {"Authorization": "Bearer tok"}}


def test_inject_recheck_keeps_user_auth_added_during_fetch(monkeypatch):
    """
    A user Authorization merged into the shared sly_data WHILE the token fetch
    is in flight wins: the second pass re-checks the live headers right before
    writing instead of trusting its pre-fetch snapshot, so a concurrent
    handler's merge (reconnect, second tab) is never clobbered.
    """
    url = "https://api.example.com/mcp"
    sly = {}

    async def get_token(_url):
        # Simulate another handler on the same session merging user sly_data
        # while this injection awaits the fetch.
        MERGE(sly, {"http_headers": {url: {"Authorization": "Bearer user-tok", "X-Api-Key": "k"}}})
        return "Bearer fetched"

    inst, _ = _patch_injection(monkeypatch, connections=[url], referenced=[url], get_token=get_token)
    asyncio.run(inst.inject_mcp_auth_headers(sly))

    # The user's headers survive; the fetched token is discarded for this URL.
    assert sly["http_headers"][url] == {"Authorization": "Bearer user-tok", "X-Api-Key": "k"}


def test_inject_shared_connection_fetched_once(monkeypatch):
    """Two referenced URL forms resolving to one stored connection fetch its token once."""
    stored = "https://api.example.com/mcp"
    ref_a, ref_b = "https://api.example.com/mcp", "https://api.example.com/mcp/"
    inst, get_token = _patch_injection(monkeypatch, connections=[stored], referenced=[ref_a, ref_b])
    sly = {}
    asyncio.run(inst.inject_mcp_auth_headers(sly))
    # Both referenced forms get the header, but the shared connection is only probed once.
    assert sly["http_headers"][ref_a] == {"Authorization": "Bearer tok"}
    assert sly["http_headers"][ref_b] == {"Authorization": "Bearer tok"}
    get_token.assert_awaited_once_with(stored)


# --------------------------- redact_sly_data_for_surface --------------------------- #


def test_redact_masks_authorization():
    """The Authorization header is masked while non-sensitive headers are kept."""
    url = "https://api.example.com/mcp"
    sly = {"http_headers": {url: {"Authorization": "Bearer secret-tok", "X-Custom": "ok"}}}
    out = REDACT(sly)
    assert out["http_headers"][url]["Authorization"] == nw.REDACTED_VALUE
    # Non-sensitive headers are left intact.
    assert out["http_headers"][url]["X-Custom"] == "ok"


def test_redact_masks_other_credential_headers():
    """Cookie and X-Api-Key headers are masked while benign headers are kept."""
    url = "https://api.example.com/mcp"
    sly = {"http_headers": {url: {"Cookie": "s=1", "X-Api-Key": "k", "Accept": "application/json"}}}
    out = REDACT(sly)
    assert out["http_headers"][url]["Cookie"] == nw.REDACTED_VALUE
    assert out["http_headers"][url]["X-Api-Key"] == nw.REDACTED_VALUE
    assert out["http_headers"][url]["Accept"] == "application/json"


def test_redact_does_not_mutate_original():
    """Redaction returns a copy and leaves the original live token intact."""
    url = "https://api.example.com/mcp"
    sly = {"http_headers": {url: {"Authorization": "Bearer secret-tok"}}, "other": 1}
    out = REDACT(sly)
    # Original still holds the live token (it stays in the backend request path).
    assert sly["http_headers"][url]["Authorization"] == "Bearer secret-tok"
    assert out is not sly
    assert out["other"] == 1


def test_redact_leaves_non_header_sly_data_unchanged():
    """sly_data without http_headers is returned unchanged."""
    sly = {"user_id": "u1", "config": {"k": "v"}}
    out = REDACT(sly)
    assert out == sly


def test_redact_handles_missing_or_bad_http_headers():
    """Missing or malformed http_headers are handled without raising."""
    # No http_headers key -> returned unchanged.
    assert REDACT({"user_id": "u1"}) == {"user_id": "u1"}
    # A non-dict (malformed) http_headers could itself be/contain a secret, so the
    # whole value is masked rather than surfaced verbatim.
    assert REDACT({"http_headers": "oops"}) == {"http_headers": nw.REDACTED_VALUE}
    # Non-dict sly_data is returned as-is.
    assert REDACT("not-a-dict") == "not-a-dict"


def test_redact_tolerates_non_string_header_key():
    """A non-string header key must not raise (.lower()); its value is left as-is."""
    url = "https://api.example.com/mcp"
    sly = {"http_headers": {url: {1: "weird", "Authorization": "Bearer secret"}}}
    out = REDACT(sly)
    assert out["http_headers"][url][1] == "weird"
    assert out["http_headers"][url]["Authorization"] == nw.REDACTED_VALUE


# --------------------------- _merge_user_sly_data --------------------------- #


def test_merge_redacted_sentinel_does_not_clobber_real_secret():
    """A round-tripped ***redacted*** must not overwrite the retained real value."""
    url = "https://api.example.com/mcp"
    state = {"http_headers": {url: {"Authorization": "Bearer real", "Cookie": "s=1"}}}
    incoming = {"http_headers": {url: {"Authorization": nw.REDACTED_VALUE, "Cookie": nw.REDACTED_VALUE}}}
    MERGE(state, incoming)
    assert state["http_headers"][url]["Authorization"] == "Bearer real"
    assert state["http_headers"][url]["Cookie"] == "s=1"


def test_merge_real_user_value_overwrites():
    """A genuine (non-sentinel) user value still updates the stored header."""
    url = "https://api.example.com/mcp"
    state = {"http_headers": {url: {"Authorization": "Bearer old"}}}
    incoming = {"http_headers": {url: {"Authorization": "Bearer new"}}}
    MERGE(state, incoming)
    assert state["http_headers"][url]["Authorization"] == "Bearer new"


def test_merge_sentinel_not_added_when_no_existing_value():
    """A redacted sentinel for a header with no stored value is dropped, not added."""
    url = "https://api.example.com/mcp"
    state = {"http_headers": {url: {}}}
    incoming = {"http_headers": {url: {"Authorization": nw.REDACTED_VALUE}}}
    MERGE(state, incoming)
    assert "Authorization" not in state["http_headers"][url]


def test_merge_preserves_headers_for_other_urls():
    """Deep-merge: incoming headers for one URL don't wipe another URL's headers."""
    a, b = "https://a/mcp", "https://b/mcp"
    state = {"http_headers": {a: {"Authorization": "Bearer a"}}}
    incoming = {"http_headers": {b: {"X-Custom": "v"}}}
    MERGE(state, incoming)
    assert state["http_headers"][a]["Authorization"] == "Bearer a"
    assert state["http_headers"][b]["X-Custom"] == "v"


def test_merge_non_http_headers_keys_replace_as_before():
    """Non-http_headers keys keep plain shallow-replace semantics."""
    state = {"user_id": "old", "http_headers": {}}
    MERGE(state, {"user_id": "new", "extra": 1})
    assert state["user_id"] == "new"
    assert state["extra"] == 1


def test_merge_ignores_non_dict_incoming():
    """A non-dict incoming value leaves the merge state unchanged."""
    state = {"user_id": "u1"}
    MERGE(state, "not-a-dict")
    assert state == {"user_id": "u1"}
