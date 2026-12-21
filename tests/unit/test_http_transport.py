"""Cover the HTTP endpoint that serves MCP to other devices.

`mailctl mcp serve --http` opens an HTTP server. A LaunchAgent keeps it
running, and `mailctl mcp install tailscale` puts it on the Tailscale network
so an iPhone or an iPad can reach this Mac's mail. It is the only part of
MailCTL that listens on a socket other machines can dial, so its front door
matters more than anything else here: a bearer token, an Origin check and a
Host check, in `MCPHTTPHandler._gate`.

These tests start the real server on 127.0.0.1 on a port the kernel picks,
and drive it with real HTTP requests. The command executor is replaced, so
no test reads mail, but the handler, the gate, the framing and the status
codes are the shipped ones.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from mailctl.mcp import HTTP_AGENT_LABEL, HTTP_DEFAULT_PORT, SERVER_NAME
from mailctl.mcp import http_transport as ht
from mailctl.mcp.jsonrpc import (
    HEADER_MISMATCH,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    MISSING_CLIENT_CAPABILITY,
    PARSE_ERROR,
    UNSUPPORTED_PROTOCOL_VERSION,
)
from mailctl.mcp.protocol import (
    CLIENT_CAPABILITIES_META,
    LATEST_LEGACY_VERSION,
    MODERN_VERSION,
    PROTOCOL_VERSION_META,
)

TOKEN = "test-token-value"


class FakeExecutor:
    """Stands in for the real one, which would run mailctl against real mail."""

    def __init__(self):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def call_tool(self, spec, arguments, **_kwargs):
        self.calls.append((spec.name, arguments))
        return {
            "tool": spec.name,
            "succeeded": True,
            "exitCode": 0,
            "result": {"rows": []},
            "durationSeconds": 0.001,
        }

    def close(self):
        self.closed = True


class Endpoint:
    """A running server plus the helpers to talk to it."""

    def __init__(self, server: ht.MCPHTTPServer):
        self.server = server
        self.host, self.port = server.server_address[0], server.server_address[1]
        self.executor: FakeExecutor = server.executor

    def url(self, path: str = "/") -> str:
        return f"http://{self.host}:{self.port}{path}"

    def request(
        self,
        path: str = "/",
        *,
        method: str = "POST",
        body: Any = None,
        token: str | None = TOKEN,
        headers: dict[str, str] | None = None,
        drop: tuple[str, ...] = (),
    ) -> tuple[int, dict[str, str], Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.url(path), data=data, method=method)
        if token is not None:
            request.add_header("Authorization", f"Bearer {token}")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        for key in drop:
            request.remove_header(key)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read()
                return response.status, dict(response.headers), _maybe_json(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, dict(exc.headers), _maybe_json(raw)

    def legacy(self, message: Any, **kwargs) -> tuple[int, dict[str, str], Any]:
        return self.request(body=message, **kwargs)

    def modern(self, method: str, params: dict[str, Any] | None = None, *, request_id: Any = 1, **kwargs):
        params = dict(params or {})
        params["_meta"] = {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: {}}
        headers = {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method}
        if method == "tools/call":
            headers["Mcp-Name"] = params.get("name", "")
        headers.update(kwargs.pop("headers", None) or {})
        body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        return self.request(body=body, headers=headers, **kwargs)


def _maybe_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return raw.decode("utf-8", "replace")


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.delenv("MAILCTL_MCP_DEBUG", raising=False)
    server = ht.MCPHTTPServer(("127.0.0.1", 0), token=TOKEN, executor=FakeExecutor())
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield Endpoint(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- the front door ----------------------------------------------------------


def test_health_needs_no_token(endpoint):
    status, _, payload = endpoint.request("/health", method="GET", token=None)
    assert status == 200
    assert payload["ok"] is True
    assert payload["name"] == SERVER_NAME
    assert payload["transport"] == "streamable-http"
    assert MODERN_VERSION in payload["protocolVersions"]


def test_a_get_on_the_mcp_path_needs_a_token_and_offers_no_stream(endpoint):
    """Tailscale delivers GET https://<mac>/mailctl as GET /; it used to answer 200 without a token."""
    status, _, _ = endpoint.request("/", method="GET", token=None)
    assert status == 401
    status, headers, _ = endpoint.request("/", method="GET")
    assert status == 405 and headers["Allow"] == "POST, DELETE"
    assert endpoint.request("/mailctl/health", method="GET", token=None)[0] == 200


def test_a_post_without_a_token_is_refused(endpoint):
    status, headers, payload = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
    assert status == 401
    assert headers["WWW-Authenticate"] == f'Bearer realm="{SERVER_NAME}"'
    assert payload["error"]["code"] == INVALID_REQUEST


