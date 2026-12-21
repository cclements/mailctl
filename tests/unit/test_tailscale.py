"""Endpoint config and token, Tailscale detection and Serve mounts, LaunchAgent plist, and remote snippets."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mailctl.mcp import http_transport, tailscale


@pytest.fixture(autouse=True)
def _no_real_tailscale(monkeypatch, tmp_path):
    """No test here may run this Mac's tailscale command; each one fakes it."""
    monkeypatch.setenv("MAILCTL_TAILSCALE_PATH", str(tmp_path / "no-tailscale"))


def _runner(payload: dict, monkeypatch: pytest.MonkeyPatch, calls: list | None = None):
    def run(argv, **kwargs):
        if calls is not None:
            calls.append(argv)
        if "status" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailscale.subprocess, "run", run)


def test_tailscale_status_reports_ips_and_https(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "BackendState": "Running",
        "Self": {"DNSName": "mac.example.ts.net.", "TailscaleIPs": ["100.1.2.3"]},
        "CertDomains": ["mac.example.ts.net"],
        "CurrentTailnet": {"MagicDNSEnabled": True},
    }
    _runner(payload, monkeypatch)
    status = tailscale.tailscale_status()
    assert status["ready"] and status["dnsName"] == "mac.example.ts.net"
    assert status["ips"] == ["100.1.2.3"] and status["https"] is True and status["magicDNS"] is True
    payload["CertDomains"] = []
    assert tailscale.tailscale_status()["https"] is False


def test_path_mounts_are_read_published_and_withdrawn(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    serve = {
        "Web": {
            "mac.example.ts.net:443": {
                "Handlers": {
                    "/": {"Proxy": "http://127.0.0.1:1"},
                    "/mailctl": {"Proxy": "http://127.0.0.1:7365"},
                }
            }
        }
    }
    _runner(serve, monkeypatch, calls)
    assert tailscale.mount_target("/mailctl") == "http://127.0.0.1:7365"
    assert tailscale.mount_target("/remctl") is None
    tailscale.publish_path(path="/mailctl", target="http://127.0.0.1:7365")
    assert calls[-1] == [
        "/opt/tailscale",
        "serve",
        "--bg",
        "--yes",
        "--https=443",
        "--set-path=/mailctl",
        "http://127.0.0.1:7365",
    ]
    assert "funnel" not in " ".join(calls[-1]).lower()
    with pytest.raises(tailscale.TailnetError, match="already serves"):
        tailscale.publish_path(path="/mailctl", target="http://127.0.0.1:9999")
    with pytest.raises(tailscale.TailnetError, match="non-loopback"):
        tailscale.publish_path(path="/mailctl", target="http://0.0.0.0:7365")
    tailscale.withdraw_path(path="/mailctl")
    assert calls[-1] == ["/opt/tailscale", "serve", "--yes", "--https=443", "--set-path=/mailctl", "off"]


def test_publish_explains_a_missing_https_certificate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))

    def run(argv, **kwargs):
        if "status" in argv:
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        return subprocess.CompletedProcess(argv, 1, "", "error: HTTPS certs are not enabled for this tailnet")

    monkeypatch.setattr(tailscale.subprocess, "run", run)
    with pytest.raises(tailscale.TailnetError, match="admin console"):
        tailscale.publish_path(path="/mailctl", target="http://127.0.0.1:7365")


def test_agent_plist_and_remote_snippets() -> None:
    config = {"port": 7365, "token": "tok", "tailscale": {"hostname": "mac.example.ts.net", "path": "/mailctl"}}
    assert tailscale.tailscale_url(config) == "https://mac.example.ts.net/mailctl"
    snippets = tailscale.remote_snippets(config)
    assert "headersHelper" in snippets["claude-code"]
    assert "Bearer tok" not in json.dumps(snippets)
    assert "http_headers_helper" in snippets["codex"]
    bridge = json.loads(snippets["claude-desktop"])["mcpServers"]["mailctl"]["args"][1]
    # Pinned: whatever version npm serves would otherwise get the token.
    assert f"npx -y mcp-remote@{tailscale.MCP_REMOTE_VERSION} " in bridge
    assert tailscale.MCP_REMOTE_VERSION.count(".") == 2 and tailscale.MCP_REMOTE_VERSION[0].isdigit()
    assert "env" not in json.loads(snippets["json"])["mcpServers"]["mailctl"]
    text = tailscale.snippet_text(config)
    assert "https://mac.example.ts.net/mailctl" in text and "claude mcp add" in text


