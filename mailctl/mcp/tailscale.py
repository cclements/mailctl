"""Serve the MCP endpoint to the user's other devices over Tailscale.

``mailctl mcp install tailscale`` mints a token, installs the LaunchAgent that
runs ``mailctl mcp serve --http`` on loopback, and mounts it at
``https://<mac>.<tailnet>.ts.net/mailctl`` with Tailscale Serve. Tailscale
terminates HTTPS and only tailnet devices can reach it. Funnel (public
exposure) is never used: install refuses a port where it is on, and status and
doctor report it as a failure. Other services can use other paths on the same
port.
"""

from __future__ import annotations

import json
import os
import shutil
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import HTTP_DEFAULT_PORT, SERVER_NAME
from .http_transport import (
    ensure_http_config,
    http_agent_status,
    http_health,
    install_http_agent,
    load_http_config,
    remove_http_agent,
    save_http_config,
)
from .uploads import UploadStore

TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download/mac"
MOUNT_PATH = f"/{SERVER_NAME}"
CLIENT_ID = "tailscale"
CLIENT_NAME = "Your other devices (Tailscale)"
STATUS_LIMIT = 1024 * 1024
SERVE_TIMEOUT = 20
WITHDRAW_TIMEOUT = 15


class TailnetError(RuntimeError):
    """A Tailscale Serve operation could not be completed."""


def tailscale_path() -> Path | None:
    override = os.environ.get("MAILCTL_TAILSCALE_PATH")
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None
    found = shutil.which("tailscale")
    if found:
        return Path(found)
    for candidate in (
        Path("/usr/local/bin/tailscale"),
        Path("/opt/homebrew/bin/tailscale"),
        Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
    ):
        # `Path.is_file` raises where a folder cannot be read; this answers False.
        if os.path.isfile(candidate):
            return candidate
    return None