def test_a_post_with_the_wrong_token_is_refused(endpoint):
    status, _, _ = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="not-the-token")
    assert status == 401


def test_a_token_that_only_starts_right_is_refused(endpoint):
    status, _, _ = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=TOKEN[:-1])
    assert status == 401


def test_a_token_with_extra_characters_is_refused(endpoint):
    status, _, _ = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=TOKEN + "x")
    assert status == 401


def test_a_scheme_other_than_bearer_is_refused(endpoint):
    status, _, _ = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=None,
        headers={"Authorization": f"Basic {TOKEN}"},
    )
    assert status == 401


def test_bearer_is_matched_without_regard_to_case(endpoint):
    status, _, _ = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=None,
        headers={"Authorization": f"BEARER {TOKEN}"},
    )
    assert status == 200


def test_a_browser_origin_is_refused(endpoint):
    # The Origin and Host checks are what stops a web page on another site
    # from driving this endpoint through the person's browser.
    status, _, payload = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Origin": "https://evil.example"},
    )
    assert status == 403
    assert payload["error"]["message"] == "Origin not allowed"


def test_a_loopback_origin_is_allowed(endpoint):
    status, _, _ = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Origin": "http://localhost:3000"},
    )
    assert status == 200


def test_the_literal_origin_null_is_allowed(endpoint):
    status, _, _ = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": "null"})
    assert status == 200


def test_a_host_header_for_somewhere_else_is_refused(endpoint):
    status, _, payload = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Host": "attacker.example"},
    )
    assert status == 403
    assert payload["error"]["message"] == "Host not allowed"


def test_the_origin_check_runs_before_the_token_check(endpoint):
    # A caller from a disallowed origin is told 403, not 401: it is refused
    # whether or not it also holds a token.
    status, _, _ = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        token=None,
        headers={"Origin": "https://evil.example"},
    )
    assert status == 403


def test_a_get_other_than_health_still_needs_a_token(endpoint):
    status, _, _ = endpoint.request("/stream", method="GET", token=None)
    assert status == 401


def test_a_get_on_another_path_says_to_post(endpoint):
    status, headers, payload = endpoint.request("/stream", method="GET")
    assert status == 405
    assert headers["Allow"] == "POST, DELETE"
    assert "use POST" in payload["error"]["message"]


# --- how a host is read out of a header ---------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://localhost:3000", "localhost"),
        ("https://Example.COM", "example.com"),
        ("127.0.0.1:7365", "127.0.0.1"),
        ("127.0.0.1", "127.0.0.1"),
        ("[::1]:7365", "::1"),
        ("http://[::1]:7365", "::1"),
        ("  my-mac.example.ts.net  ", "my-mac.example.ts.net"),
        ("", ""),
        (None, ""),
    ],
)
def test_host_of(value, expected):
    assert ht.host_of(value) == expected


def test_allowed_hosts_always_include_loopback():
    assert ht.LOOPBACK_HOSTS <= ht.allowed_hosts_for({})


def test_allowed_hosts_pick_up_the_tailscale_name_and_addresses():
    hosts = ht.allowed_hosts_for({"tailscale": {"hostname": "My-Mac.example.ts.net", "ips": ["100.64.0.1"]}})
    assert "my-mac.example.ts.net" in hosts
    assert "100.64.0.1" in hosts


def test_allowed_hosts_pick_up_extras():
    assert "studio.local" in ht.allowed_hosts_for({"allowedHosts": ["Studio.local"]})


def test_allowed_hosts_ignore_a_tailscale_key_that_is_not_a_mapping():
    assert ht.allowed_hosts_for({"tailscale": "yes"}) == ht.LOOPBACK_HOSTS


# --- bodies -------------------------------------------------------------------


def test_a_body_that_is_not_json_is_a_parse_error(endpoint):
    request = urllib.request.Request(endpoint.url("/"), data=b"{not json", method="POST")
    request.add_header("Authorization", f"Bearer {TOKEN}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status, payload = response.status, _maybe_json(response.read())
    except urllib.error.HTTPError as exc:
        status, payload = exc.code, _maybe_json(exc.read())
    assert status == 400
    assert payload["error"]["code"] == PARSE_ERROR


def test_an_oversized_body_is_refused_before_it_is_read(endpoint):
    # Content-Length alone is enough to refuse: the body is never read.
    request = urllib.request.Request(endpoint.url("/"), data=b"{}", method="POST")
    request.add_header("Authorization", f"Bearer {TOKEN}")
    request.add_header("Content-Length", str(ht.HTTP_MAX_BODY + 1))
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.read()
    assert status == 413


# --- the legacy protocol ---------------------------------------------------------


def test_initialize_hands_back_a_session(endpoint):
    status, headers, payload = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": LATEST_LEGACY_VERSION}}
    )
    assert status == 200
    assert headers["Mcp-Session-Id"]
    assert payload["result"]["serverInfo"]["name"] == SERVER_NAME
    assert headers["MCP-Protocol-Version"] == LATEST_LEGACY_VERSION


