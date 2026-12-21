"""MCP additions: inline attachments, resources, prompts, and attachment bytes.

These drive the Dispatcher the way an MCP client does, with the CLI replaced by
a fake, so they check the protocol surface rather than mail.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path

import pytest

from mailctl.mcp.attachments import prepare_attachments
from mailctl.mcp.catalog import TOOLS_BY_NAME
from mailctl.mcp import skills
from mailctl.mcp.jsonrpc import JsonRpcError
from mailctl.mcp.protocol import (
    CLIENT_CAPABILITIES_META,
    FILES_EXTENSION,
    LIST_TTL_MS,
    MODERN_VERSION,
    PROTOCOL_VERSION_META,
    SERVER_INFO_META,
    SKILLS_EXTENSION,
    TASKS_EXTENSION,
)
from mailctl.mcp.results import envelope
from mailctl.mcp.schema import validate_arguments
from mailctl.mcp.server import Dispatcher


class FakeExecutor:
    """Stands in for the CLI: records argv and returns one fixed JSON answer."""

    def __init__(self, answer: dict, *, exit_code: int = 0, remote: bool = False):
        self.answer = answer
        self.exit_code = exit_code
        self.remote = remote
        self.calls: list[list[str]] = []
        self.seen_files: list[bool] = []

    def run(self, argv, *, tool="mailctl_run", limit=None, write=False, cancel=None):
        self.calls.append(list(argv))
        paths = [item.removeprefix("--attach=") for item in argv if item.startswith("--attach=")]
        self.seen_files.extend(Path(p).is_file() for p in paths)
        text = json.dumps(self.answer)
        stdout, stderr = (text, "") if self.exit_code == 0 else ("", text)
        return envelope(tool=tool, exit_code=self.exit_code, stdout=stdout, stderr=stderr,
                        duration_seconds=0.0, limit=limit, write=write)

    def call_tool(self, spec, arguments, **kwargs):
        from mailctl.mcp.executor import Executor

        return Executor.call_tool(self, spec, arguments, **kwargs)  # type: ignore[arg-type]


def rpc(dispatcher: Dispatcher, method: str, params: dict | None = None) -> dict:
    response = dispatcher.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    assert response is not None
    return response


def test_inline_bytes_become_a_private_file_for_the_length_of_the_call():
    executor = FakeExecutor({"status": "ok"})
    dispatcher = Dispatcher(executor=executor)
    data = base64.b64encode(b"%PDF-1.7").decode()
    response = rpc(dispatcher, "tools/call", {
        "name": "mailctl_draft_create",
        "arguments": {"to": ["a@example.test"], "attachments": [{"name": "../plan.pdf", "content_base64": data}]},
    })
    assert response["result"]["isError"] is False
    argv = executor.calls[0]
    path = Path(next(item for item in argv if item.startswith("--attach=")).removeprefix("--attach="))
    assert path.name == "plan.pdf"
    assert executor.seen_files == [True]
    assert not path.exists()


def test_the_tailscale_endpoint_refuses_a_host_path():
    executor = FakeExecutor({"status": "ok"}, remote=True)
    response = rpc(Dispatcher(executor=executor), "tools/call", {
        "name": "mailctl_draft_create",
        "arguments": {"to": ["a@example.test"], "attachments": [{"path": "/Users/me/.ssh/id_ed25519"}]},
    })
    assert "Tailscale" in response["error"]["message"]
    assert executor.calls == []


def test_the_http_server_marks_its_callers_as_remote():
    from mailctl.mcp.http_transport import MCPHTTPServer

    server = MCPHTTPServer(("127.0.0.1", 0), token="t")
    try:
        assert server.executor.remote is True
    finally:
        server.server_close()
        server.executor.close()


@pytest.mark.parametrize(
    "item",
    [{}, {"path": "/tmp/a", "content_base64": "eA=="}, {"name": "a", "content_base64": "not base64!"},
     {"content_base64": "eA=="}],
    ids=["neither", "both", "bad-base64", "no-name"],
)
def test_a_malformed_attachment_is_refused_before_anything_runs(item):
    with pytest.raises(JsonRpcError):
        prepare_attachments({"attachments": [item]}, remote=False)


def test_line_wrapped_base64_is_accepted():
    """`base64` ends its output with a newline and MIME wraps it at 76 columns; both were refused."""
    data = b"Quarterly report " * 10
    arguments, cleanup = prepare_attachments(
        {"attachments": [{"name": "report.txt", "content_base64": base64.encodebytes(data).decode()}]},
        remote=False,
    )
    try:
        assert Path(arguments["attach_paths"][0]).read_bytes() == data
    finally:
        cleanup()


def test_a_long_attachment_name_keeps_its_extension():
    """A name cut at 200 characters lost its `.pdf`, and the recipient got a file with no type."""
    arguments, cleanup = prepare_attachments(
        {"attachments": [{"name": "r" * 250 + ".pdf", "content_base64": base64.b64encode(b"%PDF").decode()}]},
        remote=False,
    )
    try:
        name = Path(arguments["attach_paths"][0]).name
        assert name.endswith(".pdf") and len(name) <= 200
    finally:
        cleanup()


def test_attachment_items_take_no_other_keys():
    schema = TOOLS_BY_NAME["mailctl_reply_draft"].input_schema
    with pytest.raises(JsonRpcError):
        validate_arguments(schema, {"id": "1", "attachments": [{"path": "/tmp/a", "url": "x"}]})


def test_resources_list_the_context_an_app_can_attach():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    uris = {item["uri"] for item in rpc(dispatcher, "resources/list")["result"]["resources"]}
    assert uris == {"mailctl://accounts", "mailctl://mailboxes", "mailctl://templates"}
    templates = rpc(dispatcher, "resources/templates/list")["result"]["resourceTemplates"]
    assert templates[0]["uriTemplate"] == "mailctl://message/{id}"


def test_reading_a_resource_runs_the_same_command_a_tool_does():
    executor = FakeExecutor({"status": "ok", "accounts": []})
    result = rpc(Dispatcher(executor=executor), "resources/read", {"uri": "mailctl://accounts"})["result"]
    assert executor.calls == [["accounts"]]
    assert json.loads(result["contents"][0]["text"]) == {"status": "ok", "accounts": []}
    rpc(Dispatcher(executor=executor), "resources/read", {"uri": "mailctl://message/42"})
    assert executor.calls[-1] == ["show", "42"]


def test_an_unknown_or_failed_resource_is_an_error():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    assert rpc(dispatcher, "resources/read", {"uri": "mailctl://nothing"})["error"]["code"] == -32002
    failing = FakeExecutor({"status": "error", "code": "full_disk_access", "message": "No access."}, exit_code=1)
    error = rpc(Dispatcher(executor=failing), "resources/read", {"uri": "mailctl://accounts"})["error"]
    assert error["message"] == "No access."


def test_a_resource_too_large_for_one_reply_is_an_error_not_an_empty_object():
    """It used to come back as a successful read of "{}"."""
    executor = FakeExecutor({"status": "ok", "id": 42, "body": "x" * 60_000})
    error = rpc(Dispatcher(executor=executor), "resources/read", {"uri": "mailctl://message/42"})["error"]
    assert "too large" in error["message"]
    assert "mailctl_show" in error["message"] and "max_chars" in error["message"]


def test_prompts_name_tools_and_change_nothing():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    names = {item["name"] for item in rpc(dispatcher, "prompts/list")["result"]["prompts"]}
    assert names == {"triage_inbox", "draft_reply"}
    text = rpc(dispatcher, "prompts/get", {"name": "draft_reply", "arguments": {"id": "12"}})["result"]
    body = text["messages"][0]["content"]["text"]
    assert "mailctl_reply_draft" in body and "request_id" in body and "never sends" in body
    assert "error" in rpc(dispatcher, "prompts/get", {"name": "draft_reply", "arguments": {}})
    triage = rpc(dispatcher, "prompts/get", {"name": "triage_inbox"})["result"]
    assert "Do not archive" in triage["messages"][0]["content"]["text"]


def test_capabilities_announce_resources_and_prompts():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    result = rpc(dispatcher, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
    assert {"tools", "resources", "prompts"} <= set(result["capabilities"])


def _fetched(content_type: str) -> dict:
    return {
        "id": 7,
        "messageIdHeader": "<m7@example.test>",
        "status": "ok",
        "attachment": {"partId": "2", "name": "f", "contentType": content_type, "size": 3,
                       "sha256": "abc", "availability": "available", "encoding": "base64",
                       "contentBase64": base64.b64encode(b"abc").decode()},
    }


def test_attachment_bytes_arrive_as_an_image_or_a_resource():
    for content_type, kind in (("image/png", "image"), ("application/pdf", "resource")):
        dispatcher = Dispatcher(executor=FakeExecutor(_fetched(content_type)))
        result = rpc(dispatcher, "tools/call", {
            "name": "mailctl_attachment_fetch", "arguments": {"id": "7", "part": "2"},
        })["result"]
        text, block = result["content"]
        assert "contentBase64" in text["text"] and "YWJj" not in text["text"]
        assert block["type"] == kind
        if kind == "resource":
            assert block["resource"]["uri"] == "mailctl://message/7/attachment/2"
            assert block["resource"]["blob"] == "YWJj"
        assert result["structuredContent"]["result"]["attachment"]["contentBase64"] == "YWJj"


def test_attachment_bytes_are_not_clipped_like_a_list():
    big = _fetched("application/pdf")
    big["attachment"]["contentBase64"] = "A" * 100_000
    dispatcher = Dispatcher(executor=FakeExecutor(big))
    result = rpc(dispatcher, "tools/call", {"name": "mailctl_attachment_fetch", "arguments": {"id": "7", "part": "2"}})
    assert result["result"]["structuredContent"]["truncated"] is False


def test_retry_guidance_says_to_look_in_drafts_not_to_retry_blindly():
    """The prompt used to say only "call it again with the same request_id"."""
    from mailctl.mcp.context import prompt_get
    from mailctl.mcp.protocol import SERVER_INSTRUCTIONS

    prompt = prompt_get("draft_reply", {"id": "12"})["messages"][0]["content"]["text"]
    field = TOOLS_BY_NAME["mailctl_reply_draft"].input_schema["properties"]["request_id"]["description"]
    for text in (prompt, field, SERVER_INSTRUCTIONS):
        assert "draft_state_uncertain" in text and "look in Drafts" in text
        assert "never switch to a new request_id" in text.lower()


# --- skills (io.modelcontextprotocol/skills) ----------------------------------

SKILL_URI = "skill://mailctl/SKILL.md"
SKILL_FILE = Path(skills.__file__).resolve().parents[1] / "skills/mailctl/SKILL.md"


def modern(dispatcher: Dispatcher, method: str, params: dict | None = None) -> dict:
    params = {**(params or {}), "_meta": {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: {}}}
    return rpc(dispatcher, method, params)


def test_discover_offers_the_extensions_and_initialize_does_not():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    capabilities = modern(dispatcher, "server/discover")["result"]["capabilities"]
    legacy = rpc(dispatcher, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
    # stdio takes files inline only, so `upload` is not offered.
    assert capabilities["extensions"] == {
        SKILLS_EXTENSION: {}, FILES_EXTENSION: {"maxInlineBytes": 18 * 1024 * 1024}, TASKS_EXTENSION: {},
    }
    assert "resources" in capabilities
    assert "extensions" not in legacy["capabilities"]


def test_the_icon_is_sent_when_a_client_connects_and_not_with_every_reply():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    legacy = rpc(dispatcher, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}})["result"]["serverInfo"]
    discovered = modern(dispatcher, "server/discover")["result"]["_meta"][SERVER_INFO_META]
    assert legacy == discovered
    assert (legacy["title"], legacy["websiteUrl"]) == ("MailCTL Apple Mail", "https://github.com/viticci/mailctl")
    [icon] = legacy["icons"]
    kind, data = icon["src"].split(",", 1)
    assert (kind, icon["mimeType"], icon["sizes"]) == ("data:image/png;base64", "image/png", ["64x64"])
    png = base64.b64decode(data)
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[16:24] == (64).to_bytes(4, "big") * 2
    assert "icons" not in modern(dispatcher, "tools/list")["result"]["_meta"][SERVER_INFO_META]


@pytest.mark.parametrize("version", ["2025-06-18", "2025-03-26", "2024-11-05"])
def test_a_client_older_than_icons_gets_none(version):
    """Their MCP libraries can reject the whole reply: TypeScript SDK 1.18.2, Python SDK 1.15.0."""
    reply = rpc(Dispatcher(executor=FakeExecutor({})), "initialize", {"protocolVersion": version, "capabilities": {}})
    assert "icons" not in reply["result"]["serverInfo"]


def test_the_mailctl_skill_is_listed_with_the_bytes_it_serves():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    raw = SKILL_FILE.read_bytes()
    listing = modern(dispatcher, "skills/list")["result"]
    assert listing["skills"] == [
        {
            "uri": SKILL_URI,
            "frontmatter": {
                "name": "mailctl",
                "description": raw.decode().split("description: ", 1)[1].split("\n", 1)[0],
            },
            "resources": [{"uri": SKILL_URI, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}],
        }
    ]
    assert (listing["ttlMs"], listing["cacheScope"]) == (LIST_TTL_MS, "public")
    got = modern(dispatcher, "skills/get", {"uri": SKILL_URI})["result"]
    assert got["skill"] == listing["skills"][0]
    read = modern(dispatcher, "resources/read", {"uri": SKILL_URI})["result"]
    [item] = read["contents"]
    assert (item["uri"], item["mimeType"]) == (SKILL_URI, "text/markdown")
    assert item["text"].encode("utf-8") == raw
    assert (read["ttlMs"], read["cacheScope"]) == (LIST_TTL_MS, "public")


@pytest.mark.parametrize("method", ["skills/get", "resources/read"])
def test_an_unserved_skill_uri_is_invalid_params(method):
    error = modern(Dispatcher(executor=FakeExecutor({})), method, {"uri": "skill://nope/SKILL.md"})["error"]
    assert error["code"] == -32602
    assert error["message"] == "No skill is served at skill://nope/SKILL.md"


def test_a_legacy_session_gets_no_skills():
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    rpc(dispatcher, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    assert rpc(dispatcher, "skills/list")["error"]["code"] == -32601
    assert rpc(dispatcher, "skills/get", {"uri": SKILL_URI})["error"]["code"] == -32601
    # Legacy resource errors keep the code they had before 2026-07-28.
    assert rpc(dispatcher, "resources/read", {"uri": SKILL_URI})["error"]["code"] == -32002


def test_a_modern_read_uses_the_2026_not_found_code_and_is_not_cached():
    """2026-07-28 moved "not found" to -32602 and made a read cacheable."""
    executor = FakeExecutor({"status": "ok", "accounts": []})
    dispatcher = Dispatcher(executor=executor)
    missing = modern(dispatcher, "resources/read", {"uri": "mailctl://nothing"})["error"]
    assert (missing["code"], missing["message"]) == (-32602, "Resource not found: mailctl://nothing")
    accounts = modern(dispatcher, "resources/read", {"uri": "mailctl://accounts"})["result"]
    assert (accounts["ttlMs"], accounts["cacheScope"]) == (0, "private")


def test_a_running_server_keeps_the_skill_text_it_started_with(monkeypatch, tmp_path):
    """An upgrade replaces the file in place; the server must not pick it up mid-run."""
    monkeypatch.setattr(skills, "SKILLS_DIR", tmp_path)
    read = modern(Dispatcher(executor=FakeExecutor({})), "resources/read", {"uri": SKILL_URI})["result"]
    assert read["contents"][0]["text"].encode("utf-8") == SKILL_FILE.read_bytes()


def test_the_skill_is_served_over_stdio():
    from mailctl.mcp.transport_stdio import serve_stdio

    message = {"jsonrpc": "2.0", "id": 3, "method": "skills/list",
               "params": {"_meta": {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: {}}}}
    out = io.StringIO()
    dispatcher = Dispatcher(executor=FakeExecutor({}))
    assert serve_stdio(dispatcher, stdin=io.StringIO(json.dumps(message) + "\n"), stdout=out) == 0
    [reply] = [json.loads(line) for line in out.getvalue().splitlines()]
    assert reply["result"]["skills"][0]["uri"] == SKILL_URI


@pytest.mark.parametrize("uri", ["mailctl://message/-h", "mailctl://message/--save=x", "mailctl://message/42\n"])
def test_a_message_resource_id_cannot_become_a_flag(uri):
    from mailctl.mcp.context import RESOURCE_NOT_FOUND, resource_argv

    with pytest.raises(JsonRpcError) as caught:
        resource_argv(uri)
    assert caught.value.code == RESOURCE_NOT_FOUND