def _run(arguments: list[str], *, timeout: int) -> subprocess.CompletedProcess | None:
    binary = tailscale_path()
    if not binary:
        return None
    try:
        return subprocess.run(
            [str(binary), *arguments],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _bounded_json(proc: subprocess.CompletedProcess | None) -> dict:
    if proc is None or proc.returncode != 0:
        return {}
    stdout = proc.stdout if isinstance(proc.stdout, str) else ""
    if len(stdout.encode("utf-8")) > STATUS_LIMIT:
        return {}
    try:
        payload = json.loads(stdout)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def tailscale_status() -> dict[str, Any]:
    """Describe whether Tailscale is installed and signed in.

    Readiness is ``BackendState == "Running"`` plus a tailnet name. ``Self.Online``
    is reported but not part of the gate: it flaps on a node that is already
    serving traffic. A present ``Online`` of an unexpected type still fails
    closed, because that means an unfamiliar payload shape.
    """

    binary = tailscale_path()
    if not binary:
        return {
            "installed": False,
            "ready": False,
            "state": "not_installed",
            "downloadUrl": TAILSCALE_DOWNLOAD_URL,
        }
    payload = _bounded_json(_run(["status", "--json"], timeout=8))
    self_info = payload.get("Self") if isinstance(payload.get("Self"), dict) else {}
    raw_dns_name = self_info.get("DNSName")
    dns_name = raw_dns_name.rstrip(".") if isinstance(raw_dns_name, str) else ""
    raw_backend = payload.get("BackendState")
    backend = raw_backend if isinstance(raw_backend, str) and raw_backend else "Unknown"
    raw_online = self_info.get("Online")
    known_shape = raw_online is None or isinstance(raw_online, bool)
    online = raw_online if isinstance(raw_online, bool) else known_shape
    ready = backend == "Running" and bool(dns_name) and known_shape
    raw_ips = self_info.get("TailscaleIPs")
    ips = [ip for ip in raw_ips if isinstance(ip, str)] if isinstance(raw_ips, list) else []
    cert_domains = payload.get("CertDomains")
    tailnet = payload.get("CurrentTailnet") if isinstance(payload.get("CurrentTailnet"), dict) else {}
    return {
        "installed": True,
        "path": str(binary),
        "ready": ready,
        "state": "ready" if ready else "needs_sign_in",
        "backendState": backend,
        "online": online,
        "dnsName": dns_name or None,
        "ips": ips,
        "magicDNS": bool(tailnet.get("MagicDNSEnabled")),
        "https": bool(dns_name and isinstance(cert_domains, list) and dns_name in cert_domains),
        "downloadUrl": TAILSCALE_DOWNLOAD_URL,
    }


def _serve_status() -> dict | None:
    """Tailscale Serve's configuration, or None when Tailscale did not say."""

    proc = _run(["serve", "status", "--json"], timeout=8)
    if proc is None or proc.returncode != 0:
        return None
    return _bounded_json(proc)


def mount_target(path: str, *, status: dict | None = None) -> str | None:
    """Return the loopback target mounted at ``path`` on port 443, or None."""

    payload = status if status is not None else (_serve_status() or {})
    web = payload.get("Web")
    if not isinstance(web, dict):
        return None
    for key, value in web.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        _, separator, raw_port = key.rpartition(":")
        if separator and raw_port != "443":
            continue
        handlers = value.get("Handlers")
        handler = handlers.get(path) if isinstance(handlers, dict) else None
        proxy = handler.get("Proxy") if isinstance(handler, dict) else None
        if isinstance(proxy, str):
            return proxy
    return None


FUNNEL_ERROR = (
    "Tailscale Funnel is on for port 443 on this Mac, so whatever is served there is on the "
    "public internet. MailCTL serves only to your own devices, and setting it up on that port "
    "would also turn Funnel off for the service that uses it, so nothing was changed. Turn "
    "Funnel off for port 443 (`tailscale funnel status` shows it), then rerun."
)


def funnel_on(status: dict | None) -> bool:
    """Whether Tailscale Funnel is on for port 443, from `tailscale serve status --json`.

    Funnel is set per host and port (`AllowFunnel: {"<host>:443": true}`). With
    it on, /mailctl is reachable from the internet with only the token in front.
    """
    allow = (status or {}).get("AllowFunnel")
    if not isinstance(allow, dict):
        return False
    return any(
        value is True and isinstance(key, str) and key.rpartition(":")[2] == "443"
        for key, value in allow.items()
    )


def publish_path(*, path: str, target: str, previous: str | None = None) -> None:
    """Mount a loopback target at ``path`` on the tailnet's HTTPS port 443.

    Serve only. Funnel is never used, and a port where Funnel is on is refused.
    `previous` is MailCTL's own target before a port change, which it may replace.
    """

    parsed = urlsplit(target)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise TailnetError(f"refusing to publish a non-loopback target: {target}")
    if not path.startswith("/") or len(path) < 2:
        raise TailnetError(f"invalid mount path: {path!r}")
    if not tailscale_path():
        raise TailnetError("Tailscale is not installed; install it from " + TAILSCALE_DOWNLOAD_URL)
    current = _serve_status() or {}
    if funnel_on(current):
        raise TailnetError(FUNNEL_ERROR)
    existing = mount_target(path, status=current)
    if existing and existing.rstrip("/") not in (target.rstrip("/"), previous):
        raise TailnetError(
            f"{path} on the tailnet already serves {existing}; clear it with "
            f"'tailscale serve --https=443 --set-path={path} off'"
        )
    proc = _run(
        ["serve", "--bg", "--yes", "--https=443", f"--set-path={path}", target],
        timeout=SERVE_TIMEOUT,
    )
    if proc is None:
        raise TailnetError("could not run the tailscale command")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "tailscale serve failed").strip()
        lowered = detail.lower()
        if "https" in lowered or "cert" in lowered or "magicdns" in lowered:
            detail += (
                " Enable MagicDNS and HTTPS certificates for your tailnet in the "
                "Tailscale admin console (DNS page), then retry."
            )
        raise TailnetError(f"could not configure Tailscale Serve: {detail}")


def withdraw_path(*, path: str) -> None:
    """Remove a path mount. Best effort: teardown must never raise."""

    if not path.startswith("/") or len(path) < 2:
        return
    _run(["serve", "--yes", "--https=443", f"--set-path={path}", "off"], timeout=WITHDRAW_TIMEOUT)