def test_install_fails_closed_without_prerequisites(monkeypatch: pytest.MonkeyPatch) -> None:
    for status, fragment in (
        ({"installed": False, "ready": False, "dnsName": None, "ips": [], "https": False}, "not installed"),
        ({"installed": True, "ready": False, "dnsName": None, "ips": [], "https": False}, "not connected"),
        ({"installed": True, "ready": True, "dnsName": "m.ts.net", "ips": [], "https": False}, "HTTPS"),
    ):
        monkeypatch.setattr(tailscale, "tailscale_status", lambda status=status: status)
        result = tailscale.install(Path("/x/mailctl"))
        assert result["ok"] is False and fragment in result["error"]


def test_remove_withdraws_only_its_own_mount(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    monkeypatch.setattr(
        tailscale,
        "load_http_config",
        lambda path=None: {"port": 7365, "token": "tok", "tailscale": {"hostname": "m.ts.net"}},
    )
    saved: list = []
    monkeypatch.setattr(tailscale, "save_http_config", lambda config, path=None: saved.append(config))
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: {"ok": True, "removed": True})
    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))

    def serving(target: str | None) -> dict:
        return {"Web": {"m.ts.net:443": {"Handlers": {"/mailctl": {"Proxy": target}}}}} if target else {}

    monkeypatch.setattr(tailscale, "_serve_status", lambda: serving("http://127.0.0.1:9999"))
    monkeypatch.setattr(tailscale, "withdraw_path", lambda *, path: calls.append(path))
    result = tailscale.remove()
    assert result["ok"] and calls == [], "a mount that points elsewhere is left alone"
    assert "tailscale" not in saved[-1]
    # Ours until it is withdrawn, then gone.
    monkeypatch.setattr(tailscale, "_serve_status", lambda: serving(None if calls else "http://127.0.0.1:7365"))
    assert tailscale.remove()["ok"]
    assert calls == ["/mailctl"]


def test_state_text_covers_every_state() -> None:
    assert tailscale.state_text({"installed": False}) == "Tailscale not installed"
    assert "serving at https://m.ts.net/mailctl" == tailscale.state_text(
        {"installed": True, "configured": True, "active": True, "url": "https://m.ts.net/mailctl"}
    )
    assert "install tailscale" in tailscale.state_text(
        {"installed": True, "configured": True, "active": False, "agentRunning": False, "served": False, "healthy": False}
    )
    assert "no HTTPS certificate" in tailscale.state_text(
        {"installed": True, "configured": False, "ready": True, "https": False}
    )


@pytest.mark.parametrize("rotating", [False, True])
@pytest.mark.parametrize("json_mode", [False, True])
def test_token_commands_never_print_secrets(monkeypatch, capsys, rotating, json_mode):
    import argparse
    from mailctl.mcp import cli, installers
    secret = "secret-that-must-not-appear"
    monkeypatch.setattr(http_transport, "load_http_config", lambda: {"token": secret})
    monkeypatch.setattr(http_transport, "rotate_http_token", lambda: {"token": secret})
    copied = []
    monkeypatch.setattr(installers, "copy_secret", lambda text: copied.append(text) or True)
    assert cli.run_token(argparse.Namespace(rotate=rotating, copy=True), json_mode) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert copied == [secret]


def _remove_env(monkeypatch, *, mount_after: str | None, agent: dict, status_fails: bool = False) -> tuple[list, list]:
    """remove() with Tailscale and launchd replaced: the mount reads ours until withdrawn."""
    config = {"port": 7365, "token": "tok", "tailscale": {"hostname": "m.ts.net"}}
    monkeypatch.setattr(tailscale, "load_http_config", lambda path=None: dict(config))
    saved: list = []
    monkeypatch.setattr(tailscale, "save_http_config", lambda config, path=None: saved.append(config))
    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))
    withdrawn: list = []

    def serve_status():
        if status_fails:
            return None
        target = mount_after if withdrawn else "http://127.0.0.1:7365"
        if target is None:
            return {}
        return {"Web": {"m.ts.net:443": {"Handlers": {"/mailctl": {"Proxy": target}}}}}

    monkeypatch.setattr(tailscale, "_serve_status", serve_status)
    monkeypatch.setattr(tailscale, "withdraw_path", lambda *, path: withdrawn.append(path))
    agents: list = []
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: agents.append(1) or agent)
    return saved, agents


