"""Streamable HTTP transport plus loopback endpoint config and LaunchAgent."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.server
import json
import os
import plistlib
import re
import secrets
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from ..atomic import write_private
from .. import launch_agents
from ..paths import config_dir, ensure_private_dir
from . import HTTP_AGENT_LABEL, HTTP_DEFAULT_PORT, SERVER_NAME
from .jsonrpc import (
    HEADER_MISMATCH,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    MISSING_CLIENT_CAPABILITY,
    PARSE_ERROR,
    UNSUPPORTED_PROTOCOL_VERSION,
    error_response,
)
from .protocol import (
    CLIENT_CAPABILITIES_META,
    LATEST_LEGACY_VERSION,
    LEGACY_VERSIONS,
    MODERN_VERSION,
    PROTOCOL_VERSION_META,
    SERVER_INFO,
    TASK_METHODS,
)
from .server import Dispatcher, batch_error, debug
from .uploads import UploadStore

HTTP_MAX_BODY = 4 * 1024 * 1024
HTTP_HEALTH_PATH = "/health"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SUPPORTED_VERSIONS = (MODERN_VERSION, *LEGACY_VERSIONS)
HTTP_CONFIG_FILENAME = "mcp-http.json"
# How long a connection has, in all, to send its request line and headers
# with the token. One that has not shown the token by then is closed, so idle
# or trickling sockets cannot hold the 32 connection slots. After the token,
# each read gets the long timeout.
HTTP_HEADER_TIMEOUT = 5
HTTP_REQUEST_TIMEOUT = 120


def health_proof(token: str, nonce: str) -> str:
    """What the health check answers to `nonce`: proof the server holds the token.

    Another program on the port, another account's above all, cannot make it,
    and the answer gives away nothing that would pass the bearer check.
    """
    return hmac.new(token.encode("utf-8"), b"mailctl-health:" + nonce.encode("utf-8"), hashlib.sha256).hexdigest()


def host_of(value: str | None) -> str:
    if not value:
        return ""
    candidate = value.strip()
    if "://" in candidate:
        candidate = urllib.parse.urlsplit(candidate).netloc
    if candidate.startswith("["):
        return candidate.split("]")[0].lstrip("[").lower()
    if candidate.count(":") == 1:
        return candidate.rsplit(":", 1)[0].lower()
    return candidate.lower()


def _decode_header_value(value: str) -> str:
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[len("=?base64?") : -2], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return value
    return value


def _http_status_for_error(code: int) -> int:
    if code == METHOD_NOT_FOUND:
        return 404
    if code in (INVALID_PARAMS, HEADER_MISMATCH, MISSING_CLIENT_CAPABILITY, UNSUPPORTED_PROTOCOL_VERSION, INVALID_REQUEST, PARSE_ERROR):
        return 400
    return 500


# An upload's path under the MCP address, whatever path that address has.
_UPLOAD_PATH = re.compile(r"(?:/[^/]+)*/uploads/([A-Za-z0-9_-]+)")


class HTTPError(Exception):
    def __init__(self, status: int, code: int, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


class MCPHTTPHandler(http.server.BaseHTTPRequestHandler):
    server_version = "mailctl-mcp"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = HTTP_HEADER_TIMEOUT

    def setup(self) -> None:
        super().setup()
        # The socket timeout limits one read; a client sending a byte every
        # few seconds never hits it. This deadline covers the whole wait.
        self._trusted = threading.Event()
        self._deadline = threading.Timer(HTTP_HEADER_TIMEOUT, self._expire)
        self._deadline.daemon = True
        self._deadline.start()

    def _expire(self) -> None:
        if not self._trusted.is_set():
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def handle(self) -> None:
        try:
            super().handle()
        except OSError:
            # A connection the deadline cut fails writing its error reply.
            # Say nothing, or a trickling client fills the log with traces.
            if self._trusted.is_set():
                raise

    def finish(self) -> None:
        self._deadline.cancel()
        super().finish()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # An upload's address is a secret for as long as it works.
        debug("http " + re.sub(r"/uploads/[^\s?]+", "/uploads/...", format % args))

    @property
    def endpoint(self) -> "MCPHTTPServer":
        return self.server  # type: ignore[return-value]

    def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_error(self, status: int, code: int, message: str, *, request_id: Any = None, data: Any = None, headers: dict[str, str] | None = None) -> None:
        self._send_json(status, error_response(request_id, code, message, data=data), headers)

    def _gate(self) -> bool:
        # Refused bodies are unread: never reuse their connection.
        self.close_connection = True
        origin = self.headers.get("Origin")
        allowed = self.endpoint.allowed_hosts
        if origin and origin.lower() != "null" and host_of(origin) not in allowed:
            self._send_error(403, INVALID_REQUEST, "Origin not allowed")
            return False
        host = host_of(self.headers.get("Host"))
        if host and host not in allowed:
            self._send_error(403, INVALID_REQUEST, "Host not allowed")
            return False
        scheme, _, credential = self.headers.get("Authorization", "").strip().partition(" ")
        expected = self.endpoint.current_token()
        if (len(self.headers.get_all("Authorization", [])) != 1 or not expected
                or scheme.lower() != "bearer"
                or not secrets.compare_digest(credential.strip().encode(), expected.encode())):
            self._send_error(401, INVALID_REQUEST, "Authentication required", headers={"WWW-Authenticate": f'Bearer realm="{SERVER_NAME}"'})
            return False
        # The token is the only identity there is. Uploads and tasks made with
        # one that was since replaced belong to nobody.
        self.principal = "http:" + hashlib.sha256(expected.encode("utf-8")).hexdigest()
        # The caller holds the token: give its body and its tool call the long timeout.
        self._trusted.set()
        self._deadline.cancel()
        self.connection.settimeout(HTTP_REQUEST_TIMEOUT)
        return True

    def _content_length(self) -> int:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            raise HTTPError(400, INVALID_REQUEST, "One Content-Length and no Transfer-Encoding required")
        try:
            if not lengths[0].isascii() or not lengths[0].isdigit():
                raise ValueError
            return int(lengths[0])
        except ValueError:
            self.close_connection = True
            raise HTTPError(400, INVALID_REQUEST, "Invalid Content-Length") from None

    def _read_body(self) -> bytes:
        length = self._content_length()
        if length > HTTP_MAX_BODY:
            self.close_connection = True
            raise HTTPError(413, INVALID_REQUEST, "Request body too large")
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            raise HTTPError(400, INVALID_REQUEST, "Incomplete request body")
        return body

    def do_GET(self) -> None:  # noqa: N802
        # Only the health check is open. The MCP path itself is not: Tailscale
        # strips its /mailctl prefix, so a GET there arrives here as "/".
        path, _, query = self.path.partition("?")
        if path.rstrip("/").endswith(HTTP_HEALTH_PATH):
            # Answered without reading a body, so the connection is not reused.
            self.close_connection = True
            payload: dict[str, Any] = {"ok": True, "name": SERVER_NAME, "version": SERVER_INFO["version"], "transport": "streamable-http", "protocolVersions": list(SUPPORTED_VERSIONS)}
            nonce = (urllib.parse.parse_qs(query).get("nonce") or [""])[0]
            token = self.endpoint.current_token()
            if token and 16 <= len(nonce) <= 128:
                payload["proof"] = health_proof(token, nonce)
            self._send_json(200, payload, {"Connection": "close"})
            return
        if self._gate():
            self._send_error(405, INVALID_REQUEST, "This endpoint offers no server-initiated stream; use POST", headers={"Allow": "POST, DELETE"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._gate():
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            self._send_json(405, None, {"Allow": "POST"})
            return
        self._send_json(200 if self.endpoint.drop_session(session_id) else 404, None)

    def do_PUT(self) -> None:  # noqa: N802
        """Take the bytes of one file a draft tool asked for. See uploads.py."""
        if not self._gate():
            return
        target = _UPLOAD_PATH.fullmatch(self.path.partition("?")[0])
        if target is None:
            self._send_error(404, INVALID_REQUEST, "No upload is waiting here")
            return
        try:
            length = self._content_length()
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc))
            return
        status, message = self.endpoint.uploads.receive(
            target[1], self.principal, length, self.headers.get("Content-Type"), self.rfile
        )
        if status == 201:
            self._send_json(status, {"ok": True})
        else:
            self._send_error(status, INVALID_REQUEST, message)

    def do_POST(self) -> None:  # noqa: N802
        if not self._gate():
            return
        try:
            raw = self._read_body()
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc))
            return
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._send_error(400, PARSE_ERROR, "Parse error")
            return
        if self._is_modern(message):
            self._handle_modern(message)
        else:
            self._handle_legacy(message)

    def _is_modern(self, message: Any) -> bool:
        if self.headers.get("MCP-Protocol-Version") == MODERN_VERSION:
            return True
        if not isinstance(message, dict):
            return False
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        return isinstance(meta, dict) and (PROTOCOL_VERSION_META in meta or CLIENT_CAPABILITIES_META in meta)

    def _check_modern_headers(self, message: dict[str, Any]) -> None:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        header_version = self.headers.get("MCP-Protocol-Version")
        if header_version is None:
            raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: MCP-Protocol-Version header is required")
        body_version = meta.get(PROTOCOL_VERSION_META)
        if body_version is None:
            raise HTTPError(400, INVALID_PARAMS, "Modern MCP requests require protocolVersion in params._meta")
        if body_version is not None and header_version != body_version:
            raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: MCP-Protocol-Version header {header_version!r} does not match the body's {body_version!r}")
        method = message.get("method")
        header_method = self.headers.get("Mcp-Method")
        if header_method is None:
            raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: Mcp-Method header is required")
        if header_method != method:
            raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: Mcp-Method header {header_method!r} does not match the body's {method!r}")
        if method == "tools/call" or method in TASK_METHODS:
            body_name = params.get("name" if method == "tools/call" else "taskId")
            header_name = self.headers.get("Mcp-Name")
            if header_name is None:
                raise HTTPError(400, HEADER_MISMATCH, "Header mismatch: Mcp-Name header is required")
            if _decode_header_value(header_name) != body_name:
                raise HTTPError(400, HEADER_MISMATCH, f"Header mismatch: Mcp-Name header {header_name!r} does not match the body's {body_name!r}")

    def _handle_modern(self, message: Any) -> None:
        if not isinstance(message, dict):
            self._send_error(400, INVALID_REQUEST, "Modern MCP requests are single JSON-RPC objects")
            return
        try:
            self._check_modern_headers(message)
        except HTTPError as exc:
            self._send_error(exc.status, exc.code, str(exc), request_id=message.get("id"))
            return
        headers = {"MCP-Protocol-Version": MODERN_VERSION}
        response = self.endpoint.stateless.handle(message, principal=self.principal)
        if response is None:
            self._send_json(202, None, headers)
            return
        status = _http_status_for_error(response["error"]["code"]) if "error" in response else 200
        self._send_json(status, response, headers)

    def _handle_legacy(self, message: Any) -> None:
        header_version = self.headers.get("MCP-Protocol-Version")
        if header_version and header_version not in SUPPORTED_VERSIONS:
            self._send_error(400, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", data={"supported": list(LEGACY_VERSIONS), "requested": header_version})
            return
        headers: dict[str, str] = {}
        session_id = self.headers.get("Mcp-Session-Id")
        if isinstance(message, dict) and message.get("method") == "initialize":
            session_id, dispatcher = self.endpoint.new_session()
            headers["Mcp-Session-Id"] = session_id
        elif session_id:
            dispatcher = self.endpoint.session(session_id)
            if dispatcher is None:
                self._send_error(404, INVALID_REQUEST, "Session not found; send initialize again")
                return
        else:
            # A fresh one each time: a batch can carry `initialize`, and what it
            # negotiates must not become the protocol of every later caller.
            dispatcher = Dispatcher(executor=self.endpoint.executor, client_id="http")
        if isinstance(message, list):
            if not dispatcher.batch_allowed(message):
                self._send_json(400, batch_error(), headers)
                return
            answers = (dispatcher.handle(item, principal=self.principal) for item in message)
            responses = [item for item in answers if item is not None]
            headers["MCP-Protocol-Version"] = dispatcher.legacy_version or LATEST_LEGACY_VERSION
            self._send_json(200 if responses else 202, responses or None, headers)
            return
        response = dispatcher.handle(message, principal=self.principal)
        headers["MCP-Protocol-Version"] = dispatcher.legacy_version or LATEST_LEGACY_VERSION
        if response is None:
            self._send_json(202, None, headers)
            return
        self._send_json(200, response, headers)


class MCPHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    max_connections = 32
    # Connections past the 32 in progress wait here, in arrival order, until a
    # slot frees. Unauthenticated ones hold a slot for at most 5 seconds.
    request_queue_size = 128
    max_sessions = 128
    session_idle_seconds = 1800

    def __init__(self, address: tuple[str, int], *, token: str, allowed_hosts: frozenset[str] = LOOPBACK_HOSTS, executor: Any = None, token_path: Path | None = None):
        if address[0] not in LOOPBACK_HOSTS:
            raise ValueError("MCP HTTP must listen on loopback; use Tailscale Serve for remote access")
        super().__init__(address, MCPHTTPHandler)
        from .executor import Executor

        self.token = token
        self.token_path = token_path
        self._connections = threading.BoundedSemaphore(self.max_connections)
        self._session_lock = threading.Lock()
        self.allowed_hosts = allowed_hosts
        self.executor = executor or Executor(remote=True)
        self.uploads = UploadStore()
        # Every 2026-07-28 request comes here, so it holds all tasks.
        self.stateless = Dispatcher(executor=self.executor, client_id="http", uploads=self.uploads, one_client=False)
        self._sessions: dict[str, tuple[float, Dispatcher]] = {}

    def current_token(self) -> str:
        if self.token_path is None:
            return self.token
        config = load_http_config(self.token_path)
        return config["token"] if config else ""

    def service_actions(self) -> None:
        self.uploads.sweep()

    def process_request(self, request, client_address) -> None:
        # Wait for a slot rather than drop the connection: dropping let a client
        # that reconnects in a loop keep every real request out.
        self._connections.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def new_session(self) -> tuple[str, Dispatcher]:
        session_id = uuid.uuid4().hex
        dispatcher = Dispatcher(executor=self.executor, client_id="http")
        with self._session_lock:
            now = time.monotonic()
            self._sessions = {key: value for key, value in self._sessions.items()
                              if now - value[0] < self.session_idle_seconds}
            if len(self._sessions) >= self.max_sessions:
                oldest = min(self._sessions, key=lambda key: self._sessions[key][0])
                self._sessions.pop(oldest)
            self._sessions[session_id] = (now, dispatcher)
        return session_id, dispatcher

    def session(self, session_id: str) -> Dispatcher | None:
        with self._session_lock:
            entry = self._sessions.get(session_id)
            if entry is None:
                return None
            if time.monotonic() - entry[0] >= self.session_idle_seconds:
                self._sessions.pop(session_id)
                return None
            self._sessions[session_id] = (time.monotonic(), entry[1])
            return entry[1]

    def drop_session(self, session_id: str) -> bool:
        with self._session_lock:
            return self._sessions.pop(session_id, None) is not None


def serve_http(config: dict[str, Any]) -> int:
    host = str(config.get("host") or "127.0.0.1")
    port = int(config.get("port") or HTTP_DEFAULT_PORT)
    httpd = MCPHTTPServer((host, port), token=str(config["token"]), allowed_hosts=allowed_hosts_for(config), token_path=http_config_path())
    debug(f"streamable HTTP endpoint on http://{host}:{port}/ (bearer token required)")
    # Only after the port is bound: it proves no other server uses the folder.
    httpd.uploads.clear()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.stateless.close()
        httpd.executor.close()
        httpd.uploads.clear()
    return 0


def http_config_path() -> Path:
    return ensure_private_dir(config_dir()) / HTTP_CONFIG_FILENAME


def load_http_config(path: Path | None = None) -> dict[str, Any] | None:
    path = path or http_config_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            value = json.loads(handle.read(65537))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("token"), str) and value["token"] else None


def save_http_config(config: dict[str, Any], path: Path | None = None) -> Path:
    path = path or http_config_path()
    write_private(path, json.dumps(config, indent=2, ensure_ascii=False) + "\n")
    return path


def ensure_http_config(*, port: int | None = None, path: Path | None = None) -> dict[str, Any]:
    if port is not None and (isinstance(port, bool) or not 1 <= port <= 65535):
        raise ValueError("Port must be between 1 and 65535")
    existing = load_http_config(path)
    target = path or http_config_path()
    if existing is None and (target.exists() or target.is_symlink()):
        raise ValueError("Endpoint config is invalid or not owner-only; repair it before continuing")
    config = existing or {
        "version": 1,
        "host": "127.0.0.1",
        "port": port or HTTP_DEFAULT_PORT,
        "token": secrets.token_urlsafe(32),
        "createdAt": datetime.now().isoformat(timespec="seconds"),
    }
    if port is not None:
        config["port"] = port
    config.setdefault("host", "127.0.0.1")
    config.setdefault("port", HTTP_DEFAULT_PORT)
    save_http_config(config, path)
    return config


def rotate_http_token(path: Path | None = None) -> dict[str, Any]:
    config = ensure_http_config(path=path)
    config["token"] = secrets.token_urlsafe(32)
    config["rotatedAt"] = datetime.now().isoformat(timespec="seconds")
    save_http_config(config, path)
    return config


def allowed_hosts_for(config: dict[str, Any]) -> frozenset[str]:
    hosts = set(LOOPBACK_HOSTS)
    tailscale = config.get("tailscale") if isinstance(config.get("tailscale"), dict) else {}
    if tailscale.get("hostname"):
        hosts.add(str(tailscale["hostname"]).lower())
    hosts.update(str(ip).lower() for ip in tailscale.get("ips") or [])
    hosts.update(str(extra).lower() for extra in config.get("allowedHosts") or [])
    return frozenset(hosts)


def http_health(config: dict[str, Any], *, timeout: float = 2.0) -> dict[str, Any]:
    """Whether MailCTL's own endpoint answers on the configured port.

    Any program on the Mac can bind 127.0.0.1:<port> first, another account's
    too, and Tailscale would then forward requests, with their tokens, to it.
    So answering like MailCTL is not enough: the server must prove it holds
    the token in `config` (`health_proof`) for a fresh nonce.
    """
    url = f"http://{config.get('host', '127.0.0.1')}:{config.get('port', HTTP_DEFAULT_PORT)}{HTTP_HEALTH_PATH}"
    nonce = secrets.token_urlsafe(24)
    try:
        with urllib.request.urlopen(f"{url}?nonce={nonce}", timeout=timeout) as response:  # noqa: S310
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "url": url, "error": str(getattr(exc, "reason", exc))}
    if not isinstance(payload, dict):
        return {"ok": False, "url": url, "error": "the health check did not answer with a JSON object"}
    token = config.get("token")
    proof = payload.get("proof")
    if not (isinstance(token, str) and token and isinstance(proof, str)
            and hmac.compare_digest(proof, health_proof(token, nonce))):
        return {
            "ok": False, "name": payload.get("name"), "url": url,
            "error": "the program on this port could not prove it holds MailCTL's token, so it is "
            "not this endpoint (or it is an older MailCTL; run `mailctl mcp install tailscale`)",
        }
    return {"ok": bool(payload.get("ok")), "name": payload.get("name"), "version": payload.get("version"), "url": url}


def http_agent_plist_path() -> Path:
    directory = os.environ.get("MAILCTL_LAUNCH_AGENT_DIR")
    base = Path(directory).expanduser() if directory else Path.home() / "Library" / "LaunchAgents"
    return base / f"{HTTP_AGENT_LABEL}.plist"


def http_agent_log_path() -> Path:
    return Path.home() / "Library" / "Logs" / "MailCTL" / "mcp-http.log"


def http_agent_plist(launcher: Path) -> dict[str, Any]:
    """The LaunchAgent that keeps the endpoint running.

    `Umask` 63 (0o077): what the server creates, its log included, only this
    account can read.
    """
    return {
        "Label": HTTP_AGENT_LABEL,
        "ProgramArguments": [str(launcher), "mcp", "serve", "--http"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "LimitLoadToSessionType": "Aqua",
        # Same reasoning as the Capability Host agent: this serves requests
        # a person is waiting on, so it must not run in the background class.
        "ProcessType": "Interactive",
        "EnvironmentVariables": {
            "NO_COLOR": "1",
            "MAILCTL_SKIP_ONBOARD": "1",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            # launchd does not pass the user's own, or XDG_CONFIG_HOME.
            "MAILCTL_CONFIG_DIR": str(config_dir()),
        },
        "Umask": 0o077,
        "StandardOutPath": str(http_agent_log_path()),
        "StandardErrorPath": str(http_agent_log_path()),
    }


def http_agent_status() -> dict[str, Any]:
    plist = http_agent_plist_path()
    status = {"label": HTTP_AGENT_LABEL, "plist": str(plist), "installed": plist.is_file(), "loaded": False, "running": False}
    try:
        result = subprocess.run(["/bin/launchctl", "print", f"{launch_agents.domain()}/{HTTP_AGENT_LABEL}"], capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return status
    if result.returncode == 0:
        status["loaded"] = True
        status["running"] = "pid = " in result.stdout
    return status


def _private_log(path: Path) -> None:
    """Create the log owner-only, or make an existing one so, without following a link."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def install_http_agent(launcher: Path) -> dict[str, Any]:
    plist = http_agent_plist_path()
    try:
        _private_log(http_agent_log_path())
        # Replaced whole, never written in place, so a link planted at the
        # plist's path is refused instead of followed.
        write_private(plist, plistlib.dumps(http_agent_plist(launcher), sort_keys=False).decode("utf-8"))
        os.chmod(plist, 0o644, follow_symlinks=False)  # Holds no secret; launchd and the user read it.
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"could not write {plist}: {exc}", "plist": str(plist)}
    try:
        launch_agents.bootstrap(HTTP_AGENT_LABEL, plist)
    except launch_agents.LaunchAgentError as exc:
        return {"ok": False, "error": str(exc), "plist": str(plist)}
    return {"ok": True, "plist": str(plist)}


def remove_http_agent() -> dict[str, Any]:
    """Unload the endpoint's LaunchAgent, then delete its plist.

    If launchd still has the job, the plist stays and the answer is not ok,
    so a retry can find what is left to stop.
    """
    plist = http_agent_plist_path()
    launch_agents.bootout(HTTP_AGENT_LABEL)
    for _ in range(20):
        if not http_agent_status()["loaded"]:
            break
        time.sleep(0.1)
    else:
        return {"ok": False, "plist": str(plist), "removed": False,
                "error": f"launchd did not stop {HTTP_AGENT_LABEL}"}
    existed = plist.is_file()
    if existed:
        plist.unlink()
    return {"ok": True, "plist": str(plist), "removed": existed}