def test_a_session_survives_the_next_request(endpoint):
    _, headers, _ = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": LATEST_LEGACY_VERSION}}
    )
    session = headers["Mcp-Session-Id"]
    status, _, payload = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers={"Mcp-Session-Id": session}
    )
    assert status == 200
    assert [tool["name"] for tool in payload["result"]["tools"]]


def test_an_unknown_session_is_told_to_initialize_again(endpoint):
    status, _, payload = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 2, "method": "ping"}, headers={"Mcp-Session-Id": "0" * 32}
    )
    assert status == 404
    assert "initialize again" in payload["error"]["message"]


def test_a_request_without_a_session_still_works(endpoint):
    status, _, payload = endpoint.legacy({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert status == 200 and payload["result"] == {}


def test_delete_ends_a_session(endpoint):
    _, headers, _ = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": LATEST_LEGACY_VERSION}}
    )
    session = headers["Mcp-Session-Id"]
    status, _, _ = endpoint.request(method="DELETE", headers={"Mcp-Session-Id": session})
    assert status == 200
    status, _, _ = endpoint.legacy({"jsonrpc": "2.0", "id": 2, "method": "ping"}, headers={"Mcp-Session-Id": session})
    assert status == 404


def test_deleting_a_session_twice_is_a_404(endpoint):
    _, headers, _ = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": LATEST_LEGACY_VERSION}}
    )
    session = headers["Mcp-Session-Id"]
    endpoint.request(method="DELETE", headers={"Mcp-Session-Id": session})
    status, _, _ = endpoint.request(method="DELETE", headers={"Mcp-Session-Id": session})
    assert status == 404


def test_delete_without_a_session_id_says_to_post(endpoint):
    status, headers, _ = endpoint.request(method="DELETE")
    assert status == 405
    assert headers["Allow"] == "POST"


def test_delete_without_a_token_is_refused(endpoint):
    status, _, _ = endpoint.request(method="DELETE", token=None)
    assert status == 401


def test_an_unsupported_protocol_version_is_named(endpoint):
    status, _, payload = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"MCP-Protocol-Version": "1999-01-01"}
    )
    assert status == 400
    assert payload["error"]["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert payload["error"]["data"]["requested"] == "1999-01-01"


def test_a_notification_is_accepted_with_no_body(endpoint):
    status, _, payload = endpoint.legacy({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert status == 202
    assert payload is None


def test_an_unknown_method_is_a_404(endpoint):
    status, _, payload = endpoint.legacy({"jsonrpc": "2.0", "id": 1, "method": "nope/nope"})
    assert status == 200  # legacy replies carry the error in the body
    assert payload["error"]["code"] == METHOD_NOT_FOUND


def test_a_batch_is_refused_on_a_version_that_forbids_it(endpoint):
    status, _, payload = endpoint.legacy([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert status == 400
    assert "batches are not accepted" in payload["error"]["message"]


def test_a_batch_is_allowed_on_a_version_that_permits_it(endpoint):
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    status, _, payload = endpoint.legacy(batch)
    assert status == 200
    assert [item["id"] for item in payload] == [1, 2]


def test_a_batch_of_only_notifications_is_accepted_with_no_body(endpoint):
    _, headers, _ = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
    )
    status, _, payload = endpoint.legacy(
        [{"jsonrpc": "2.0", "method": "notifications/initialized"}],
        headers={"Mcp-Session-Id": headers["Mcp-Session-Id"]},
    )
    assert (status, payload) == (202, None)


def test_what_one_sessionless_batch_negotiates_does_not_reach_the_next_caller(endpoint):
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    assert endpoint.legacy(batch)[0] == 200
    # The old protocol allowed batches. A caller that negotiated nothing gets the
    # current rules, and the current version header, whoever came before.
    assert endpoint.legacy([{"jsonrpc": "2.0", "id": 3, "method": "ping"}])[0] == 400
    _, headers, _ = endpoint.legacy({"jsonrpc": "2.0", "id": 4, "method": "ping"})
    assert headers["MCP-Protocol-Version"] != "2024-11-05"


def test_a_legacy_tools_call_reaches_the_executor(endpoint):
    status, _, payload = endpoint.legacy(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "mailctl_accounts", "arguments": {}}}
    )
    assert status == 200
    assert payload["result"]["isError"] is False
    assert endpoint.executor.calls[0][0] == "mailctl_accounts"


# --- the modern protocol ------------------------------------------------------------


def test_a_modern_request_answers_with_the_modern_version(endpoint):
    status, headers, payload = endpoint.modern("ping")
    assert status == 200
    assert headers["MCP-Protocol-Version"] == MODERN_VERSION
    assert payload["result"] is not None


def test_modern_headers_cannot_produce_a_legacy_reply(endpoint):
    status, _, payload = endpoint.request(
        body={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {CLIENT_CAPABILITIES_META: {}}}},
        headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "ping"},
    )
    assert status == 400
    assert "protocolVersion" in payload["error"]["message"]