def test_remove_is_not_ok_while_the_mount_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to ignore the withdrawal, clear the config and answer ok."""
    saved, agents = _remove_env(monkeypatch, mount_after="http://127.0.0.1:7365", agent={"ok": True, "removed": True})
    result = tailscale.remove()
    assert result["ok"] is False and "still serves /mailctl" in result["error"]
    assert saved == [] and agents == [], "config and service are kept for the retry"


def test_remove_is_not_ok_when_tailscale_does_not_say_what_it_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    """A status Tailscale failed to give used to read as "nothing is served", and the answer was ok."""
    saved, agents = _remove_env(monkeypatch, mount_after=None, agent={"ok": True, "removed": True}, status_fails=True)
    result = tailscale.remove()
    assert result["ok"] is False and "did not say" in result["error"]
    assert saved == [] and agents == [], "config and service are kept for the retry"


def test_remove_after_an_earlier_disconnect_does_not_need_tailscale(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token stays after a disconnect. With Tailscale quit, removing again was refused."""
    monkeypatch.setattr(tailscale, "load_http_config", lambda path=None: {"port": 7365, "token": "tok"})
    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailscale, "_serve_status", lambda: None)
    monkeypatch.setattr(tailscale, "remove_http_agent", lambda: {"ok": True, "removed": False})
    assert tailscale.remove()["ok"] is True


@pytest.mark.parametrize("answers", [True, False])
def test_a_port_change_moves_the_mount_or_keeps_the_old_port(monkeypatch: pytest.MonkeyPatch, answers: bool) -> None:
    """MailCTL took its own mount on the old port for another program's, and kept the new port anyway."""
    mounts = {"/mailctl": {"Proxy": "http://127.0.0.1:7365"}}
    ready = {"installed": True, "ready": True, "dnsName": "m.ts.net", "ips": [], "https": True}
    http_transport.save_http_config({"port": 7365, "token": "tok", "tailscale": {"hostname": "m.ts.net"}})
    monkeypatch.setattr(tailscale, "tailscale_path", lambda: Path("/opt/tailscale"))
    monkeypatch.setattr(tailscale, "tailscale_status", lambda: ready)
    monkeypatch.setattr(tailscale, "_serve_status", lambda: {"Web": {"m.ts.net:443": {"Handlers": mounts}}})
    monkeypatch.setattr(tailscale.time, "sleep", lambda _s: None)
    started: list = []
    monkeypatch.setattr(tailscale, "install_http_agent",
                        lambda _launcher: started.append(http_transport.load_http_config()["port"]) or {"ok": True})
    monkeypatch.setattr(tailscale, "http_health", lambda _config: {"ok": answers, "name": "mailctl"})

    def serve(arguments, *, timeout):
        mounts["/mailctl"]["Proxy"] = arguments[-1]
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(tailscale, "_run", serve)
    assert tailscale.install(Path("/x/mailctl"), port=9001)["ok"] is answers
    port = 9001 if answers else 7365
    assert http_transport.load_http_config()["port"] == started[-1] == port
    assert mounts["/mailctl"]["Proxy"] == f"http://127.0.0.1:{port}"


def test_remove_is_not_ok_while_the_service_stays_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    saved, _ = _remove_env(monkeypatch, mount_after=None, agent={"ok": False, "removed": False, "error": "launchd did not stop it"})
    result = tailscale.remove()
    assert result["ok"] is False and "still loaded" in result["error"]
    assert saved == []


