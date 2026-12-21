"""doctor: a busy host is a queue problem, not a permission or store problem.

The Capability Host runs one command at a time. When `doctor` asks it for the
schema and the host is still busy with someone else's command, doctor learns
nothing about the Envelope Index. It used to record that silence as
"not readable", which sends a person to System Settings to re-grant Full Disk
Access that was never missing.
"""

from __future__ import annotations

from typing import Any

from mailctl import doctor
from mailctl.broker import HostBusy, HostTimeout


def _check(report: dict[str, Any], name: str) -> dict[str, Any]:
    for item in report["checks"]:
        if item["name"] == name:
            return item
    raise AssertionError(f"no {name} check in {[c['name'] for c in report['checks']]}")


def _effective(report: dict[str, Any]) -> dict[str, Any]:
    return report["access"]["effective"]


def _ready(report: dict[str, Any]) -> bool:
    return _effective(report)["ready"]


def _healthy_host() -> dict[str, Any]:
    """A host that is installed, answering, and holds Full Disk Access."""

    return {
        "installed": True,
        "available": True,
        "running": True,
        "protocolVersion": doctor.PROTOCOL_VERSION,
        "permissions": {"fullDiskAccess": "authorized"},
        "store": {"version": "V10", "envelopeIndexReadable": True, "accountsDatabaseReadable": True},
        "error": None,
    }


def _schema_ok() -> dict[str, Any]:
    return {
        "status": "ok",
        "properties": {"version": 10, "minor_version": 2},
        "store": {"accounts": 3, "mailboxes": 40},
        "features": {},
    }


def _build(monkeypatch, *, schema, host=None) -> dict[str, Any]:
    monkeypatch.setattr(doctor, "host_status", host or _healthy_host)

    def fake_run_hosted(argv, **kwargs):
        assert argv == ["schema", "--json"]
        if isinstance(schema, Exception):
            raise schema
        return schema

    monkeypatch.setattr(doctor, "run_hosted", fake_run_hosted)
    monkeypatch.setattr(doctor, "capability_host_mode", lambda: "auto")
    return doctor.build()


def test_schema_ok_reports_a_readable_index(monkeypatch):
    report = _build(monkeypatch, schema=_schema_ok())
    assert _check(report, "envelope_index")["status"] == "ok"
    assert _effective(report)["store"]["readable"] is True
    assert _ready(report) is True


def test_busy_host_does_not_claim_the_index_is_unreadable(monkeypatch):
    report = _build(monkeypatch, schema=HostBusy())
    check = _check(report, "envelope_index")
    assert check["status"] == "warn"
    assert "busy" in check["detail"]
    assert "not readable" not in check["detail"]
    # The advice must not send anyone to System Settings or make them reinstall.
    # Re-signing the host can reset the Full Disk Access grant, so a wrong
    # instruction here costs a manual repair.
    fix = check.get("fix", "")
    assert "unchanged" in fix
    assert "System Settings" not in fix
    assert "Grant Full Disk Access" not in fix
    assert "Do not reinstall" in fix
    # Full Disk Access was never in doubt.
    assert _check(report, "full_disk_access")["status"] == "ok"
    # We still learned nothing, so doctor stays conservative about readiness.
    assert _ready(report) is False


def test_timed_out_host_reports_the_timeout(monkeypatch):
    report = _build(monkeypatch, schema=HostTimeout())
    check = _check(report, "envelope_index")
    assert check["status"] == "warn"
    assert "timed out" in check["detail"]
    assert _ready(report) is False


def test_engine_not_ready_still_fails(monkeypatch):
    """A host that answers and says the engine is not ready is a real failure."""

    report = _build(monkeypatch, schema={"status": "error", "errorCode": "store_not_ready"})
    check = _check(report, "envelope_index")
    assert check["status"] == "fail"
    assert "not readable" in check["detail"]
    assert _ready(report) is False