def test_a_modern_reply_is_wrapped_and_a_legacy_one_is_not(endpoint):
    _, _, modern = endpoint.modern("ping")
    assert modern["result"]["resultType"] == "complete"
    _, _, legacy = endpoint.legacy({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert legacy["result"] == {}


def test_a_modern_request_needs_both_meta_keys(endpoint):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "ping",
        "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}},
    }
    status, _, payload = endpoint.request(
        body=body, headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "ping"}
    )
    assert status == 400
    assert CLIENT_CAPABILITIES_META in payload["error"]["message"]


def test_a_modern_request_needs_the_version_header(endpoint):
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}}}
    status, _, payload = endpoint.request(body=body, headers={"Mcp-Method": "ping"})
    assert status == 400
    assert payload["error"]["code"] == HEADER_MISMATCH
    assert "MCP-Protocol-Version header is required" in payload["error"]["message"]


def test_a_version_header_that_contradicts_the_body_is_refused(endpoint):
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}}}
    status, _, payload = endpoint.request(
        body=body, headers={"MCP-Protocol-Version": "2026-01-01", "Mcp-Method": "ping"}
    )
    assert status == 400
    assert payload["error"]["code"] == HEADER_MISMATCH


def test_a_modern_request_needs_the_method_header(endpoint):
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}}}
    status, _, payload = endpoint.request(body=body, headers={"MCP-Protocol-Version": MODERN_VERSION})
    assert status == 400
    assert "Mcp-Method header is required" in payload["error"]["message"]


def test_a_method_header_that_contradicts_the_body_is_refused(endpoint):
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}}}
    status, _, payload = endpoint.request(
        body=body, headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/list"}
    )
    assert status == 400
    assert payload["error"]["code"] == HEADER_MISMATCH


def test_a_modern_tools_call_needs_the_name_header(endpoint):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "mailctl_accounts", "arguments": {}, "_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}},
    }
    status, _, payload = endpoint.request(
        body=body, headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "tools/call"}
    )
    assert status == 400
    assert "Mcp-Name header is required" in payload["error"]["message"]


def test_a_name_header_that_contradicts_the_body_is_refused(endpoint):
    status, _, payload = endpoint.modern(
        "tools/call",
        {"name": "mailctl_accounts", "arguments": {}},
        headers={"Mcp-Name": "mailctl_inbox"},
    )
    assert status == 400
    assert payload["error"]["code"] == HEADER_MISMATCH
    assert endpoint.executor.calls == []


def test_a_base64_name_header_is_decoded_before_it_is_compared(endpoint):
    import base64

    encoded = "=?base64?" + base64.b64encode(b"mailctl_accounts").decode() + "?="
    status, _, _ = endpoint.modern(
        "tools/call", {"name": "mailctl_accounts", "arguments": {}}, headers={"Mcp-Name": encoded}
    )
    assert status == 200
    assert endpoint.executor.calls[0][0] == "mailctl_accounts"


def test_a_broken_base64_name_header_is_compared_as_written(endpoint):
    status, _, payload = endpoint.modern(
        "tools/call", {"name": "mailctl_accounts", "arguments": {}}, headers={"Mcp-Name": "=?base64?!!!!?="}
    )
    assert status == 400
    assert payload["error"]["code"] == HEADER_MISMATCH


def test_a_modern_tools_call_reaches_the_executor(endpoint):
    status, _, payload = endpoint.modern("tools/call", {"name": "mailctl_accounts", "arguments": {}})
    assert status == 200
    assert payload["result"]["structuredContent"]["tool"] == "mailctl_accounts"


def test_the_skill_is_served_with_the_headers_a_client_sends(endpoint):
    """`skills/*` carry no Mcp-Name; a modern `resources/read` names its URI."""
    uri = "skill://mailctl/SKILL.md"
    status, _, listed = endpoint.modern("skills/list")
    assert status == 200
    _, _, got = endpoint.modern("skills/get", {"uri": uri})
    assert listed["result"]["skills"] == [got["result"]["skill"]]
    status, _, read = endpoint.modern("resources/read", {"uri": uri}, headers={"Mcp-Name": uri})
    assert status == 200
    assert read["result"]["contents"][0]["uri"] == uri
    status, _, missing = endpoint.modern("skills/get", {"uri": "skill://nope/SKILL.md"})
    assert (status, missing["error"]["code"]) == (400, -32602)


