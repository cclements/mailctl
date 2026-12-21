"""The Files and Tasks extensions of MCP 2026-07-28: uploads for drafts, and long calls.

The server, the executor, the CLI and the attachment staging are the real
ones. Only the Capability Host is a fake, at `broker.mail_event` for a change
and at its Unix socket for a read that has to be stopped, so no test reaches
Mail.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
from pathlib import Path

import pytest

from mailctl import broker
from mailctl.mcp import http_transport, tailscale, tasks, uploads
from mailctl.mcp.attachments import ATTACHMENT_ITEM, HTTP_INLINE_MAX_BYTES
from mailctl.mcp.catalog import TOOLS
from mailctl.mcp.executor import Executor
from mailctl.mcp.http_transport import HTTP_MAX_BODY, MCPHTTPServer
from mailctl.mcp.protocol import (
    CLIENT_CAPABILITIES_META,
    FILES_EXTENSION,
    MODERN_VERSION,
    PROTOCOL_VERSION_META,
    TASKS_EXTENSION,
)
from mailctl.mcp.server import Dispatcher
from mailctl.mcp.transport_stdio import serve_stdio
from mailctl.mcp.uploads import UploadStore
from mailctl.paths import uploads_dir

TOKEN = "test-token-value"
UPLOAD = {FILES_EXTENSION: {"upload": {}}}
TASKS = {TASKS_EXTENSION: {}}
PDF = b"%PDF-1.7 " + bytes(range(256)) * 40


def message(method: str, params: dict, extensions: dict | None = None, request_id: object = 1) -> dict:
    capabilities = {"extensions": extensions} if extensions else {}
    meta = {PROTOCOL_VERSION_META: MODERN_VERSION, CLIENT_CAPABILITIES_META: capabilities}
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {**params, "_meta": meta}}


def file_input(content: bytes = PDF, /, **changes) -> dict:
    return {"id": "f1", "name": "plan.pdf", "mimeType": "application/pdf", "size": len(content), **changes}


def draft(*files: dict, **arguments) -> dict:
    return {"name": "mailctl_draft_create",
            "arguments": {"to": ["a@example.test"], "attachments": list(files), **arguments}}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def until(check, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while not (value := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)
    return value


def error_code(result: dict) -> str:
    assert result["isError"] is True
    return json.loads(result["structuredContent"]["stderr"])["code"]


class FakeMail:
    """Apple Mail behind the host: keeps what each draft carried, and can be slow."""

    def __init__(self):
        self.drafts: list[dict[str, bytes]] = []
        self.asked = threading.Event()
        self.answer = threading.Event()
        self.answer.set()

    def event(self, request, **_kwargs):
        self.asked.set()
        assert self.answer.wait(10)
        paths = [Path(path) for path in request["draft"].get("attachments") or []]
        self.drafts.append({path.name: path.read_bytes() for path in paths})
        return {"status": "ok", "created": True, "verified": True, "draft": {"attachments": []}}


@pytest.fixture
def mail(monkeypatch):
    fake = FakeMail()
    monkeypatch.setattr(broker, "mail_event", fake.event)
    monkeypatch.setattr(broker, "run_hosted", lambda argv, **_kwargs: {"accounts": []})
    yield fake
    fake.answer.set()


def _stop(executor: Executor) -> None:
    """Wait for the last command too: it swaps sys.stderr, and so do pytest and the next test."""
    executor.close()
    executor._pool.shutdown(wait=True)


@pytest.fixture
def stdio(mail):
    dispatcher = Dispatcher(executor=Executor())
    yield dispatcher
    mail.answer.set()
    dispatcher.close()
    _stop(dispatcher.executor)


class Client:
    """Talks to the HTTP endpoint over a real socket."""

    def __init__(self, server: MCPHTTPServer):
        self.server = server

    def send(self, method: str, path: str, body: bytes, headers: dict, token: str | None = TOKEN):
        connection = http.client.HTTPConnection(*self.server.server_address[:2], timeout=10)
        try:
            auth = {"Authorization": f"Bearer {token}"} if token else {}
            connection.request(method, path, body, {**headers, **auth})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"null")
        finally:
            connection.close()

    def rpc(self, method: str, params: dict, extensions: dict | None = None, *, name: str | None = None, **kwargs):
        headers = {"MCP-Protocol-Version": MODERN_VERSION, "Mcp-Method": method,
                   "Mcp-Name": name or params.get("name") or params.get("taskId") or ""}
        return self.send("POST", "/", json.dumps(message(method, params, extensions)).encode(), headers, **kwargs)

    def call(self, params: dict, extensions: dict | None = None) -> dict:
        return self.rpc("tools/call", params, extensions)[1]["result"]

    def put(self, target: dict, data: bytes, **kwargs) -> int:
        return self.send("PUT", target["path"], data, kwargs.pop("headers", target["headers"]), **kwargs)[0]


@pytest.fixture
def remote(mail):
    server = MCPHTTPServer(("127.0.0.1", 0), token=TOKEN)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield Client(server)
    mail.answer.set()
    server.shutdown()
    server.server_close()
    server.stateless.close()
    _stop(server.executor)


def targets_of(result: dict) -> list[dict]:
    return result["_meta"][FILES_EXTENSION]["uploads"]


# --- what is offered ------------------------------------------------------------


def test_only_a_client_that_declares_files_sees_the_file_form(stdio):
    def listed(extensions):
        return stdio.handle(message("tools/list", {}, extensions))["result"]

    plain = listed(None)
    assert plain["tools"] == [spec.descriptor() for spec in TOOLS] == listed({FILES_EXTENSION: {"revision": "9"}})["tools"]
    assert plain["cacheScope"] == "public"
    with_files = listed({FILES_EXTENSION: {}})
    changed = [new for old, new in zip(plain["tools"], with_files["tools"]) if old != new]
    assert [tool["name"] for tool in changed] == ["mailctl_draft_create", "mailctl_reply_draft", "mailctl_forward_draft"]
    for tool in changed:
        today, file_form = tool["inputSchema"]["properties"]["attachments"]["items"]["anyOf"]
        assert today == ATTACHMENT_ITEM
        assert file_form["x-mcp-file"] == {"maxSize": 15 * 1024 * 1024}
        assert file_form["required"] == ["id", "mimeType", "size"]
    # A shared cache must not hand this list to a client without the extension.
    assert with_files["cacheScope"] == "private"


def test_http_offers_uploads_and_an_inline_limit_its_body_can_hold(remote):
    offered = remote.rpc("server/discover", {})[1]["result"]["capabilities"]["extensions"]
    assert offered[FILES_EXTENSION] == {"upload": {}, "maxInlineBytes": HTTP_INLINE_MAX_BYTES}
    assert offered[TASKS_EXTENSION] == {}
    data = bytes(HTTP_INLINE_MAX_BYTES)
    longest = draft(file_input(data, data=b64(data)), body="\U0001f600" * 100_000)
    assert len(json.dumps(message("tools/call", longest, UPLOAD))) < HTTP_MAX_BODY


# --- files ----------------------------------------------------------------------


def test_an_upload_over_http_makes_one_draft(remote, mail):
    digest = {"algorithm": "sha-256",
              "value": base64.urlsafe_b64encode(hashlib.sha256(PDF).digest()).decode().rstrip("=")}
    params = draft(file_input(name="../../plan.pdf", digest=digest), subject="Plan")
    asked = remote.call(params, UPLOAD)
    assert asked["resultType"] == "input_required" and "inputRequests" not in asked
    [target] = targets_of(asked)
    assert (target["fileId"], target["credentials"], target["method"]) == ("f1", "include", "PUT")
    retry = {**params, "requestState": asked["requestState"]}

    # Too early: nothing arrived, and the state is still good afterwards.
    assert error_code(remote.call(retry, UPLOAD)) == "upload_missing"
    assert remote.put(target, PDF, token=None) == 401
    assert remote.put(target, PDF[:-1]) == 400
    assert remote.put(target, PDF, headers={"Content-Type": "text/plain"}) == 400
    assert remote.put({**target, "path": "/uploads/nope"}, PDF) == 404
    assert remote.put(target, PDF) == 201
    assert remote.put(target, PDF) == 409
    [stored] = uploads_dir().iterdir()
    assert stored.stat().st_mode & 0o777 == 0o600 and uploads_dir().stat().st_mode & 0o777 == 0o700

    changed = {**retry, "arguments": {**retry["arguments"], "subject": "Other"}}
    status, reply = remote.rpc("tools/call", changed, UPLOAD)
    assert (status, reply["error"]["code"]) == (400, -32602)
    forged = {**retry, "requestState": "x" + asked["requestState"]}
    assert remote.rpc("tools/call", forged, UPLOAD)[1]["error"]["code"] == -32602
    assert mail.drafts == []

    # The same JSON value, spelled another way, is the same call.
    retry["arguments"]["attachments"][0]["size"] = float(len(PDF))
    assert remote.call(retry, UPLOAD)["isError"] is False
    assert mail.drafts == [{"plan.pdf": PDF}]
    assert list(uploads_dir().iterdir()) == []
    assert remote.rpc("tools/call", retry, UPLOAD)[1]["error"]["code"] == -32602
    assert len(mail.drafts) == 1


def test_an_upload_belongs_to_the_token_that_asked_for_it(remote, mail):
    params = draft(file_input())
    asked = remote.call(params, UPLOAD)
    [target] = targets_of(asked)
    assert remote.put(target, PDF) == 201
    other = remote.call(params, UPLOAD)
    remote.server.token = "rotated"
    assert remote.put(targets_of(other)[0], PDF, token="rotated") == 404
    reply = remote.rpc("tools/call", {**params, "requestState": asked["requestState"]}, UPLOAD, token="rotated")[1]
    assert reply["error"]["code"] == -32602
    assert mail.drafts == []


@pytest.mark.parametrize(
    ("params", "code"),
    [
        (draft(file_input(size=16 * 1024 * 1024)), "attachment_too_large"),
        (draft(file_input(size=10 * 1024 * 1024), file_input(id="f2", size=10 * 1024 * 1024)), "attachment_too_large"),
        (draft(file_input(size=0)), "attachment_refused"),
        (draft(file_input(), file_input()), "attachment_refused"),
        (draft(file_input(), file_input(id="f2", data="not base64!")), "attachment_refused"),
        (draft(file_input(data=None)), "attachment_refused"),
        (draft(file_input(), to=[]), "usage"),
        (draft(file_input(), to=["nobody"]), "invalid_address"),
        (draft(file_input(), account="No Such Account"), "usage"),
    ],
    ids=["too-large", "total", "empty", "same-id", "bad-inline", "null-data", "no-recipient", "bad-address", "account"],
)
def test_what_needs_no_bytes_is_checked_before_an_upload(remote, params, code):
    assert error_code(remote.call(params, UPLOAD)) == code
    assert remote.server.uploads._uploads == {}


def test_a_path_is_refused_before_an_upload_and_uploads_must_be_declared(remote):
    reply = remote.rpc("tools/call", draft(file_input(), {"path": "/etc/hosts"}), UPLOAD)[1]
    assert "Tailscale" in reply["error"]["message"]
    status, reply = remote.rpc("tools/call", draft(file_input()), TASKS)
    assert (status, reply["error"]["code"]) == (400, -32021)
    assert reply["error"]["data"] == {"requiredCapabilities": {"extensions": UPLOAD}}


def test_bytes_that_fail_their_digest_make_no_draft(remote, mail):
    params = draft(file_input(digest={"algorithm": "sha-256", "value": "A" * 43}))
    asked = remote.call(params, UPLOAD)
    assert remote.put(targets_of(asked)[0], PDF) == 201
    assert error_code(remote.call({**params, "requestState": asked["requestState"]}, UPLOAD)) == "attachment_refused"
    assert mail.drafts == []


def test_waiting_uploads_are_capped_and_expire(monkeypatch):
    store = UploadStore()
    item = file_input()
    monkeypatch.setattr(uploads, "MAX_BYTES", 2 * len(PDF))
    first = store.request("mailctl_draft_create", {}, "p", [item])
    store.request("mailctl_draft_create", {}, "p", [item])
    with pytest.raises(uploads.WriteError, match="Too many uploads"):
        store.request("mailctl_draft_create", {}, "p", [item])
    [target] = targets_of(first)
    upload_id = target["path"].removeprefix("/uploads/")
    # A transfer that breaks off leaves no bytes, and the target takes another try.
    assert store.receive(upload_id, "p", len(PDF), "application/pdf", io.BytesIO(PDF[:100]))[0] == 400
    assert list(uploads_dir().iterdir()) == []
    assert store.receive(upload_id, "p", len(PDF), "application/pdf", io.BytesIO(PDF))[0] == 201

    now = time.time()
    monkeypatch.setattr(uploads.time, "time", lambda: now + uploads.STATE_SECONDS + 1)
    store.sweep()
    assert list(uploads_dir().iterdir()) == [] and store._uploads == {}
    with pytest.raises(uploads.JsonRpcError, match="expired"):
        store.verify(first["requestState"], "mailctl_draft_create", {}, "p")


def test_a_starting_server_deletes_what_an_earlier_one_left(monkeypatch):
    uploads_dir().mkdir(parents=True)
    (uploads_dir() / "left").write_bytes(PDF)
    seen = []
    monkeypatch.setattr(MCPHTTPServer, "serve_forever", lambda self: seen.extend(uploads_dir().iterdir()))
    http_transport.serve_http({"port": _free_port(), "token": TOKEN})
    assert seen == [] and not (uploads_dir() / "left").exists()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_stdio_takes_inline_files_from_any_modern_client_and_no_uploads(mail, stdio):
    lines = [
        message("tools/call", draft(file_input(data=b64(PDF)), file_input(id="f2", name="é.txt", data=b64(PDF))), None, 1),
        message("tools/call", draft(file_input()), UPLOAD, 2),
        message("tools/call", {**draft(file_input(data=b64(PDF))), "requestState": "x"}, UPLOAD, 3),
        # A client from before the extension keeps the answer it always had.
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": draft(file_input(data=b64(PDF)))},
    ]
    out = io.StringIO()
    assert serve_stdio(stdio, stdin=io.StringIO("".join(json.dumps(line) + "\n" for line in lines)), stdout=out) == 0
    replies = {reply["id"]: reply for reply in map(json.loads, out.getvalue().splitlines())}
    assert replies[1]["result"]["isError"] is False
    assert mail.drafts == [{"plan.pdf": PDF, "é.txt": PDF}]
    assert error_code(replies[2]["result"]) == "attachment_refused"
    assert replies[3]["error"]["code"] == -32602
    assert replies[4]["error"]["message"] == "Argument attachments[0] does not take id"


# --- tasks ----------------------------------------------------------------------


class FakeHost:
    """A Capability Host socket that takes reads and answers only when told to."""

    def __init__(self, path: Path):
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(path))
        os.chmod(path, 0o600)
        self.listener.listen()
        self.listener.settimeout(10)
        self.reads: list[list[str]] = []
        self.answer = threading.Event()
        self.hung_up = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            with connection:
                (length,) = struct.unpack("!I", connection.recv(4, socket.MSG_WAITALL))
                self.reads.append(json.loads(connection.recv(length, socket.MSG_WAITALL))["argv"])
                connection.settimeout(0.01)
                while not self.answer.is_set():
                    try:
                        if connection.recv(1) == b"":  # What HostServer.hungUp looks for.
                            self.hung_up.set()
                            break
                    except TimeoutError:
                        continue
                else:
                    body = json.dumps({"protocolVersion": broker.PROTOCOL_VERSION, "status": "ok", "exitCode": 0,
                                       "stdoutBase64": b64(b'{"accounts": []}')}).encode()
                    connection.sendall(struct.pack("!I", len(body)) + body)


@pytest.fixture
def slow_host(monkeypatch):
    folder = Path(tempfile.mkdtemp(dir="/tmp", prefix="mctl-"))  # A socket path holds 104 bytes at most.
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "force")
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST_SOCKET", str(folder / "host.sock"))
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    host = FakeHost(folder / "host.sock")
    yield host
    host.answer.set()
    host.listener.close()
    shutil.rmtree(folder)


ACCOUNTS = {"name": "mailctl_accounts", "arguments": {}}


def task_rpc(dispatcher: Dispatcher, method: str, task: dict, **kwargs) -> dict:
    extensions = kwargs.pop("extensions", TASKS)
    params = {"taskId": task["taskId"], **kwargs.pop("params", {})}
    return dispatcher.handle(message(method, params, extensions), **kwargs)


def finished(dispatcher: Dispatcher, task: dict) -> dict:
    def ended():
        state = task_rpc(dispatcher, "tasks/get", task)["result"]
        return state if state["status"] != "working" else None

    return until(ended)


def start(dispatcher: Dispatcher, params: dict) -> dict:
    result = dispatcher.handle(message("tools/call", params, TASKS))["result"]
    assert (result["resultType"], result["status"]) == ("task", "working")
    return result


def test_a_slow_call_becomes_a_task_over_http(remote, slow_host):
    task = remote.call(ACCOUNTS, TASKS)
    assert (task["resultType"], task["status"]) == ("task", "working")
    assert len(task["taskId"]) == 43 and task["ttlMs"] == 30 * 60 * 1000  # 256 bits

    def get(**kwargs):
        return remote.rpc("tasks/get", {"taskId": task["taskId"]}, kwargs.pop("extensions", TASKS), **kwargs)

    status, reply = get(extensions=UPLOAD)
    assert (status, reply["error"]["code"]) == (400, -32021)
    assert get(name="another")[1]["error"]["code"] == -32020
    assert get()[1]["result"]["status"] == "working"
    slow_host.answer.set()
    state = until(lambda: (now := get()[1]["result"])["status"] == "completed" and now)
    assert state["resultType"] == "complete"
    assert state["result"]["structuredContent"]["result"] == {"accounts": []}
    # A fast call is answered as ever.
    assert remote.call(ACCOUNTS, TASKS)["resultType"] == "complete"
    remote.server.token = "rotated"
    status, reply = get(token="rotated")
    assert (status, reply["error"]["code"]) == (400, -32602)


def test_a_client_without_tasks_waits_for_its_answer(stdio, slow_host):
    threading.Timer(0.3, slow_host.answer.set).start()
    result = stdio.handle(message("tools/call", ACCOUNTS))["result"]
    assert result["resultType"] == "complete" and result["isError"] is False
    assert stdio.handle(message("tasks/list", {}, TASKS))["error"]["code"] == -32601


def test_cancel_stops_a_running_read_and_a_queued_draft_never_runs(stdio, slow_host, mail):
    read = start(stdio, ACCOUNTS)
    until(lambda: slow_host.reads)
    queued = start(stdio, draft(file_input(data=b64(PDF))))
    assert task_rpc(stdio, "tasks/cancel", queued)["result"]["resultType"] == "complete"
    assert finished(stdio, queued)["status"] == "cancelled"
    assert not slow_host.hung_up.is_set()
    task_rpc(stdio, "tasks/cancel", read)
    assert finished(stdio, read)["status"] == "cancelled"
    assert slow_host.hung_up.wait(5)
    # The executor is free again, and the cancelled draft did not run.
    slow_host.answer.set()
    assert stdio.handle(message("tools/call", ACCOUNTS))["result"]["isError"] is False
    assert mail.drafts == [] and not mail.asked.is_set()


def test_a_running_draft_ignores_a_cancel_and_keeps_its_upload_until_it_ends(remote, mail, monkeypatch):
    """The upload's repeated call becomes a task; its staged file goes only when Mail is done."""
    params = draft(file_input())
    asked = remote.call(params, {**UPLOAD, **TASKS})
    assert asked["resultType"] == "input_required"
    remote.put(targets_of(asked)[0], PDF)
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.05)
    mail.answer.clear()
    task = remote.call({**params, "requestState": asked["requestState"]}, {**UPLOAD, **TASKS})
    assert task["resultType"] == "task" and mail.asked.wait(5)
    dispatcher = remote.server.stateless
    principal = next(iter(dispatcher.tasks._tasks.values())).principal

    def state():
        return task_rpc(dispatcher, "tasks/get", task, principal=principal)["result"]

    assert "result" in task_rpc(dispatcher, "tasks/cancel", task, principal=principal)
    assert state()["status"] == "working" and "not stopped" in state()["statusMessage"]
    mail.answer.set()
    until(lambda: state()["status"] == "completed")
    assert state()["result"]["isError"] is False
    assert mail.drafts == [{"plan.pdf": PDF}]
    assert remote.server.uploads._uploads == {}


