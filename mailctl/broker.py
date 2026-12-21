"""Unix-socket client for MailCTL Capability Host.

Framing: 4-byte big-endian length + JSON object.
Operations: ping, status, permissionStatus, openFullDiskAccess, automationStatus,
mailEvent, run. Protocol version 1. The Python client never opens ~/Library/Mail.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import random
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from . import BUNDLE_IDENTIFIER, HOST_UNAVAILABLE_FIX, OUTCOMES_VERSION, PROTOCOL_VERSION, SCOPE
from .capability_policy import (
    CAPABILITY_HOST_ACTIVE_ENV,
    CapabilityPolicyError,
    capability_host_mode,
    command_scope,
    command_scope_payload,
    first_command,
    request_schema,
    validate_hosted_argv,
)
from .engine.errors import FULL_DISK_ACCESS_CODE, FULL_DISK_ACCESS_FIX
from .engine.safefs import (
    EXPORT_PREFIX,
    EXPORTS_DIR,
    create_exclusive,
    export_name,
    inside_mail_folder,
    mail_folders,
    remove_tree_at,
)
from .jsonutil import dumps, emit_error, parse_json
from .paths import (
    host_app_path,
    host_executable_path,
    socket_metadata,
    socket_path,
)

MAX_REQUEST_BYTES = 12 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
HOST_UNAVAILABLE_CODE = "capability_host_unavailable"
HOST_UNHEALTHY_CODE = "capability_host_unhealthy"
HOST_TIMEOUT_CODE = "capability_host_timeout"
HOST_BUSY_CODE = "capability_host_busy"
HOST_DOWN_CODE = "capability_host_down"
PROTOCOL_MISMATCH_CODE = "protocol_mismatch"

# The host serves one caller at a time. Two commands that merely overlap are
# ordinary here - Claude Desktop issues several mail tools in one turn - so a
# caller that is told 'busy' waits briefly rather than failing. A host that is
# genuinely stuck still fails within about three seconds. Five attempts gave
# up after about one second, less than two reads took: three commands started
# together lost one in three (measured 2026-11-10, 4 of 12).
HOST_BUSY_RETRY_ATTEMPTS = 10
HOST_BUSY_RETRY_BASE_DELAY = 0.05
HOST_BUSY_RETRY_MAX_DELAY = 0.4


class CapabilityHostError(RuntimeError):
    def __init__(self, message: str, *, code: str = HOST_UNHEALTHY_CODE):
        super().__init__(message)
        self.code = code
        # True once the request bytes left for the host. A failure before that
        # proves the host did nothing; one after it proves nothing, which is
        # what a draft needs to know before it is tried again.
        self.sent = False


class HostUnavailable(CapabilityHostError):
    def __init__(self, message: str | None = None):
        super().__init__(
            message
            or f"MailCTL Capability Host is unavailable. {HOST_UNAVAILABLE_FIX} and follow its fix.",
            code=HOST_UNAVAILABLE_CODE,
        )


class HostUnhealthy(CapabilityHostError):
    def __init__(self, message: str | None = None):
        super().__init__(
            message or "MailCTL Capability Host is unhealthy.",
            code=HOST_UNHEALTHY_CODE,
        )


class HostTimeout(CapabilityHostError):
    def __init__(self, message: str | None = None):
        super().__init__(
            message
            or (
                "MailCTL Capability Host timed out. It is installed and likely "
                "busy or stalled; Full Disk Access is unchanged. Retry, or "
                "`mailctl permissions restart-host` if it stays stalled. "
                "Do not reinstall. Do not grant Full Disk Access to Terminal or Python."
            ),
            code=HOST_TIMEOUT_CODE,
        )


class HostTransient(CapabilityHostError):
    """A failure worth riding out: the host is there, just not answering yet.

    `_request` retries these and treats nothing else that way. Anything that
    will still be true in a second belongs in one of the other classes.
    """


class HostBusy(HostTransient):
    def __init__(self, message: str | None = None):
        super().__init__(
            message
            or (
                "MailCTL Capability Host is busy with another command. Retry shortly. "
                "Do not reinstall."
            ),
            code=HOST_BUSY_CODE,
        )


class HostDown(HostTransient):
    """The socket is there and nothing is listening on it.

    Retried like busy, because that rides out a KeepAlive restart, but it is
    not busy and must not say so: telling someone their host is busy while it
    is in fact down is wrong in the one moment they most need the truth.
    """

    def __init__(self, message: str | None = None):
        super().__init__(
            message
            or (
                "MailCTL Capability Host is not answering. Its socket is there "
                "but nothing is listening, so it is down or restarting. Retry "
                "shortly; if it persists, run `mailctl permissions restart-host`."
            ),
            code=HOST_DOWN_CODE,
        )


class HostedBrokerError(Exception):
    def __init__(self, code: str, message: str, *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


class ReadCancel:
    """Lets another thread stop a read that is waiting for the host.

    The host stops a read whose caller hangs up, so hanging up is all this
    does. The MCP server puts one in `READ_CANCEL` around a read, and never
    around a change: a change sent to Mail is never cut off.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connection: socket.socket | None = None
        self._cancelled = False

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._connection is not None:
                with contextlib.suppress(OSError):
                    self._connection.shutdown(socket.SHUT_RDWR)

    @contextlib.contextmanager
    def holding(self, connection: socket.socket) -> Iterator[None]:
        with self._lock:
            if self._cancelled:
                # Not a HostTransient, so the busy retry stops here too.
                raise HostUnavailable("The read was cancelled.")
            self._connection = connection
        try:
            yield
        finally:
            with self._lock:
                self._connection = None