def test_an_unknown_modern_method_is_a_404(endpoint):
    status, _, payload = endpoint.modern("nope/nope")
    assert status == 404
    assert payload["error"]["code"] == METHOD_NOT_FOUND


def test_a_modern_notification_is_accepted_with_no_body(endpoint):
    body = {
        "jsonrpc": "2.0",
        "method": "notifications/initialized",
        "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}},
    }
    status, _, payload = endpoint.request(
        body=body,
        headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "notifications/initialized"},
    )
    assert status == 202 and payload is None


def test_a_modern_batch_is_refused(endpoint):
    status, _, payload = endpoint.request(
        body=[{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION}}}],
        headers={"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": "ping"},
    )
    # A list has no _meta, so it takes the legacy path and is refused there.
    assert status == 400
    assert payload["error"]["code"] == INVALID_REQUEST


def test_initialize_is_refused_on_the_modern_protocol(endpoint):
    status, _, payload = endpoint.modern("initialize", {"protocolVersion": MODERN_VERSION})
    assert status == 404
    assert "legacy method" in payload["error"]["message"]


# --- which HTTP status an error code becomes ------------------------------------------


@pytest.mark.parametrize(
    ("code", "status"),
    [
        (METHOD_NOT_FOUND, 404),
        (INVALID_REQUEST, 400),
        (PARSE_ERROR, 400),
        (HEADER_MISMATCH, 400),
        (MISSING_CLIENT_CAPABILITY, 400),
        (UNSUPPORTED_PROTOCOL_VERSION, 400),
        (-32603, 500),
        (-1, 500),
    ],
)
def test_http_status_for_error(code, status):
    assert ht._http_status_for_error(code) == status


# --- the stored endpoint config -------------------------------------------------------


@pytest.fixture
def config_path(tmp_path):
    return tmp_path / "mcp-http.json"


def test_ensure_writes_a_config_only_the_owner_can_read(config_path):
    config = ht.ensure_http_config(path=config_path)
    assert config["host"] == "127.0.0.1"
    assert config["port"] == HTTP_DEFAULT_PORT
    assert len(config["token"]) >= 32
    assert config_path.stat().st_mode & 0o777 == 0o600


def test_ensure_keeps_the_token_it_already_made(config_path):
    first = ht.ensure_http_config(path=config_path)
    second = ht.ensure_http_config(path=config_path)
    assert first["token"] == second["token"]
    assert first["createdAt"] == second["createdAt"]


def test_ensure_can_move_the_port(config_path):
    ht.ensure_http_config(path=config_path)
    assert ht.ensure_http_config(port=9999, path=config_path)["port"] == 9999


def test_rotating_replaces_the_token_and_dates_it(config_path):
    before = ht.ensure_http_config(path=config_path)["token"]
    rotated = ht.rotate_http_token(path=config_path)
    assert rotated["token"] != before
    assert rotated["rotatedAt"]
    assert ht.load_http_config(config_path)["token"] == rotated["token"]


def test_a_missing_config_reads_as_nothing(config_path):
    assert ht.load_http_config(config_path) is None


def test_a_config_that_will_not_parse_reads_as_nothing(config_path):
    config_path.write_text("{oops", encoding="utf-8")
    assert ht.load_http_config(config_path) is None


def test_a_config_without_a_token_reads_as_nothing(config_path):
    config_path.write_text(json.dumps({"host": "127.0.0.1"}), encoding="utf-8")
    assert ht.load_http_config(config_path) is None


def test_a_config_with_an_empty_token_reads_as_nothing(config_path):
    config_path.write_text(json.dumps({"token": ""}), encoding="utf-8")
    assert ht.load_http_config(config_path) is None


def test_a_config_that_is_a_list_reads_as_nothing(config_path):
    config_path.write_text("[]", encoding="utf-8")
    assert ht.load_http_config(config_path) is None


def test_the_default_config_lives_under_the_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILCTL_CONFIG_DIR", str(tmp_path / "cfg"))
    assert ht.http_config_path() == tmp_path / "cfg" / ht.HTTP_CONFIG_FILENAME


def test_saving_replaces_the_file_rather_than_appending(config_path):
    ht.save_http_config({"token": "a" * 40, "note": "first"}, config_path)
    ht.save_http_config({"token": "b" * 40}, config_path)
    assert "note" not in json.loads(config_path.read_text())


# --- small helpers ----------------------------------------------------------------------