def test_a_tool_error_is_completed_and_only_a_protocol_error_is_failed(stdio, monkeypatch):
    monkeypatch.setattr(tasks, "GRACE_SECONDS", 0.01)
    go, call_tool = threading.Event(), stdio.executor.call_tool
    monkeypatch.setattr(stdio.executor, "call_tool", lambda *args, **kwargs: go.wait(5) and call_tool(*args, **kwargs))
    failed_tool = start(stdio, {"name": "mailctl_draft_create", "arguments": {}})
    broken = start(stdio, {"name": "mailctl_run", "arguments": {"args": ["archive", "1"]}})
    go.set()
    failed_tool, broken = finished(stdio, failed_tool), finished(stdio, broken)
    assert (failed_tool["status"], failed_tool["result"]["isError"]) == ("completed", True)
    assert (broken["status"], broken["error"]["code"]) == ("failed", -32602)
    acknowledged = task_rpc(stdio, "tasks/update", broken, params={"inputResponses": {"x": {}}})["result"]
    assert acknowledged["resultType"] == "complete"
    unknown = {"taskId": "nope"}
    for method in ("tasks/get", "tasks/update", "tasks/cancel"):
        assert task_rpc(stdio, method, unknown)["error"]["code"] == -32602
        assert task_rpc(stdio, method, broken, principal="other")["error"]["code"] == -32602