def _target(config: dict[str, Any]) -> str:
    return f"http://127.0.0.1:{config.get('port', HTTP_DEFAULT_PORT)}"


def tailscale_url(config: dict[str, Any] | None) -> str | None:
    tailscale = config.get("tailscale") if isinstance(config, dict) and isinstance(config.get("tailscale"), dict) else None
    if not tailscale or not tailscale.get("hostname"):
        return None
    return f"https://{tailscale['hostname']}{tailscale.get('path') or MOUNT_PATH}"


def install(launcher: Path, *, port: int | None = None) -> dict[str, Any]:
    """Expose the MCP server to the tailnet: token, LaunchAgent, and Serve mount."""

    status = tailscale_status()
    entry: dict[str, Any] = {"client": CLIENT_ID, "name": CLIENT_NAME, "strategy": CLIENT_ID}
    if not status["installed"]:
        return {
            **entry,
            "ok": False,
            "error": f"Tailscale is not installed on this Mac. Install it from {TAILSCALE_DOWNLOAD_URL}, sign in, then rerun.",
        }
    if not status["ready"] or not status["dnsName"]:
        return {**entry, "ok": False, "error": "Tailscale is installed but not connected. Open Tailscale, sign in, then rerun."}
    if not status["https"]:
        return {
            **entry,
            "ok": False,
            "error": "This tailnet has no HTTPS certificate for this Mac. Enable MagicDNS and HTTPS certificates in the Tailscale admin console (DNS page), then rerun.",
        }
    if funnel_on(_serve_status()):
        return {**entry, "ok": False, "error": FUNNEL_ERROR}
    saved = load_http_config() or {}
    previous = _target(saved) if saved.get("tailscale") else None
    config = ensure_http_config(port=port)
    config["tailscale"] = {"hostname": status["dnsName"], "ips": status["ips"], "path": MOUNT_PATH}
    save_http_config(config)

    def keep_old_port() -> None:
        # The mount still points at the old port, so go on serving there.
        if previous and previous != _target(config) and mount_target(MOUNT_PATH) != _target(config):
            save_http_config(saved)
            install_http_agent(launcher)

    agent = install_http_agent(launcher)
    if not agent["ok"]:
        keep_old_port()
        return {**entry, "ok": False, "error": f"Could not start the endpoint service: {agent['error']}"}
    # Publish only once the port answers as MailCTL. If another program holds
    # it, MailCTL cannot bind, and publishing would put that program on the
    # tailnet at /mailctl.
    health = http_health(config)
    for _ in range(20):
        if _ours(health):
            break
        time.sleep(0.25)
        health = http_health(config)
    if not _ours(health):
        keep_old_port()
        return {
            **entry,
            "ok": False,
            "error": f"The endpoint service did not answer as MailCTL on port {config['port']}, so nothing "
            "was published to the tailnet. If another program uses that port, rerun with --port.",
            "health": health,
            "agent": agent,
        }
    try:
        publish_path(path=MOUNT_PATH, target=_target(config), previous=previous)
    except TailnetError as exc:
        keep_old_port()
        return {**entry, "ok": False, "error": str(exc), "agent": agent}
    return {
        **entry,
        "ok": True,
        "error": None,
        "verified": True,
        "url": tailscale_url(config),
        "port": config["port"],
        "health": health,
        "agent": agent,
        "snippets": remote_snippets(config),
        "snippetText": snippet_text(config),
        "note": "Devices on your tailnet can now connect with the token. Reprint the commands with `mailctl mcp config --for tailscale`.",
    }


def _ours(health: dict[str, Any]) -> bool:
    return bool(health.get("ok")) and health.get("name") == SERVER_NAME