def test_health_reports_a_live_endpoint(endpoint):
    report = ht.http_health({"host": endpoint.host, "port": endpoint.port, "token": TOKEN}, timeout=5)
    assert report["ok"] is True
    assert report["url"].endswith("/health")


def test_health_refuses_a_squatter_that_answers_like_mailctl(endpoint):
    """Another account could bind the port first and collect the tokens Tailscale forwards.

    It answered /health with ok and the name, and status said "serving". A
    server without this config's token cannot answer the nonce.
    """
    report = ht.http_health({"host": endpoint.host, "port": endpoint.port, "token": "a-different-token"}, timeout=5)
    assert report["ok"] is False and "could not prove" in report["error"]
    status, _, payload = endpoint.request("/health?nonce=" + "n" * 32, method="GET", token=None)
    assert status == 200 and payload["proof"] == ht.health_proof(TOKEN, "n" * 32)
    assert TOKEN not in json.dumps(payload)


def test_health_closes_its_connection_and_ignores_a_body(endpoint):
    import socket

    with socket.create_connection((endpoint.host, endpoint.port), timeout=5) as sock:
        sock.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 5\r\n\r\nhello")
        raw = b""
        while chunk := sock.recv(4096):
            raw += chunk
    assert raw.startswith(b"HTTP/1.1 200 ") and b"Connection: close" in raw
    assert raw.count(b"HTTP/1.1") == 1, "the body was not read as a second request"


def test_slow_connections_cannot_hold_every_slot(endpoint, monkeypatch):
    """32 connections sending a byte every few seconds used to lock the endpoint, no token needed."""
    import socket
    import threading
    import time

    assert ht.HTTP_HEADER_TIMEOUT <= 5, "before the token, a connection gets seconds, not minutes"
    monkeypatch.setattr(ht, "HTTP_HEADER_TIMEOUT", 0.5)  # The same rule, faster.
    slow = [socket.create_connection((endpoint.host, endpoint.port), timeout=5) for _ in range(ht.MCPHTTPServer.max_connections)]
    stop = threading.Event()

    def trickle() -> None:  # Each read arrives well inside the per-read timeout.
        while not stop.wait(0.1):
            for sock in slow:
                try:
                    sock.send(b"G")
                except OSError:
                    pass

    sender = threading.Thread(target=trickle, daemon=True)
    sender.start()
    try:
        time.sleep(1.5)
        status, _, _ = endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert status == 200
    finally:
        stop.set()
        sender.join()
        for sock in slow:
            sock.close()


def test_an_authenticated_request_gets_the_long_timeout(endpoint, monkeypatch):
    seen: list = []
    real = ht.MCPHTTPHandler._gate

    def gate(self):
        ok = real(self)
        seen.append(self.connection.gettimeout())
        return ok

    monkeypatch.setattr(ht.MCPHTTPHandler, "_gate", gate)
    assert endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 200
    assert endpoint.request(body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="wrong")[0] == 401
    assert seen == [ht.HTTP_REQUEST_TIMEOUT, ht.HTTP_HEADER_TIMEOUT]


def test_health_reports_a_closed_port():
    report = ht.http_health({"host": "127.0.0.1", "port": 1}, timeout=2)
    assert report["ok"] is False
    assert report["error"]


# --- the LaunchAgent that keeps the endpoint running ---------------------------------------


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    directory = tmp_path / "LaunchAgents"
    directory.mkdir()
    monkeypatch.setenv("MAILCTL_LAUNCH_AGENT_DIR", str(directory))
    monkeypatch.setenv("HOME", str(tmp_path))
    return directory


def test_the_plist_runs_the_launcher_with_http(agent_dir, monkeypatch):
    monkeypatch.setenv("MAILCTL_CONFIG_DIR", "/Users/someone/settings")
    plist = ht.http_agent_plist(Path("/Users/someone/bin/mailctl"))
    # launchd passes none of the user's environment. Without this the service made its own token.
    assert plist["EnvironmentVariables"]["MAILCTL_CONFIG_DIR"] == "/Users/someone/settings"
    assert plist["Label"] == HTTP_AGENT_LABEL
    assert plist["ProgramArguments"] == ["/Users/someone/bin/mailctl", "mcp", "serve", "--http"]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    assert plist["EnvironmentVariables"]["MAILCTL_SKIP_ONBOARD"] == "1"


def test_the_plist_path_follows_the_override(agent_dir):
    assert ht.http_agent_plist_path() == agent_dir / f"{HTTP_AGENT_LABEL}.plist"


