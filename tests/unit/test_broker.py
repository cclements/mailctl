"""The broker: the client side of the Capability Host connection.

The Capability Host is a small background app that holds Full Disk Access and
reads Mail's database on the command line's behalf. The broker is the code in
`mailctl` that decides whether a command goes to that host at all, frames the
request, and turns whatever comes back into either a payload or one error.

None of these tests need a running host. They drive the framing with a fake
socket and the routing with environment variables, so the suite behaves the
same on a machine that has never installed the host.
"""
from __future__ import annotations

import json
import socket
import struct

import pytest

from mailctl import broker
from mailctl.capability_policy import (
    CAPABILITY_HOST_ACTIVE_ENV,
    CAPABILITY_HOST_MODE_ENV,
)


# --- routing ----------------------------------------------------------------
#
# `should_route` decides whether a command is sent to the host or run in this
# process. Getting it wrong either way is serious: routing when it should not
# puts a command into a queue that serves one caller at a time, and not routing
# when it should means reading Mail's database without Full Disk Access.


@pytest.mark.parametrize("command", ["inbox", "search", "show", "stats", "schema"])
def test_direct_mode_never_routes_to_the_host(monkeypatch, command):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "direct")
    monkeypatch.delenv(CAPABILITY_HOST_ACTIVE_ENV, raising=False)
    assert broker.should_route(command) is False


@pytest.mark.parametrize("command", ["inbox", "search", "show"])
def test_force_mode_always_routes_to_the_host(monkeypatch, command):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.delenv(CAPABILITY_HOST_ACTIVE_ENV, raising=False)
    assert broker.should_route(command) is True


def test_a_command_running_inside_the_host_never_routes_again(monkeypatch):
    """Guards against a command bouncing back into the host that is running it."""
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.setenv(CAPABILITY_HOST_ACTIVE_ENV, "1")
    assert broker.should_route("inbox") is False


@pytest.mark.parametrize("command", ["version", "doctor", "completion", "splash", "mcp"])
def test_local_commands_never_route(monkeypatch, command):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.delenv(CAPABILITY_HOST_ACTIVE_ENV, raising=False)
    assert broker.should_route(command) is False


@pytest.mark.parametrize("command", ["send", "reply", "delete", None, "nonsense"])
def test_refused_and_unknown_commands_never_route(monkeypatch, command):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    assert broker.should_route(command) is False


# --- framing ----------------------------------------------------------------


class FakeSocket:
    """A socket that replays a fixed byte string and records what was sent."""

    def __init__(self, to_read: bytes = b""):
        self._to_read = to_read
        self.sent = bytearray()
        self.timeouts: list[float] = []

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def recv(self, size: int) -> bytes:
        chunk, self._to_read = self._to_read[:size], self._to_read[size:]
        return chunk

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)


def frame(payload: dict) -> bytes:
    body = json.dumps(payload).encode("utf-8")
    return struct.pack("!I", len(body)) + body


def test_a_request_is_length_prefixed():
    conn = FakeSocket()
    broker._send_frame(conn, {"operation": "ping"}, limit=1024)
    length = struct.unpack("!I", bytes(conn.sent[:4]))[0]
    assert length == len(conn.sent) - 4
    assert json.loads(bytes(conn.sent[4:]))["operation"] == "ping"


def test_an_oversized_request_is_refused_before_it_is_sent():
    conn = FakeSocket()
    with pytest.raises(broker.HostUnhealthy):
        broker._send_frame(conn, {"argv": ["x" * 5000]}, limit=128)
    assert conn.sent == bytearray(), "nothing may reach the host once the limit is hit"


def test_a_response_is_read_back():
    conn = FakeSocket(frame({"status": "ok", "protocolVersion": 1}))
    assert broker._recv_response(conn, deadline=broker.time.monotonic() + 5)["status"] == "ok"


def test_a_response_split_across_reads_is_reassembled():
    class Trickle(FakeSocket):
        def recv(self, size):  # one byte at a time
            return super().recv(1)

    conn = Trickle(frame({"status": "ok"}))
    assert broker._recv_response(conn, deadline=broker.time.monotonic() + 5)["status"] == "ok"


def test_an_empty_frame_is_rejected():
    conn = FakeSocket(struct.pack("!I", 0))
    with pytest.raises(broker.HostUnhealthy):
        broker._recv_response(conn, deadline=broker.time.monotonic() + 5)


def test_an_oversized_frame_is_rejected_without_reading_it():
    conn = FakeSocket(struct.pack("!I", broker.MAX_RESPONSE_BYTES + 1))
    with pytest.raises(broker.HostUnhealthy):
        broker._recv_response(conn, deadline=broker.time.monotonic() + 5)


