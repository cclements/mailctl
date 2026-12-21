"""doctor must tell a host that is down from one that is merely busy.

Both reach the client the same way - the broker retries each of them - so the
only thing that separates them by the time doctor reports is the error code.
They need different advice: a busy host will answer if you wait, a dead one
will not answer until it is restarted.

These drive `doctor.build()` against a real orphan socket, which is the state a
host leaves behind when it dies: it unlinks its socket only on a clean stop, so
the file survives, looks healthy, and refuses every connection.
"""

from __future__ import annotations

import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from mailctl import broker, doctor


@pytest.fixture
def orphan_socket(monkeypatch):
    """Leave a secure socket file with no listener to simulate a stopped host."""
    # macOS limits Unix socket paths to 104 bytes; pytest's temp path exceeds it.
    with tempfile.TemporaryDirectory(prefix="mctl-", dir="/tmp") as directory:
        path = Path(directory) / "host.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            os.chmod(path, 0o600)
        assert stat.S_ISSOCK(path.lstat().st_mode)
        monkeypatch.setenv("MAILCTL_CAPABILITY_HOST_SOCKET", str(path))
        monkeypatch.setattr(broker.time, "sleep", lambda delay: None)
        yield path


def _check(report, check_id):
    for check in report.get("checks", []):
        if check.get("name") == check_id:
            return check
    raise AssertionError(f"no {check_id} check in {[c.get('name') for c in report.get('checks', [])]}")


def test_a_dead_host_reports_its_own_code(orphan_socket):
    result = broker.status(timeout=1)
    assert result["errorCode"] == broker.HOST_DOWN_CODE
    assert result["errorCode"] != broker.HOST_BUSY_CODE


def test_doctor_never_calls_a_dead_host_busy(orphan_socket):
    report = doctor.build()
    said = []
    for check in report.get("checks", []):
        for field in ("detail", "fix"):
            text = check.get(field)
            if isinstance(text, str) and "busy" in text.lower():
                said.append(f"{check.get('name')}.{field}: {text}")
    assert not said, "a host that is down was described as busy:\n" + "\n".join(said)


def test_doctor_points_at_restart_not_reinstall(orphan_socket):
    report = doctor.build()
    socket_check = _check(report, "capability_host_socket")
    assert "not answering" in socket_check["detail"]
    fix = socket_check["fix"]
    assert "restart-host" in fix
    assert "Do not reinstall" in fix

    fda = _check(report, "full_disk_access")
    assert fda["status"] == "warn", "a dead host says nothing about Full Disk Access"
    assert "not answering" in fda["detail"]


def test_a_busy_host_still_reads_as_busy(monkeypatch):
    """The other half of the pair: the busy wording must survive this change."""
    monkeypatch.setattr(
        doctor,
        "host_status",
        lambda **_: {
            **{k: v for k, v in _EMPTY.items()},
            "error": "MailCTL Capability Host is busy with another command. Retry shortly.",
            "errorCode": broker.HOST_BUSY_CODE,
        },
    )
    report = doctor.build()
    fda = _check(report, "full_disk_access")
    assert "busy" in fda["detail"]
    assert "restart-host" not in fda["fix"], "a busy host is not restarted, it is waited for"


_EMPTY = {
    "status": "error",
    "installed": True,
    "available": False,
    "ready": False,
    "fullReady": False,
    "running": False,
    "protocolVersion": None,
    "socket": {"exists": True, "secure": True, "error": None},
    "launchAgent": {},
    "app": {},
    "permissions": None,
    "store": None,
    "error": None,
    "errorCode": None,
}