def test_installing_writes_the_plist_and_loads_it(agent_dir, monkeypatch):
    loaded: list[tuple[str, Path]] = []
    monkeypatch.setattr(ht.launch_agents, "bootstrap", lambda label, path: loaded.append((label, path)))
    result = ht.install_http_agent(Path("/Users/someone/bin/mailctl"))
    assert result["ok"] is True
    plist = ht.http_agent_plist_path()
    assert plist.is_file() and plist.stat().st_mode & 0o777 == 0o644
    assert loaded == [(HTTP_AGENT_LABEL, plist)]

    import plistlib

    loaded_plist = plistlib.loads(plist.read_bytes())
    assert loaded_plist["Label"] == HTTP_AGENT_LABEL
    assert loaded_plist["Umask"] == 0o077
    assert ht.http_agent_log_path().stat().st_mode & 0o777 == 0o600


def test_installing_makes_an_existing_log_private(agent_dir, monkeypatch):
    monkeypatch.setattr(ht.launch_agents, "bootstrap", lambda label, path: None)
    log = ht.http_agent_log_path()
    log.parent.mkdir(parents=True)
    log.write_text("earlier\n")
    log.chmod(0o644)
    assert ht.install_http_agent(Path("/Users/someone/bin/mailctl"))["ok"] is True
    assert log.stat().st_mode & 0o777 == 0o600 and log.read_text() == "earlier\n"


def test_installing_does_not_write_through_a_planted_link(agent_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(ht.launch_agents, "bootstrap", lambda label, path: pytest.fail("loaded"))
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    ht.http_agent_plist_path().symlink_to(victim)
    result = ht.install_http_agent(Path("/Users/someone/bin/mailctl"))
    assert result["ok"] is False and victim.read_text() == "keep"


def test_installing_reports_a_launchctl_failure(agent_dir, monkeypatch):
    def boom(label, path):
        raise ht.launch_agents.LaunchAgentError("bootstrap refused")

    monkeypatch.setattr(ht.launch_agents, "bootstrap", boom)
    result = ht.install_http_agent(Path("/Users/someone/bin/mailctl"))
    assert result["ok"] is False
    assert result["error"] == "bootstrap refused"


def test_removing_unloads_and_deletes_the_plist(agent_dir, monkeypatch):
    monkeypatch.setattr(ht.launch_agents, "bootstrap", lambda label, path: None)
    unloaded: list[str] = []
    monkeypatch.setattr(ht.launch_agents, "bootout", unloaded.append)
    monkeypatch.setattr(ht, "http_agent_status", lambda: {"loaded": False})
    ht.install_http_agent(Path("/Users/someone/bin/mailctl"))
    result = ht.remove_http_agent()
    assert result["removed"] is True
    assert unloaded == [HTTP_AGENT_LABEL]
    assert not ht.http_agent_plist_path().exists()


def test_removing_a_missing_agent_is_not_an_error(agent_dir, monkeypatch):
    monkeypatch.setattr(ht.launch_agents, "bootout", lambda label: None)
    monkeypatch.setattr(ht, "http_agent_status", lambda: {"loaded": False})
    result = ht.remove_http_agent()
    assert result["ok"] is True and result["removed"] is False


def test_removing_an_agent_launchd_will_not_stop_keeps_its_plist(agent_dir, monkeypatch):
    """It used to ignore bootout, delete the plist and answer ok while the job kept serving."""
    monkeypatch.setattr(ht.launch_agents, "bootstrap", lambda label, path: None)
    monkeypatch.setattr(ht.launch_agents, "bootout", lambda label: None)
    monkeypatch.setattr(ht, "http_agent_status", lambda: {"loaded": True})
    monkeypatch.setattr(ht.time, "sleep", lambda seconds: None)
    ht.install_http_agent(Path("/Users/someone/bin/mailctl"))
    result = ht.remove_http_agent()
    assert result["ok"] is False and "did not stop" in result["error"]
    assert ht.http_agent_plist_path().exists()


def test_status_reads_launchctl(agent_dir, monkeypatch):
    import subprocess

    monkeypatch.setattr(
        ht.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "state = running\npid = 412\n", "")
    )
    status = ht.http_agent_status()
    assert status["loaded"] is True and status["running"] is True


def test_status_reports_a_loaded_agent_with_no_process(agent_dir, monkeypatch):
    import subprocess

    monkeypatch.setattr(ht.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "state = waiting\n", ""))
    status = ht.http_agent_status()
    assert status["loaded"] is True and status["running"] is False


def test_status_reports_an_agent_launchctl_does_not_know(agent_dir, monkeypatch):
    import subprocess

    monkeypatch.setattr(ht.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a[0], 113, "", ""))
    status = ht.http_agent_status()
    assert status["loaded"] is False and status["installed"] is False