def test_a_frame_that_is_not_json_is_rejected():
    body = b"this is not json"
    conn = FakeSocket(struct.pack("!I", len(body)) + body)
    with pytest.raises(broker.HostUnhealthy):
        broker._recv_response(conn, deadline=broker.time.monotonic() + 5)


def test_a_frame_that_is_not_an_object_is_rejected():
    body = b"[1, 2, 3]"
    conn = FakeSocket(struct.pack("!I", len(body)) + body)
    with pytest.raises(broker.HostUnhealthy):
        broker._recv_response(conn, deadline=broker.time.monotonic() + 5)


def test_a_closed_connection_is_reported_as_eof():
    conn = FakeSocket(b"")
    with pytest.raises(EOFError):
        broker._recv_exact(conn, 4, deadline=broker.time.monotonic() + 5)


def test_an_expired_deadline_stops_the_read():
    conn = FakeSocket(frame({"status": "ok"}))
    with pytest.raises(socket.timeout):
        broker._recv_exact(conn, 4, deadline=broker.time.monotonic() - 1)


# --- decoding ---------------------------------------------------------------


def test_base64_output_is_decoded():
    assert broker._decode_b64("aGVsbG8=") == b"hello"


@pytest.mark.parametrize("value", [None, "", 42, [], "not base64 at all!!"])
def test_undecodable_output_becomes_empty_rather_than_raising(value):
    assert broker._decode_b64(value) == b""


# --- run_hosted in direct mode ----------------------------------------------


def test_run_hosted_returns_the_payload(monkeypatch, mail_env):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "direct")
    monkeypatch.delenv(CAPABILITY_HOST_ACTIVE_ENV, raising=False)
    payload = broker.run_hosted(["accounts"])
    assert payload["status"] == "ok"
    assert payload["accounts"]




def test_run_hosted_raises_a_broker_error_carrying_the_engine_code(monkeypatch, mail_env):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "direct")
    with pytest.raises(broker.HostedBrokerError) as caught:
        broker.run_hosted(["show", "999999999"])
    assert caught.value.code == "not_found"
    assert caught.value.message


def test_run_hosted_maps_a_usage_failure_to_a_broker_error(monkeypatch, mail_env):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "direct")
    with pytest.raises(broker.HostedBrokerError) as caught:
        broker.run_hosted(["inbox", "--limit", "abc"])
    assert caught.value.code == "usage"


def test_run_hosted_refuses_a_command_that_belongs_in_the_client(monkeypatch, mail_env):
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "direct")
    with pytest.raises(Exception):
        broker.run_hosted(["doctor"])


# --- whether the host may have acted ---------------------------------------------


class _Connection:
    """A socket that connects or not, and then says nothing."""

    def __init__(self, *, connect_error: Exception | None = None):
        self.connect_error = connect_error

    def settimeout(self, value: float) -> None:
        pass

    def connect(self, path: str) -> None:
        if self.connect_error is not None:
            raise self.connect_error

    def sendall(self, data: bytes) -> None:
        pass

    def recv(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("connection", "sent"),
    [(_Connection(), True), (_Connection(connect_error=FileNotFoundError("gone")), False)],
    ids=["sent-then-closed", "never-connected"],
)
def test_a_failed_mail_event_says_whether_the_host_got_it(monkeypatch, connection, sent):
    """A draft retried after the host got it may already exist; one it never got cannot."""
    monkeypatch.setattr(broker, "socket_metadata", lambda: {"secure": True, "exists": True})
    monkeypatch.setattr(broker.socket, "socket", lambda *_args: connection)
    with pytest.raises(broker.HostedBrokerError) as caught:
        broker.mail_event({"verb": "draft-create", "draft": {}}, timeout=1)
    assert caught.value.extra["sent"] is sent


def test_status_carries_an_error_the_host_answered_with(monkeypatch):
    """It used to read as a healthy host with no permissions, so doctor told people to grant Full Disk Access."""
    monkeypatch.setattr(broker, "socket_metadata", lambda: {"secure": True, "exists": True})
    monkeypatch.setattr(broker, "_request", lambda payload, *, timeout: {
        "status": "error",
        "protocolVersion": broker.PROTOCOL_VERSION,
        "code": broker.HOST_UNHEALTHY_CODE,
        "message": "The engine's signature no longer checks out.",
    })
    result = broker.status()
    assert result["available"] is False
    assert result["errorCode"] == broker.HOST_UNHEALTHY_CODE
    assert result["error"] == "The engine's signature no longer checks out."


# --- what a person sees through the host -------------------------------------------