def test_a_closed_mail_is_reported_as_closed(monkeypatch):
    """macOS cannot answer the Automation question about an app that is not running."""

    monkeypatch.setattr(doctor, "_automation_state", lambda **_kwargs: "mailNotRunning")
    report = _build(monkeypatch, schema=_schema_ok())
    check = _check(report, "automation")
    assert check["status"] == "warn"
    assert check["detail"] == "Apple Mail is not running"
    assert "Open Apple Mail" in check["fix"]
    assert "permissions automation" not in check["fix"]
    assert report["writes"]["reason"] == "mail_not_running"


def test_capabilities_says_read_write_when_mail_will_take_changes(monkeypatch):
    """An agent that read `accessLevel: read` told its user MailCTL could not archive."""

    for available, level in ((True, "read-write"), (False, "read")):
        monkeypatch.setattr(
            doctor,
            "build",
            lambda **_kwargs: {
                "access": {"effective": {"features": {}}},
                "writes": {"available": available},
                "capabilityHost": {"available": True, "error": None},
            },
        )
        report = doctor.capabilities()
        assert report["accessLevel"] == level
        assert report["capabilityHost"] == {"available": True, "reason": None}


def test_a_host_that_refuses_to_run_the_engine_says_reinstall(monkeypatch):
    """The app's seal or its protected Python no longer checks out. Telling the
    person to open Mail and let it sync, as doctor used to, fixes nothing."""
    from mailctl.broker import HostedBrokerError

    refused = HostedBrokerError("capability_host_unhealthy", "MailCTL's protected Python is missing or has been changed. Reinstall MailCTL.")
    report = _build(monkeypatch, schema=refused)
    check = _check(report, "envelope_index")
    assert check["status"] == "fail"
    assert "protected Python is missing" in check["detail"]
    assert "Reinstall MailCTL" in check["fix"] and "let it sync" not in check["fix"]
    assert report["fix"].startswith("Reinstall MailCTL")
    assert _ready(report) is False


def test_tailscale_funnel_on_fails_doctor(monkeypatch):
    # Funnel publishes port 443 to the internet, so /mailctl would be public.
    monkeypatch.setattr(
        doctor,
        "_mcp_status",
        lambda: {"clients": [], "tailscale": {"configured": True, "active": False, "funnel": True}},
    )
    monkeypatch.setattr("mailctl.mcp.tailscale.state_text", lambda view: "PUBLIC")
    report = _build(monkeypatch, schema=_schema_ok())
    check = _check(report, "mcp_tailscale")
    assert check["status"] == "fail"
    assert "Funnel off" in check["fix"]


def _host_with(access: str, **folders: str):
    """A host holding Choose Folders or Full Disk Access, as macOS 27.3 offers."""

    def status() -> dict[str, Any]:
        host = _healthy_host()
        state = {"mail": "authorized", "accounts": "authorized", "mailContainer": "authorized", **folders}
        host["permissions"] = {"fullDiskAccess": "authorized", "access": access, "folders": state}
        return host

    return status


def test_doctor_names_each_folder_a_choose_folders_grant_left_out(monkeypatch):
    """With Mail alone granted, reads work but account names and draft attachments break."""

    report = _build(monkeypatch, schema=_schema_ok(), host=_host_with("partial", accounts="denied", mailContainer="denied"))
    check = _check(report, "mail_folders")
    assert check["status"] == "fail"
    assert "~/Library/Accounts" in check["detail"] and "~/Library/Containers/com.apple.mail" in check["detail"]
    assert "~/Library/Mail," not in check["detail"]
    assert "Files & Folders" in check["fix"] and "Full Disk Access" in check["fix"]
    assert report["ok"] is False


def test_doctor_accepts_either_access_method(monkeypatch):
    for access, named in (("folders", "Choose Folders"), ("fullDiskAccess", "Full Disk Access")):
        report = _build(monkeypatch, schema=_schema_ok(), host=_host_with(access))
        check = _check(report, "mail_folders")
        assert check["status"] == "ok"
        assert named in check["detail"]
        assert report["capabilityHost"]["permissions"]["access"] == access
        assert report["ok"] is True