def test_status_survives_launchctl_being_unreachable(agent_dir, monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("launchctl missing")

    monkeypatch.setattr(ht.subprocess, "run", boom)
    assert ht.http_agent_status()["loaded"] is False




# --- the two paths urllib cannot reach --------------------------------------------


def test_a_content_length_that_is_not_a_number_is_refused(endpoint):
    # urllib will not send a malformed Content-Length, so this one is written
    # onto the socket by hand.
    import socket

    with socket.create_connection((endpoint.host, endpoint.port), timeout=5) as sock:
        sock.sendall(
            b"POST / HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer " + TOKEN.encode() + b"\r\n"
            b"Content-Length: banana\r\n"
            b"\r\n"
        )
        sock.settimeout(10)
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
        head, _, rest = raw.partition(b"\r\n\r\n")
        # The body can arrive in a later segment than the headers, so read on
        # until Content-Length is satisfied rather than taking whatever the
        # first recv happened to carry.
        declared = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                declared = int(line.split(b":", 1)[1])
        while len(rest) < declared:
            chunk = sock.recv(4096)
            if not chunk:
                break
            rest += chunk
    assert head.startswith(b"HTTP/1.1 400 ")
    assert b"Invalid Content-Length" in rest


def test_serve_http_binds_the_configured_port_and_closes_the_executor(monkeypatch):
    import socket
    import time

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    made: list[ht.MCPHTTPServer] = []
    real = ht.MCPHTTPServer

    class Recorded(real):
        def __init__(self, address, **kwargs):
            super().__init__(address, executor=FakeExecutor(), **{k: v for k, v in kwargs.items() if k != "executor"})
            made.append(self)

    monkeypatch.setattr(ht, "MCPHTTPServer", Recorded)

    result: list[int] = []
    thread = threading.Thread(
        target=lambda: result.append(ht.serve_http({"host": "127.0.0.1", "port": port, "token": TOKEN})),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not made and time.monotonic() < deadline:
        time.sleep(0.01)
    assert made, "the server never started"
    # The server reads its token from the config file each time; there is none here.
    assert ht.http_health({"host": "127.0.0.1", "port": port, "token": TOKEN}, timeout=5)["ok"] is False
    ht.save_http_config({"token": TOKEN})
    assert ht.http_health({"host": "127.0.0.1", "port": port, "token": TOKEN}, timeout=5)["ok"] is True
    made[0].shutdown()
    thread.join(timeout=5)
    assert result == [0]
    assert made[0].executor.closed is True


def raw_request(endpoint, headers):
    import socket
    with socket.create_connection((endpoint.host, endpoint.port), timeout=2) as connection:
        connection.sendall((f"POST / HTTP/1.1\r\nHost: localhost\r\n{headers}\r\n\r\n").encode())
        return connection.recv(8192).split(b"\r\n", 1)[0]


def test_authentication_does_not_wait_for_a_body(endpoint):
    assert b"401" in raw_request(endpoint, "Content-Length: 100000")


@pytest.mark.parametrize("framing", ["Content-Length: -1", "Content-Length: 2\r\nContent-Length: 3", "Transfer-Encoding: chunked", "Content-Length: +3"])
def test_ambiguous_body_framing_is_rejected_without_reading(endpoint, framing):
    assert b"400" in raw_request(endpoint, f"Authorization: Bearer {TOKEN}\r\n{framing}")


def test_rotation_revokes_the_old_token_without_restart(endpoint, tmp_path):
    path = tmp_path / "endpoint.json"
    ht.save_http_config({"token": TOKEN}, path)
    endpoint.server.token_path = path
    assert endpoint.legacy({"jsonrpc": "2.0", "id": 1, "method": "ping"})[0] == 200
    rotated = ht.rotate_http_token(path)
    assert endpoint.legacy({"jsonrpc": "2.0", "id": 2, "method": "ping"})[0] == 401
    assert endpoint.legacy({"jsonrpc": "2.0", "id": 3, "method": "ping"}, token=rotated["token"])[0] == 200
    path.unlink()
    assert endpoint.legacy({"jsonrpc": "2.0", "id": 4, "method": "ping"}, token=rotated["token"])[0] == 401


def test_sessions_are_bounded_and_expire(endpoint):
    server = endpoint.server
    server.max_sessions = 2
    old, _ = server.new_session()
    server.new_session()
    server.new_session()
    assert len(server._sessions) == 2
    assert server.session(old) is None
    last, _ = server.new_session()
    server.session_idle_seconds = 0
    assert server.session(last) is None


def test_invalid_config_is_not_silently_replaced(tmp_path):
    path = tmp_path / "endpoint.json"
    path.write_text("broken")
    with pytest.raises(ValueError, match="repair"):
        ht.ensure_http_config(path=path)
    assert path.read_text() == "broken"