def test_install_publishes_only_after_mailctl_answers_on_the_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to publish first, so a program already on the port was put on the tailnet."""
    ready = {"installed": True, "ready": True, "dnsName": "m.ts.net", "ips": [], "https": True}
    monkeypatch.setattr(tailscale, "tailscale_status", lambda: ready)
    monkeypatch.setattr(tailscale, "ensure_http_config", lambda port=None: {"port": 7365, "token": "tok"})
    monkeypatch.setattr(tailscale, "save_http_config", lambda config, path=None: None)
    monkeypatch.setattr(tailscale, "install_http_agent", lambda launcher: {"ok": True})
    monkeypatch.setattr(tailscale.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(tailscale, "_serve_status", lambda: {})
    published: list = []
    monkeypatch.setattr(tailscale, "publish_path", lambda *, path, target, previous=None: published.append((path, target)))
    answer = {"ok": True, "name": "someone-else"}
    monkeypatch.setattr(tailscale, "http_health", lambda config: dict(answer))
    result = tailscale.install(Path("/x/mailctl"))
    assert result["ok"] is False and "nothing was published" in result["error"]
    assert published == []
    answer["name"] = "mailctl"
    result = tailscale.install(Path("/x/mailctl"))
    assert result["ok"] is True and published == [("/mailctl", "http://127.0.0.1:7365")]


FUNNEL_ON = {
    "TCP": {"443": {"HTTPS": True}},
    "Web": {"m.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}},
    "AllowFunnel": {"m.ts.net:443": True},
}


def test_install_refuses_a_port_with_funnel_on_and_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serving /mailctl there would put it on the internet, and turn Funnel off for the other service."""
    ready = {"installed": True, "ready": True, "dnsName": "m.ts.net", "ips": [], "https": True}
    monkeypatch.setattr(tailscale, "tailscale_status", lambda: ready)
    monkeypatch.setattr(tailscale, "_serve_status", lambda: FUNNEL_ON)
    monkeypatch.setattr(tailscale, "ensure_http_config", lambda port=None: pytest.fail("minted a token"))
    monkeypatch.setattr(tailscale, "install_http_agent", lambda launcher: pytest.fail("started the service"))
    result = tailscale.install(Path("/x/mailctl"))
    assert result["ok"] is False and "Funnel is on for port 443" in result["error"]
    calls: list = []
    _runner(FUNNEL_ON, monkeypatch, calls)
    with pytest.raises(tailscale.TailnetError, match="Funnel"):
        tailscale.publish_path(path="/mailctl", target="http://127.0.0.1:7365")
    assert all("--set-path=/mailctl" not in call for call in calls)


def test_status_and_doctor_fail_while_funnel_is_on(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from mailctl.mcp import cli, installers

    config = {"port": 7365, "token": "tok", "tailscale": {"hostname": "m.ts.net", "path": "/mailctl"}}
    serving = {**FUNNEL_ON, "Web": {"m.ts.net:443": {"Handlers": {"/mailctl": {"Proxy": "http://127.0.0.1:7365"}}}}}
    monkeypatch.setattr(tailscale, "tailscale_status", lambda: {"installed": True, "ready": True, "dnsName": "m.ts.net", "https": True})
    monkeypatch.setattr(tailscale, "load_http_config", lambda path=None: config)
    monkeypatch.setattr(tailscale, "http_agent_status", lambda: {"running": True})
    monkeypatch.setattr(tailscale, "http_health", lambda config: {"ok": True, "name": "mailctl"})
    monkeypatch.setattr(tailscale, "_serve_status", lambda: serving)
    view = tailscale.overview()
    assert view["served"] is True and view["funnel"] is True and view["active"] is False
    assert tailscale.state_text(view).startswith("PUBLIC: Tailscale Funnel is on")
    monkeypatch.setattr(installers, "status", lambda: {"launcher": "/x/mailctl", "clients": [], "tailscale": view})
    assert cli.run_mcp_doctor(json_mode=False) == 1
    assert "Funnel is on" in capsys.readouterr().out
    # Funnel on another port is not this endpoint's business.
    monkeypatch.setattr(tailscale, "_serve_status", lambda: {**serving, "AllowFunnel": {"m.ts.net:8443": True}})
    assert tailscale.overview()["active"] is True


def test_a_folder_that_cannot_be_read_does_not_stop_the_search(monkeypatch):
    """A Mac where `/usr/local/bin` is closed to the user: `mailctl mcp status` crashed."""
    app = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"

    def stat(path, *args, **kwargs):
        if str(path).startswith("/usr/local/bin"):
            raise PermissionError(13, "Permission denied", str(path))
        if str(path) == app:
            return real("/bin/sh")
        raise FileNotFoundError(2, "No such file", str(path))

    real = os.stat
    monkeypatch.delenv("MAILCTL_TAILSCALE_PATH", raising=False)
    monkeypatch.setattr(tailscale.shutil, "which", lambda name: None)
    monkeypatch.setattr(os, "stat", stat)
    try:
        found = tailscale.tailscale_path()
    finally:
        monkeypatch.undo()
    assert found == Path(app)