def _answer_with(monkeypatch, payload: dict) -> list[list[str]]:
    """Route to a fake host that answers every request with `payload` as JSON."""
    import base64

    sent: list[list[str]] = []

    def fake_request(request, *, timeout):
        sent.append(request["argv"])
        body = base64.b64encode(json.dumps(payload).encode()).decode()
        return {"protocolVersion": broker.PROTOCOL_VERSION, "stdoutBase64": body, "exitCode": 0}

    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.setattr(broker, "_request", fake_request)
    return sent


def test_a_hosted_list_without_json_gets_the_list_layout(monkeypatch, capsys):
    _answer_with(monkeypatch, {"status": "ok", "count": 1, "messages": [{"id": 7, "subject": "Hello"}]})
    assert broker.run(["inbox"], json_mode=False) == 0
    out = capsys.readouterr().out
    assert "Hello" in out
    assert out.rstrip().endswith("1 shown")


def test_a_hosted_list_with_json_is_passed_through_untouched(monkeypatch, capsys):
    payload = {"status": "ok", "count": 1, "messages": [{"id": 7, "subject": "Hello"}]}
    sent = _answer_with(monkeypatch, payload)
    assert broker.run(["inbox", "--json"], json_mode=True) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert sent == [["inbox", "--json"]]


def test_a_relative_save_folder_is_made_absolute_before_it_reaches_the_host(monkeypatch, tmp_path):
    """The engine runs with the signed app as its working directory. A relative
    folder would be created inside the app and break its seal."""
    from mailctl import broker

    monkeypatch.chdir(tmp_path)
    assert broker._absolute_save_dir(["attachments", "12", "--save", "out"]) == ["attachments", "12", "--save", str(tmp_path / "out")]
    assert broker._absolute_save_dir(["--json", "attachments", "12", "--save=out"])[-1] == f"--save={tmp_path / 'out'}"
    assert broker._absolute_save_dir(["search", "--save", "out"]) == ["search", "--save", "out"]


@pytest.mark.parametrize("answer", [
    {"code": "capability_host_unhealthy", "message": "hosted command exceeded its client deadline and was stopped."},
    {"code": "capability_host_timeout", "message": "The read did not finish before its deadline."},
])
def test_a_read_the_host_stopped_at_its_deadline_is_a_timeout(monkeypatch, capsys, answer):
    """An older host calls it unhealthy, which doctor and agents read as a broken install."""
    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.setattr(broker, "_request", lambda request, *, timeout: {"status": "error", **answer})
    assert broker.run(["inbox", "--json"], json_mode=True) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "capability_host_timeout"
    assert "Do not reinstall" in error["fix"]
    with pytest.raises(broker.HostedBrokerError) as raised:
        broker.run_hosted(["schema"])
    assert raised.value.code == "capability_host_timeout"


# --- `attachments --save` through the host: the client copies ---------------


def _host_runs_engine(monkeypatch, sent: list):
    """A fake host that runs the real engine as the host would, with CAPABILITY_HOST_ACTIVE."""
    import base64
    import contextlib
    import io

    from mailctl.engine.dispatch import run_hosted as engine_run

    def fake_request(request, *, timeout):
        sent.append(request["argv"])
        out = io.StringIO()
        with monkeypatch.context() as inside:
            inside.setenv(CAPABILITY_HOST_ACTIVE_ENV, "1")
            with contextlib.redirect_stdout(out):
                code = engine_run(request["argv"])
        body = base64.b64encode(out.getvalue().encode()).decode()
        return {"protocolVersion": broker.PROTOCOL_VERSION, "stdoutBase64": body, "exitCode": code}

    monkeypatch.setenv(CAPABILITY_HOST_MODE_ENV, "force")
    monkeypatch.setattr(broker, "_request", fake_request)