def remove() -> dict[str, Any]:
    """Stop serving. The token stays so reconnecting later keeps existing devices working.

    Each step is checked afterwards. If the mount is still ours or the service
    is still loaded, the answer is not ok and the config keeps its Tailscale
    entry, so status still shows it and a retry knows what to remove.
    """

    entry = {"client": CLIENT_ID, "name": CLIENT_NAME, "strategy": CLIENT_ID}
    retry = " Remote access may still be on. Run `mailctl mcp uninstall tailscale` again."
    config = load_http_config()
    withdrawn = False
    if config and tailscale_path():
        # A status Tailscale did not give is not "nothing is served": the
        # mount may be there, so nothing is stopped or forgotten.
        unknown = {**entry, "ok": False, "changed": False,
                   "error": f"Tailscale did not say whether it still serves {MOUNT_PATH}." + retry}
        before = _serve_status()
        if before is None and config.get("tailscale"):
            return unknown
        if mount_target(MOUNT_PATH, status=before or {}) == _target(config):
            withdraw_path(path=MOUNT_PATH)
            withdrawn = True
            after = _serve_status()
            if after is None:
                return unknown
            if mount_target(MOUNT_PATH, status=after) == _target(config):
                # The service keeps running: stopped, it would free a port
                # the tailnet still forwards to.
                return {**entry, "ok": False, "changed": False,
                        "error": f"Tailscale still serves {MOUNT_PATH}." + retry}
    agent = remove_http_agent()
    if not agent["ok"]:
        return {**entry, "ok": False, "changed": withdrawn,
                "error": f"The endpoint service is still loaded: {agent.get('error')}." + retry}
    UploadStore().clear()  # launchd kills the service, so it cannot delete its waiting uploads itself.
    if config and "tailscale" in config:
        config.pop("tailscale", None)
        save_http_config(config)
    return {
        **entry,
        "ok": True,
        "changed": withdrawn or agent["removed"],
        "note": "The token stays in mcp-http.json so reconnecting later keeps existing devices working; delete that file to discard it.",
    }


def overview() -> dict[str, Any]:
    """Detection plus current endpoint state, for status, doctor, and onboarding."""

    status = tailscale_status()
    config = load_http_config()
    configured = bool(config and config.get("tailscale"))
    result: dict[str, Any] = {
        "installed": status["installed"],
        "ready": status.get("ready", False),
        "hostname": status.get("dnsName"),
        "https": status.get("https", False),
        "configured": configured,
        "url": tailscale_url(config),
        "port": config.get("port") if config else None,
    }
    if configured and config is not None:
        agent = http_agent_status()
        serve = _serve_status() if status["installed"] else None
        served = bool(status["installed"]) and mount_target(MOUNT_PATH, status=serve or {}) == _target(config)
        # Funnel on 443 puts /mailctl on the public internet: a failure, however well it serves.
        funnel = funnel_on(serve)
        health = http_health(config)
        result.update(
            agentRunning=agent["running"],
            served=served,
            funnel=funnel,
            healthy=health["ok"],
            active=agent["running"] and served and health["ok"] and not funnel,
        )
    return result


KEYCHAIN_SERVICE = "mailctl-mcp-token"
# The Claude Desktop bridge runs with the token in its environment, so it is
# pinned: an unpinned `npx -y mcp-remote` would hand the token to whatever
# version npm serves that day. Raise it deliberately, after reading the release.
MCP_REMOTE_VERSION = "0.17.4"
KEYCHAIN_SAVE_COMMAND = f"security add-generic-password -U -a mailctl -s {KEYCHAIN_SERVICE} -w"
KEYCHAIN_READ_COMMAND = f"/usr/bin/security find-generic-password -a mailctl -s {KEYCHAIN_SERVICE} -w"
# Claude Code (headersHelper) and Codex (http_headers_helper) run this with
# `sh -c` each time they connect and send the JSON it prints as headers. `&&`
# makes it fail instead of sending an empty token when the item is missing.
HEADERS_HELPER = f"""set +x; t=$({KEYCHAIN_READ_COMMAND}) && printf '{{"Authorization":"Bearer %s"}}' "$t\""""