READ_CANCEL: ContextVar[ReadCancel | None] = ContextVar("mailctl_read_cancel", default=None)


def _json_bytes(payload: dict[str, Any], *, limit: int) -> bytes:
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > limit:
        raise HostUnhealthy("IPC payload exceeds its size limit")
    return data


def _send_frame(connection: socket.socket, payload: dict[str, Any], *, limit: int) -> None:
    body = _json_bytes(payload, limit=limit)
    connection.sendall(struct.pack("!I", len(body)) + body)


def _recv_exact(connection: socket.socket, size: int, *, deadline: float) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("IPC receive deadline expired")
        connection.settimeout(remaining)
        chunk = connection.recv(size - len(chunks))
        if not chunk:
            raise EOFError("peer closed the capability connection")
        chunks.extend(chunk)
    return bytes(chunks)


def _recv_response(connection: socket.socket, *, deadline: float) -> dict[str, Any]:
    header = _recv_exact(connection, 4, deadline=deadline)
    (length,) = struct.unpack("!I", header)
    if length <= 0 or length > MAX_RESPONSE_BYTES:
        raise HostUnhealthy("Capability Host returned an invalid IPC frame.")
    try:
        payload = json.loads(_recv_exact(connection, length, deadline=deadline))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HostUnhealthy("Capability Host returned an invalid IPC frame.") from exc
    if not isinstance(payload, dict):
        raise HostUnhealthy("Capability Host returned an invalid IPC frame.")
    return payload


def _marked(error: CapabilityHostError, sent: bool) -> CapabilityHostError:
    error.sent = sent
    return error