def test_a_hosted_save_lands_in_the_callers_folder_and_the_staging_is_removed(monkeypatch, capsys, mail_env, tmp_path):
    from pathlib import Path

    sent: list = []
    _host_runs_engine(monkeypatch, sent)
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "photo.png").write_bytes(b"older")
    assert broker.run(["attachments", "109000", "--sav", str(dest), "--json"], json_mode=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "export" not in payload
    [saved] = payload["saved"]
    assert saved["path"] == str(dest / "photo-2.png")
    assert Path(saved["path"]).read_bytes() == b"\x89PNG\r\n\x1a\nfake"
    assert saved["bytes"] == len(b"\x89PNG\r\n\x1a\nfake")
    assert (dest / "photo.png").read_bytes() == b"older"
    assert list((tmp_path / "support" / "exports").iterdir()) == []


def test_run_hosted_delivers_a_save_for_the_draft_commands(monkeypatch, mail_env, tmp_path):
    sent: list = []
    _host_runs_engine(monkeypatch, sent)
    monkeypatch.delenv(CAPABILITY_HOST_ACTIVE_ENV, raising=False)
    payload = broker.run_hosted(["attachments", "109000", "--save", str(tmp_path / "fwd")])
    assert payload["saved"][0]["path"] == str(tmp_path / "fwd" / "photo.png")
    assert list((tmp_path / "support" / "exports").iterdir()) == []


def test_a_staging_folder_the_host_did_not_make_is_not_touched(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep").write_text("keep")
    with pytest.raises(broker.SaveFailed):
        broker.deliver_exports({"export": {"staging": str(victim), "destination": str(tmp_path / "out")}, "saved": []})
    assert (victim / "keep").read_text() == "keep"


def test_the_client_refuses_to_copy_into_the_mail_folder(mail_env, tmp_path, monkeypatch):
    staging = tmp_path / "support" / "exports" / "export-abc"
    staging.mkdir(parents=True)
    (staging / "a.txt").write_text("x")
    with pytest.raises(broker.SaveFailed, match="Library/Mail"):
        broker.deliver_exports({
            "export": {"staging": str(staging), "destination": str(mail_env / "x")},
            "saved": [{"path": str(staging / "a.txt")}],
        })
    assert not (mail_env / "x").exists()
    assert not staging.exists()


def test_every_unique_prefix_of_save_is_made_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for flag in ("--s", "--sa", "--sav"):
        assert broker._absolute_save_dir(["attachments", "1", flag, "out"])[-1] == str(tmp_path / "out")
        assert broker._absolute_save_dir(["attachments", "1", f"{flag}=out"])[-1] == f"{flag}={tmp_path / 'out'}"


def test_restart_host_loads_a_service_launchd_does_not_have(monkeypatch, tmp_path):
    """doctor sends people here for "installed but not loaded", and kickstart cannot do that."""
    from mailctl import launch_agents

    plist = tmp_path / "host.plist"
    plist.write_bytes(b"")
    loaded = []
    monkeypatch.setattr("mailctl.paths.launch_agent_path", lambda: plist)
    monkeypatch.setattr(launch_agents, "bootstrap", lambda label, path: loaded.append(path))
    monkeypatch.setattr(broker.subprocess, "run", lambda argv, **_: broker.subprocess.CompletedProcess(argv, 113, "", "Could not find service"))
    assert broker.restart_host()["status"] == "restarted" and loaded == [plist]
    plist.unlink()
    assert broker.restart_host()["stderr"] == "Could not find service"



def test_index_build_runs_rounds_until_complete_and_ctrl_c_keeps_the_work(monkeypatch, capsys):
    """The host stops a command after about three minutes, so `index build`
    asks again, as `update`, until the engine says the index is complete. A
    round that re-indexes changed messages makes progress without adding rows."""
    import base64

    def answer(payload, exit_code=0):
        body = base64.b64encode(json.dumps(payload).encode()).decode()
        return {"status": "ok", "protocolVersion": broker.PROTOCOL_VERSION, "exitCode": exit_code,
                "stdoutBase64": body, "stderrBase64": ""}

    calls = []
    rounds = iter([answer({"complete": False, "built": 2000, "count": 4000}),
                   answer({"complete": False, "built": 2000, "count": 4000}),
                   answer({"complete": True, "built": 500, "count": 4500, "index": "ready"})])
    monkeypatch.setattr(broker, "_completion", lambda argv, **_: calls.append(argv) or next(rounds))
    assert broker.run(["index", "build"], json_mode=True) == 0
    assert calls == [["index", "build"], ["index", "update"], ["index", "update"]]
    out, err = capsys.readouterr()
    assert json.loads(out)["count"] == 4500
    assert err.count("Indexed 4,000 messages so far") == 2

    # A round that indexed nothing stops the loop and says how to go on.
    monkeypatch.setattr(broker, "_completion", lambda argv, **_: answer({"complete": False, "built": 0, "count": 4000}))
    assert broker.run(["index", "update"], json_mode=True) == 1
    assert "run `mailctl index update` to continue" in capsys.readouterr().err

    # A usage error keeps its own exit code.
    monkeypatch.setattr(broker, "_completion", lambda argv, **_: answer({}, exit_code=2))
    assert broker.run(["index", "build", "--bogus"], json_mode=True) == 2

    def interrupted(argv, **_):
        raise KeyboardInterrupt
    monkeypatch.setattr(broker, "_completion", interrupted)
    assert broker.run(["index", "update"]) == 130
    assert "run `mailctl index update` to continue" in capsys.readouterr().err