def remote_snippets(config: dict[str, Any], *, name: str = SERVER_NAME) -> dict[str, str]:
    """Connection commands for devices on the tailnet. None of them contains the token."""

    url = tailscale_url(config) or f"http://127.0.0.1:{config.get('port', HTTP_DEFAULT_PORT)}/"
    # JSON allows \u0027 for a single quote, so the whole object fits in one single-quoted shell word.
    claude_json = json.dumps({"type": "http", "url": url, "headersHelper": HEADERS_HELPER}, separators=(",", ":")).replace("'", "\\u0027")
    # mcp-remote expands ${AUTH_HEADER} from its own environment, so the token never appears in a process's arguments.
    desktop_script = (f"set +x; t=$({KEYCHAIN_READ_COMMAND}) && export AUTH_HEADER=\"Bearer $t\" && "
                      f"exec npx -y mcp-remote@{MCP_REMOTE_VERSION} {shlex.quote(url)} --header 'Authorization:${{AUTH_HEADER}}'")
    desktop = {"mcpServers": {name: {"command": "/bin/sh", "args": ["-c", desktop_script]}}}
    hermes_helper = f"set +x; t=$({KEYCHAIN_READ_COMMAND}) && printf \"MAILCTL_MCP_TOKEN=%s\\n\" \"$t\""
    return {
        "url": url,
        "keychain": KEYCHAIN_SAVE_COMMAND,
        "claude-code": f"claude mcp add-json --scope user {name} '{claude_json}'",
        "codex": f"[mcp_servers.{name}]\nurl = {json.dumps(url)}\nhttp_headers_helper = {json.dumps(HEADERS_HELPER)}\n",
        "claude-desktop": json.dumps(desktop, indent=2),
        # Hermes reads secrets from one helper (secrets.command) and fills ${MAILCTL_MCP_TOKEN} from its output.
        "hermes": (
            "secrets:\n"
            "  command:\n"
            "    enabled: true\n"
            f"    command: '{hermes_helper}'\n"
            "mcp_servers:\n"
            f"  {name}:\n"
            f"    url: {json.dumps(url)}\n"
            "    headers:\n"
            "      Authorization: \"Bearer ${MAILCTL_MCP_TOKEN}\"\n"
        ),
        "json": json.dumps(desktop, indent=2),
        "curl": f'curl -s {url}/health',
    }


def snippet_text(config: dict[str, Any]) -> str:
    snippets = remote_snippets(config)
    return (
        f"Endpoint: {snippets['url']}\n\n"
        "On this Mac, run `mailctl mcp token --copy` to copy the token without printing it.\n"
        "On the other Mac, save it in the login Keychain at the hidden prompt:\n"
        f"  {snippets['keychain']}\n\n"
        f"Claude Code:\n  {snippets['claude-code']}\n\n"
        f"Codex (add to ~/.codex/config.toml):\n{snippets['codex']}\n"
        f"Claude Desktop (needs Node for mcp-remote):\n{snippets['claude-desktop']}\n\n"
        f"Health check:\n  {snippets['curl']}\n"
    )


def state_text(view: dict[str, Any]) -> str:
    """One line for `mcp status`, doctor, and onboard."""

    if not view.get("installed"):
        return "Tailscale not installed"
    if view.get("configured"):
        if view.get("funnel"):
            return (
                "PUBLIC: Tailscale Funnel is on for port 443, so /mailctl is reachable from the "
                "internet with only the token in front of it. Turn Funnel off for port 443 "
                "(`tailscale funnel status` shows it), or run `mailctl mcp uninstall tailscale`"
            )
        if view.get("active"):
            return f"serving at {view.get('url')}"
        missing = []
        if not view.get("agentRunning"):
            missing.append("service not running")
        if not view.get("served"):
            missing.append("Serve mount missing")
        if not view.get("healthy"):
            missing.append("not answering")
        detail = ", ".join(missing) if missing else "inactive"
        return f"configured but not serving ({detail}); run `mailctl mcp install tailscale` to repair"
    if not view.get("ready"):
        return "Tailscale installed but not connected"
    if not view.get("https"):
        return "available once MagicDNS and HTTPS certificates are enabled for the tailnet (no HTTPS certificate yet)"
    return "available; run `mailctl mcp install tailscale`"