def _request_once(payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    extra = set(payload) - set(request_schema(str(payload.get("operation") or "")))
    if extra:
        raise HostUnhealthy(f"broker request fields are invalid: {sorted(extra)}")
    metadata = socket_metadata()
    if metadata.get("secure") is not True:
        if metadata.get("exists"):
            raise HostUnhealthy(metadata.get("error") or "Capability Host socket is unsafe")
        raise HostUnavailable()
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    deadline = time.monotonic() + timeout
    sent = False
    try:
        connection.settimeout(max(0.001, deadline - time.monotonic()))
        connection.connect(str(socket_path()))
        cancel = READ_CANCEL.get()
        with cancel.holding(connection) if cancel else contextlib.nullcontext():
            _send_frame(connection, payload, limit=MAX_REQUEST_BYTES)
            sent = True
            return _recv_response(connection, deadline=deadline)
    except CapabilityHostError as exc:
        exc.sent = sent
        raise
    except (socket.timeout, TimeoutError) as exc:
        raise _marked(HostTimeout(), sent) from exc
    except ConnectionRefusedError as exc:
        # This used to mean "busy", and no longer does. With the old serial
        # accept loop a working host stopped calling accept() for the duration
        # of a request, the backlog filled, and a second caller was refused at
        # the socket. The accept loop is concurrent now, so a busy host accepts
        # the connection and answers with capability_host_busy instead. What is
        # left here is the other case: a socket file with nothing listening,
        # which happens when the host has died without unlinking it (it unlinks
        # on clean shutdown only) or while KeepAlive is restarting it.
        #
        # HostDown is retried like busy, because that rides out a restart, and
        # carries a code of its own so `doctor` can tell the two apart.
        if metadata.get("exists"):
            raise HostDown() from exc
        raise HostUnavailable() from exc
    except (OSError, EOFError) as exc:
        raise _marked(HostUnavailable(), sent) from exc
    finally:
        connection.close()


def _is_busy_response(response: dict[str, Any]) -> bool:
    return response.get("status") == "error" and response.get("code") == HOST_BUSY_CODE


def _request(payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """Send one request, retrying briefly while the host says it is busy.

    Before the single-flight guard became reachable, a second caller arriving
    during a read queued in silence and usually succeeded a moment later. The
    guard is the right answer for a host that is genuinely stuck and the wrong
    one for two commands that merely overlap, which would now fail outright.
    So the client absorbs the overlap and lets a real stall through.

    Retrying is safe for a change as well as a read, and it is worth saying
    exactly why, because "retry" and "write" together are usually a bug. Only
    two failures are retried here. `capability_host_busy` is written by the
    host before it reads the request into a handler, so nothing ran. `HostDown`
    is raised by connect(), so nothing was even sent. Every other failure,
    including a timeout, leaves this function at once: a timeout is the one
    case where the host may have done the work, and repeating a move on that
    guess is how a message ends up somewhere nobody asked for.

    The retries live inside the caller's own timeout, so this can only make a
    call slower up to the budget it was already given, and it costs nothing at
    all when the host is free.
    """
    deadline = time.monotonic() + timeout
    delay = HOST_BUSY_RETRY_BASE_DELAY
    busy_error: CapabilityHostError | None = None
    busy_response: dict[str, Any] | None = None

    for attempt in range(HOST_BUSY_RETRY_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            response = _request_once(payload, timeout=remaining)
        except HostTransient as exc:
            busy_error, busy_response = exc, None
        else:
            if not _is_busy_response(response):
                return response
            busy_error, busy_response = None, response

        if attempt == HOST_BUSY_RETRY_ATTEMPTS - 1:
            break
        # Jitter, so several callers blocked on the same read do not all come
        # back at the same instant and collide again.
        pause = min(delay, HOST_BUSY_RETRY_MAX_DELAY) * (0.5 + random.random())
        if deadline - time.monotonic() <= pause:
            break
        time.sleep(pause)
        delay *= 2

    if busy_response is not None:
        return busy_response
    raise busy_error if busy_error is not None else HostBusy()


def _app_status() -> dict[str, Any]:
    app = host_app_path()
    executable = host_executable_path()
    identifier = None
    plist = app / "Contents" / "Info.plist"
    if plist.is_file():
        try:
            import plistlib

            value = plistlib.loads(plist.read_bytes()).get("CFBundleIdentifier")
            identifier = value if isinstance(value, str) else None
        except (OSError, ValueError, plistlib.InvalidFileException):
            identifier = None
    installed = executable.is_file() and os.access(executable, os.X_OK)
    return {
        "path": str(app),
        "installed": installed,
        "executable": str(executable),
        "bundleIdentifier": identifier or BUNDLE_IDENTIFIER,
        "bundleId": identifier or BUNDLE_IDENTIFIER,
    }


def _base_status() -> dict[str, Any]:
    from .launch_agents import inspect as inspect_launch_agent

    app = _app_status()
    return {
        "status": "error",
        "installed": app["installed"],
        "available": False,
        "ready": False,
        "fullReady": False,
        "running": False,
        "protocolVersion": None,
        "expectedProtocolVersion": PROTOCOL_VERSION,
        "scope": SCOPE,
        "supportsStdin": False,
        "supportsTTYStdin": False,
        "supportsWorkingDirectory": False,
        "socket": socket_metadata(),
        "launchAgent": inspect_launch_agent(),
        "app": app,
        "permissions": None,
        "store": None,
        "commandScope": command_scope_payload(),
        "error": None,
        "errorCode": None,
    }


def status(*, timeout: float = 10) -> dict[str, Any]:
    result = _base_status()
    if result["socket"].get("secure") is not True:
        # Nothing here can mean "down". socket_metadata reports "not running"
        # only where the socket file is absent, and that branch returns with
        # `exists` false, while a host that died leaving its socket behind reads
        # as secure and fails later, at connect() - see HostDown. The stamp that
        # used to sit here tested for both at once, so it could never fire.
        result["error"] = result["socket"].get("error") or "Capability Host is not running"
        return result
    try:
        response = _request(
            {"protocolVersion": PROTOCOL_VERSION, "operation": "status"},
            timeout=timeout,
        )
    except CapabilityHostError as exc:
        result["error"] = str(exc)
        result["errorCode"] = exc.code
        return result
    if response.get("protocolVersion") != PROTOCOL_VERSION:
        result["error"] = "Capability Host protocol mismatch"
        result["errorCode"] = PROTOCOL_MISMATCH_CODE
        result["protocolVersion"] = response.get("protocolVersion")
        return result
    if response.get("status") == "error":
        # The host answered, and its answer is an error (busy after every
        # retry, or unhealthy). Read as a status it looked like a healthy host
        # with no permissions, and doctor blamed Full Disk Access.
        result["error"] = str(response.get("message") or "Capability Host error")
        result["errorCode"] = str(response.get("code") or HOST_UNHEALTHY_CODE)
        return result
    for key in (
        "status",
        "ready",
        "fullReady",
        "running",
        "protocolVersion",
        "scope",
        "permissions",
        "store",
        "commandScope",
        "error",
    ):
        if key in response:
            result[key] = response[key]
    result["available"] = True
    result["installed"] = True
    result["running"] = True
    if isinstance(response.get("app"), dict):
        merged = dict(result["app"])
        merged.update(response["app"])
        result["app"] = merged
    return result


def permission_status(*, timeout: float = 10) -> dict[str, Any]:
    response = _request(
        {"protocolVersion": PROTOCOL_VERSION, "operation": "permissionStatus"},
        timeout=timeout,
    )
    if response.get("status") != "ok" or not isinstance(response.get("permissions"), dict):
        raise HostUnhealthy(str(response.get("message") or "invalid permission status"))
    return response["permissions"]


def open_full_disk_access(*, timeout: float = 15) -> dict[str, Any]:
    response = _request(
        {"protocolVersion": PROTOCOL_VERSION, "operation": "openFullDiskAccess"},
        timeout=timeout,
    )
    if response.get("status") != "ok":
        raise HostUnhealthy(str(response.get("message") or "could not open Full Disk Access settings"))
    return response


def automation_status(*, ask: bool = False, timeout: float = 600) -> dict[str, Any]:
    """Ask macOS whether the host may control Mail, and optionally raise the alert.

    Nothing reaches Mail either way. With `ask` true macOS shows its Automation
    alert when it has no answer on record, and this call waits for the person to
    answer it, which is why the default timeout is minutes rather than seconds.
    """
    response = _request(
        {"protocolVersion": PROTOCOL_VERSION, "operation": "automationStatus", "ask": bool(ask)},
        timeout=timeout,
    )
    if response.get("status") == "error":
        raise HostUnhealthy(str(response.get("message") or "could not read Automation status"))
    return response


# The two errors a host answers with before it has read a request into its
# handler, in every protocol version: it does not speak the request's version,
# or it is busy with another command. Either is believed whatever version the
# answer itself is in, because both say the request was not taken up.
_REFUSED_UNREAD = frozenset({PROTOCOL_MISMATCH_CODE, HOST_BUSY_CODE})


def mail_event(request: dict[str, Any], *, timeout: float = 180) -> dict[str, Any]:
    """Ask Apple Mail, through the Capability Host, to make one change.

    The host holds the Automation grant and sends the Apple Event itself. This
    only carries the request and hands back what Mail did. Raises
    HostedBrokerError when the host or Mail refuses.

    The error's `extra["sent"]` is what a write needs to know afterwards:
    false when the request never left, true when it left and no usable answer
    came back, and absent when the host answered with an error of its own.
    An error the host answered with is not always a refusal: whether its code
    proves Mail did nothing is `writes.event_error`'s to say, in one place
    for every write. An answer with no code at all is read as
    `capability_host_unhealthy`. `extra["cause"]` is the host's `cause`, what
    lies behind an `outcome_unknown`.

    An answer in another protocol version arrives after the request was
    sent, so it is `sent: true` too, whatever it says: only the host's own
    refusal to read the request (`_REFUSED_UNREAD`) is passed on as one.

    Every request says which outcome contract this client reads
    (`outcomes`). This host refuses a change from a client that does not
    say; an older host reads the fields it knows and ignores the
    rest. `extra["outcomes"]` is the version the host put on an error it
    answered with, and absent when it put none: that is how a write tells
    this host's error from an older host's.
    """
    payload: dict[str, Any] = {
        "protocolVersion": PROTOCOL_VERSION,
        "operation": "mailEvent",
        "deadlineEpoch": time.time() + timeout,
        "outcomes": OUTCOMES_VERSION,
    }
    payload.update(request)
    try:
        response = _request(payload, timeout=timeout)
    except CapabilityHostError as exc:
        # `sent` says whether the host may have acted. The write verbs retry
        # nothing on their own; a draft uses it to decide whether a second
        # call with the same request id may make the draft again.
        raise HostedBrokerError(exc.code, str(exc), extra={"sent": exc.sent}) from exc
    spoken = response.get("protocolVersion")
    failed = response.get("status") == "error" and "results" not in response
    if spoken != PROTOCOL_VERSION and not (failed and response.get("code") in _REFUSED_UNREAD):
        # The request left, and the answer is in a protocol this client does
        # not read. The host may have acted first and answered afterwards, so
        # neither "created" nor an error code in that answer is believed.
        raise HostedBrokerError(
            PROTOCOL_MISMATCH_CODE,
            f"MailCTL Capability Host answered in protocol version {spoken!r}, and this `mailctl` reads "
            f"version {PROTOCOL_VERSION}, so its answer cannot be trusted. Reinstall MailCTL so the "
            "command and the host are the same version.",
            extra={"sent": True},
        )
    if failed:
        extra: dict[str, Any] = {key: response[key] for key in ("fix", "cause") if isinstance(response.get(key), str)}
        told = response.get("outcomes")
        if isinstance(told, int) and not isinstance(told, bool):
            extra["outcomes"] = told
        raise HostedBrokerError(
            str(response.get("code") or HOST_UNHEALTHY_CODE),
            str(response.get("message") or "Apple Mail refused the change."),
            extra=extra or None,
        )
    # The host's `outcomes` is this function's to read. A draft's and a
    # mailbox's answer go to the caller as they are, and it is not theirs.
    response.pop("outcomes", None)
    return response


def _decode_b64(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        return b""
    try:
        return base64.b64decode(value)
    except (ValueError, TypeError):
        return b""


def _write_stream(stream: Any, payload: bytes) -> None:
    if not payload:
        return
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        buffer.write(payload)
        buffer.flush()
        return
    stream.write(payload.decode("utf-8", errors="replace"))
    stream.flush()


def _for_person(stdout: bytes) -> bytes:
    """The host always answers in JSON. Without --json, lay it out as direct mode does."""
    payload = parse_json(stdout.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict):
        return stdout
    from .render import render_payload

    return (render_payload(payload) + "\n").encode("utf-8")


# `--s`, `--sa` and `--sav` are `--save` too: argparse takes any unique prefix.
_SAVE_SPELLINGS = ("--s", "--sa", "--sav", "--save")


def _absolute_save_dir(argv: list[str]) -> list[str]:
    """`attachments --save DIR` names a folder of the caller's. The engine runs
    in the host, whose working directory is inside the signed app: a relative
    DIR would be created there and break the app's seal."""
    if first_command(argv) != "attachments":
        return argv
    out = list(argv)
    for index, item in enumerate(out):
        flag, equals, value = item.partition("=")
        if flag not in _SAVE_SPELLINGS:
            continue
        if equals:
            out[index] = f"{flag}={os.path.abspath(os.path.expanduser(value))}"
        elif index + 1 < len(out):
            out[index + 1] = os.path.abspath(os.path.expanduser(out[index + 1]))
    return out


SAVE_FAILED_CODE = "save_failed"


class SaveFailed(Exception):
    """The host saved the attachments, and copying them to the caller's folder failed."""


def deliver_exports(payload: dict[str, Any]) -> dict[str, Any]:
    """Finish `attachments --save` for a read that ran in the host.

    The host has Full Disk Access, so it does not write into the folder the
    caller named: it writes into a private staging folder of its own and says
    so in `export`. This copies those files into that folder with the
    caller's own permissions, so `--save` can reach only folders the caller
    could write itself, then removes the staging folder. `saved[].path` ends
    up naming the copies. A payload with no `export` is returned as it is.
    """
    export = payload.pop("export", None)
    if export is None:
        return payload
    staging = Path(str(export.get("staging") or "")) if isinstance(export, dict) else Path("")
    destination = Path(str(export.get("destination") or "")) if isinstance(export, dict) else Path("")
    if not (
        staging.is_absolute()
        and staging.parent.name == EXPORTS_DIR
        and staging.name.startswith(EXPORT_PREFIX)
        and ".." not in staging.parts
    ):
        raise SaveFailed(f"The host saved the attachments to an unexpected folder: {staging}")
    try:
        parent_fd = os.open(staging.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SaveFailed(f"Could not open the host's staging folder {staging}: {exc.strerror}") from exc
    try:
        try:
            staging_fd = os.open(staging.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as exc:
            raise SaveFailed(f"Could not open the host's staging folder {staging}: {exc.strerror}") from exc
        try:
            _copy_exports(payload, staging, staging_fd, destination)
        finally:
            os.close(staging_fd)
    finally:
        remove_tree_at(parent_fd, staging.name)
        os.close(parent_fd)
    return payload


def _copy_exports(payload: dict[str, Any], staging: Path, staging_fd: int, destination: Path) -> None:
    if not destination.is_absolute():
        raise SaveFailed("--save needs an absolute folder path, or one that starts with ~")
    if inside_mail_folder(destination, mail_folders()):
        raise SaveFailed("refusing to write under ~/Library/Mail")
    try:
        destination.mkdir(parents=True, exist_ok=True)
        dest_fd = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        hint = ""
        if exc.errno in (1, 13):  # EPERM, EACCES: macOS privacy protection, usually
            hint = (". The app running mailctl needs access to that folder: allow it in System Settings > "
                    "Privacy & Security > Files and Folders, or save somewhere else")
        raise SaveFailed(f"Could not open {destination}: {exc.strerror}{hint}") from exc
    try:
        for entry in payload.get("saved") or []:
            source = Path(str(entry.get("path") or ""))
            if source.parent != staging:
                raise SaveFailed(f"The host listed a file outside its staging folder: {source}")
            try:
                in_fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=staging_fd)
            except OSError as exc:
                raise SaveFailed(f"Could not read the staged file {source.name}: {exc.strerror}") from exc
            with os.fdopen(in_fd, "rb") as input_file:
                if not stat.S_ISREG(os.fstat(input_file.fileno()).st_mode):
                    raise SaveFailed(f"The staged file is not a plain file: {source.name}")
                try:
                    out_fd, name = create_exclusive(dest_fd, export_name(source.name))
                except OSError as exc:
                    raise SaveFailed(f"Could not create a file in {destination}: {exc.strerror or exc}") from exc
                try:
                    with os.fdopen(out_fd, "wb") as output:
                        shutil.copyfileobj(input_file, output)
                        size = output.tell()
                except BaseException:
                    try:
                        os.unlink(name, dir_fd=dest_fd)
                    except OSError:
                        pass
                    raise
            entry["path"] = str(destination / name)
            entry["bytes"] = size
    finally:
        os.close(dest_fd)


def _deliver_stdout(stdout: bytes) -> bytes:
    """`deliver_exports` for a reply the CLI prints: the same JSON, with the final paths."""
    payload = parse_json(stdout.decode("utf-8", errors="replace"))
    if not isinstance(payload, dict) or "export" not in payload:
        return stdout
    return (dumps(deliver_exports(payload)) + "\n").encode("utf-8")


def _completion(argv: list[str], *, timeout: float, json_mode: bool) -> dict[str, Any]:
    hosted = _absolute_save_dir(validate_hosted_argv(argv))
    if json_mode and "--json" not in hosted:
        hosted = ["--json", *hosted]
    return _request(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "operation": "run",
            "argv": hosted,
            "deadlineEpoch": time.time() + timeout,
        },
        timeout=timeout,
    )


# What to do when the host stopped a read at its deadline: the install is fine.
HOST_TIMEOUT_FIX = "Retry, perhaps with a smaller read, or `mailctl permissions restart-host` if it stays stalled. Do not reinstall."


def _run_error_code(response: dict[str, Any]) -> str:
    """The code of a host's error answer to `run`.

    A read the host stopped at the caller's deadline is a timeout. A host
    from an older build calls it `capability_host_unhealthy`, which reads as a broken
    install, so that answer is recognised by its words.
    """
    code = str(response.get("code") or HOST_UNHEALTHY_CODE)
    message = str(response.get("message") or "")
    if code == HOST_UNHEALTHY_CODE and message.startswith("hosted command exceeded its client deadline"):
        return HOST_TIMEOUT_CODE
    return code


def _unfinished_index(argv: list[str], response: dict[str, Any]) -> dict[str, Any] | None:
    """The payload, when `response` is a round of `index build|update` that did
    not finish. The engine stops each round inside the host's time limit and saves it."""
    if first_command(argv) != "index" or response.get("status") == "error" or response.get("exitCode"):
        return None
    payload = parse_json(_decode_b64(response.get("stdoutBase64")).decode("utf-8", errors="replace"))
    if isinstance(payload, dict) and payload.get("complete") is False and "built" in payload:
        return payload
    return None


_INDEX_CONTINUE = "The index keeps what it saved; run `mailctl index update` to continue."


def run(argv: list[str], *, timeout: float = 180, json_mode: bool = False) -> int:
    """Run one read in the host and relay its output. Callers check `should_route` first.

    `index build` and `update` run in rounds until the index is complete, so
    the host answers other reads in between, and a build stopped by Ctrl-C
    keeps what it saved for the next `index update`.
    """
    try:
        response = _completion(argv, timeout=timeout, json_mode=json_mode)
        while (unfinished := _unfinished_index(argv, response)) and unfinished["built"]:
            print(f"Indexed {unfinished.get('count', 0):,} messages so far; continuing…", file=sys.stderr, flush=True)
            argv = ["update" if item == "build" else item for item in argv]
            response = _completion(argv, timeout=timeout, json_mode=json_mode)
    except KeyboardInterrupt:
        if first_command(argv) != "index":
            raise
        print(f"\nStopped. {_INDEX_CONTINUE}", file=sys.stderr)
        return 130
    except CapabilityPolicyError as exc:
        code = "read_only" if str(exc).startswith("read_only:") else "invalid_argument"
        emit_error(code=code, message=str(exc))
        return 1 if code == "read_only" else 2
    except CapabilityHostError as exc:
        emit_error(code=exc.code, message=str(exc), fix=HOST_UNAVAILABLE_FIX)
        return 1

    if response.get("status") == "error":
        code = _run_error_code(response)
        if code == FULL_DISK_ACCESS_CODE:
            fix = FULL_DISK_ACCESS_FIX
        elif code == PROTOCOL_MISMATCH_CODE:
            fix = HOST_UNAVAILABLE_FIX
        elif code == HOST_TIMEOUT_CODE:
            fix = HOST_TIMEOUT_FIX
        else:
            fix = None
        emit_error(
            code=code,
            message=str(response.get("message") or "Capability Host error"),
            fix=str(response["fix"]) if isinstance(response.get("fix"), str) else fix,
        )
        return 1
    if response.get("protocolVersion") != PROTOCOL_VERSION:
        emit_error(
            code=PROTOCOL_MISMATCH_CODE,
            message=f"Capability Host protocol mismatch. Reinstall MailCTL, then {HOST_UNAVAILABLE_FIX}.",
            fix="Reinstall MailCTL: open Install MailCTL from the release, or run ./install.sh from a checkout.",
        )
        return 1

    stdout = _decode_b64(response.get("stdoutBase64"))
    if first_command(argv) == "attachments":
        try:
            stdout = _deliver_stdout(stdout)
        except SaveFailed as exc:
            emit_error(code=SAVE_FAILED_CODE, message=str(exc))
            return 1
    _write_stream(sys.stdout, stdout if json_mode else _for_person(stdout))
    _write_stream(sys.stderr, _decode_b64(response.get("stderrBase64")))
    if unfinished:  # A round that indexed nothing: asking again would not help.
        print(f"The index is not complete. {_INDEX_CONTINUE}", file=sys.stderr)
        return 1
    try:
        return int(response.get("exitCode") or 0)
    except (TypeError, ValueError):
        return 1


def run_hosted(argv: list[str], *, timeout: float = 180) -> Any:
    """Return decoded hosted JSON for local helpers (doctor, open)."""

    mode = capability_host_mode()
    if mode == "direct" or os.environ.get(CAPABILITY_HOST_ACTIVE_ENV) == "1":
        from io import StringIO
        import contextlib

        from .engine.dispatch import run_hosted as engine_run

        stdout = StringIO()
        stderr = StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = engine_run(["--json", *argv] if "--json" not in argv else argv)
        parsed = parse_json(stdout.getvalue())
        if parsed is None:
            err = parse_json(stderr.getvalue())
            if isinstance(err, dict):
                raise HostedBrokerError(str(err.get("code") or HOST_UNHEALTHY_CODE), str(err.get("message") or stderr.getvalue()))
            raise HostedBrokerError(HOST_UNHEALTHY_CODE, stderr.getvalue() or "engine did not return JSON")
        if code != 0 and isinstance(parsed, dict) and parsed.get("status") == "error":
            raise HostedBrokerError(str(parsed.get("code") or HOST_UNHEALTHY_CODE), str(parsed.get("message") or "error"))
        return _delivered(parsed)

    try:
        response = _completion(argv, timeout=timeout, json_mode=True)
    except CapabilityPolicyError as exc:
        code = "read_only" if str(exc).startswith("read_only:") else "invalid_argument"
        raise HostedBrokerError(code, str(exc)) from exc
    except CapabilityHostError as exc:
        raise HostedBrokerError(exc.code, str(exc)) from exc
    if response.get("status") == "error":
        raise HostedBrokerError(_run_error_code(response), str(response.get("message") or "Capability Host error"))
    if response.get("protocolVersion") != PROTOCOL_VERSION:
        raise HostedBrokerError(
            PROTOCOL_MISMATCH_CODE,
            f"Capability Host protocol mismatch. Reinstall MailCTL, then {HOST_UNAVAILABLE_FIX}.",
        )
    parsed = parse_json(_decode_b64(response.get("stdoutBase64")).decode("utf-8", errors="replace"))
    if parsed is None:
        stderr = _decode_b64(response.get("stderrBase64")).decode("utf-8", errors="replace")
        err = parse_json(stderr)
        if isinstance(err, dict) and err.get("code"):
            raise HostedBrokerError(str(err["code"]), str(err.get("message") or stderr))
        raise HostedBrokerError(HOST_UNHEALTHY_CODE, "Capability Host did not return JSON.")
    return _delivered(parsed)


def _delivered(parsed: Any) -> Any:
    if isinstance(parsed, dict) and "export" in parsed:
        try:
            return deliver_exports(parsed)
        except SaveFailed as exc:
            raise HostedBrokerError(SAVE_FAILED_CODE, str(exc)) from exc
    return parsed


def should_route(command: str | None) -> bool:
    if os.environ.get(CAPABILITY_HOST_ACTIVE_ENV) == "1":
        return False
    try:
        if command_scope(command) != "hosted":
            return False
    except CapabilityPolicyError:
        return False
    mode = capability_host_mode()
    if mode == "direct":
        return False
    if mode == "force":
        return True
    return socket_metadata().get("secure") is True or host_executable_path().is_file()


def restart_host() -> dict[str, Any]:
    """Restart the host, or start it when launchd does not have its service loaded."""
    from . import LAUNCH_AGENT_LABEL, launch_agents
    from .paths import launch_agent_path

    label = f"gui/{os.getuid()}/{LAUNCH_AGENT_LABEL}"
    process = subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", label],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if process.returncode != 0 and launch_agent_path().is_file():
        # kickstart only knows a loaded service.
        subprocess.run(["/bin/launchctl", "enable", label], capture_output=True, timeout=15, check=False)
        try:
            launch_agents.bootstrap(LAUNCH_AGENT_LABEL, launch_agent_path())
            return {"status": "restarted", "label": LAUNCH_AGENT_LABEL, "exitCode": 0, "stderr": ""}
        except launch_agents.LaunchAgentError as exc:
            return {"status": "error", "label": LAUNCH_AGENT_LABEL, "exitCode": process.returncode, "stderr": str(exc)}
    return {
        "status": "restarted" if process.returncode == 0 else "error",
        "label": LAUNCH_AGENT_LABEL,
        "exitCode": process.returncode,
        "stderr": (process.stderr or "").strip(),
    }