def test_tasks_are_capped_and_dropped_when_their_time_is_up(stdio, slow_host, monkeypatch):
    monkeypatch.setattr(tasks, "MAX_TASKS", 1)
    monkeypatch.setattr(tasks, "TTL_SECONDS", 0.2)
    monkeypatch.setattr(tasks, "KEEP_SECONDS", 0.2)
    task = start(stdio, ACCOUNTS)
    threading.Timer(0.3, slow_host.answer.set).start()
    # No room for a second task: this call is answered when it is done.
    assert stdio.handle(message("tools/call", ACCOUNTS, TASKS))["result"]["resultType"] == "complete"
    until(lambda: not stdio.tasks._tasks)
    assert task_rpc(stdio, "tasks/get", task)["error"]["code"] == -32602


def test_tasks_and_cancels_over_stdio(stdio, slow_host):
    requests_out, requests_in = os.pipe()
    replies_out, replies_in = os.pipe()
    server = threading.Thread(
        target=serve_stdio, args=(stdio,), daemon=True,
        kwargs={"stdin": os.fdopen(requests_out), "stdout": os.fdopen(replies_in, "w")},
    )
    server.start()
    with os.fdopen(requests_in, "w", buffering=1) as write, os.fdopen(replies_out) as read:
        def send(payload):
            write.write(json.dumps(payload) + "\n")

        send(message("tools/call", ACCOUNTS, None, "plain"))
        until(lambda: slow_host.reads)
        # A cancelled request gets no answer: the next line is the task's.
        send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "plain"}})
        assert slow_host.hung_up.wait(5)
        send(message("tools/call", ACCOUNTS, TASKS, "long"))
        reply = json.loads(read.readline())
        assert (reply["id"], reply["result"]["resultType"]) == ("long", "task")
        # The client leaves: the read stops, and the server does not wait for it.
        until(lambda: len(slow_host.reads) == 2)
        slow_host.hung_up.clear()
        write.close()
        server.join(5)
        assert not server.is_alive() and slow_host.hung_up.wait(5)
        _stop(stdio.executor)


def test_a_call_cancelled_while_it_waits_for_a_thread_never_runs(stdio, slow_host, mail):
    """Four slow reads hold every thread, so the draft is only read, not started, when its cancel comes."""
    names = ["r0", "r1", "r2", "r3", "draft"]
    calls = [message("tools/call", ACCOUNTS, None, name) for name in names[:4]]
    calls.append(message("tools/call", draft(file_input(data=b64(PDF))), None, "draft"))
    cancels = [{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": name}}
               for name in reversed(names)]
    out = io.StringIO()
    lines = io.StringIO("".join(json.dumps(line) + "\n" for line in calls + cancels))
    assert serve_stdio(stdio, stdin=lines, stdout=out) == 0
    assert mail.drafts == [] and out.getvalue() == ""
    assert stdio._running == {}


def test_turning_remote_access_off_deletes_waiting_uploads(monkeypatch):
    """launchd kills the endpoint, so its own clean-up never runs."""
    uploads_dir().mkdir(parents=True)
    (uploads_dir() / "left").write_bytes(PDF)
    monkeypatch.setattr(tailscale, "load_http_config", lambda: None)
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: {"ok": True, "removed": True})
    assert tailscale.remove()["ok"] is True
    assert list(uploads_dir().iterdir()) == []
