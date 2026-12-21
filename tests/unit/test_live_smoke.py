"""The installed-host smoke check must be read-only and report failed reads."""
from pathlib import Path
import importlib.util
import subprocess

import pytest

spec = importlib.util.spec_from_file_location(
    "live_smoke", Path(__file__).parents[1] / "live" / "live_smoke.py"
)
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


@pytest.mark.parametrize("failure", ["ok", "partial", "doctor", "show", "non_json", "empty"])
def test_smoke_checks_read_results_without_changing_mail(monkeypatch, tmp_path, failure):
    from mailctl.capability_policy import HOSTED_READ_COMMANDS

    calls = []

    def run(args, **kwargs):
        verb = args[0]
        calls.append(verb)
        payload = {"status": "ok", "count": 1, "messages": [{"id": 12}]}
        error = None
        rc = 0
        if verb == "doctor":
            payload["access"] = {"effective": {"route": "capabilityHost", "ready": failure != "doctor"}}
        if verb == "show" and failure == "show":
            rc, payload, error = 1, None, {"code": "internal"}
        if verb == "show" and failure == "partial":
            payload.update(status="partial", bodyAvailability="not_downloaded", warnings=["emlx_missing"])
        if verb == "show" and failure == "non_json":
            payload = "not JSON"
        if verb == "inbox" and failure == "empty":
            payload.update(count=0, messages=[])
        if args in (["search", "unknown-token:value"], ["show", "not-a-message-id"]):
            rc, payload = 2, None
            error = {"code": "invalid_query" if verb == "search" else "usage"}
        return {"returncode": rc, "stdout": payload, "stderr": error}

    # A real owner-only socket is unnecessary here; check only the report contract.
    sock = tmp_path / "socket"
    sock.touch(mode=0o600)
    monkeypatch.setattr(smoke, "socket_path", lambda: sock)
    monkeypatch.setattr(smoke, "run_mailctl", run)
    report = smoke.smoke()
    assert set(calls) <= HOSTED_READ_COMMANDS | {"doctor"}
    assert report["status"] == ("ok" if failure in {"ok", "partial", "empty"} else "error")
    if failure == "empty":
        assert next(c for c in report["checks"] if c["name"] == "one-message")["skipped"]


def test_command_timeout_is_a_reported_failure(monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("mailctl", 30)
    monkeypatch.setattr(smoke.subprocess, "run", timeout)
    result = smoke.run_mailctl(["inbox"])
    assert not smoke._succeeded(result)
    assert result["stderr"]["code"] == "smoke_command_failed"
