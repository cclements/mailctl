"""Files a client uploads to the HTTP endpoint for a draft (draft MCP Files extension).

1. The client calls a draft tool with a FileInput that has no `data`.
2. The server checks all it can without the bytes, then answers `input_required`
   with one upload target per file and a signed `requestState`.
3. The client PUTs each file to its target, with its bearer token.
4. The client repeats the call with `requestState`, and the draft is made.

A `requestState` works once, because a second run would make a second draft.
Everything but the bytes lives in this process: after a restart an old
`requestState` is refused, and the files it left are deleted.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

from ..drafts import MAX_TOTAL_BYTES
from ..paths import ensure_private_dir, support_dir, uploads_dir
from ..writes import WriteError
from .attachments import check_digest
from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .protocol import FILES_EXTENSION

# An upload may start for ten minutes, and its call may be repeated for ten
# more, so one that starts at the last moment still has time to finish.
START_SECONDS = 10 * 60
STATE_SECONDS = 20 * 60
# What all waiting uploads may take together, so no client can fill the disk:
# five of the largest drafts.
MAX_FILES = 100
MAX_BYTES = 5 * MAX_TOTAL_BYTES
CHUNK = 256 * 1024

# A type/subtype with optional printable parameters: safe to send back as a header.
_MEDIA_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+( *;[\x20-\x7e]*[\x21-\x7e])?")


@dataclass
class Upload:
    path: Path
    size: int
    content_type: str
    principal: str
    start_by: float
    expires: float
    writing: bool = False
    sha256: bytes | None = None  # Set once every byte is on disk.


def _canonical(value: Any) -> Any:
    """Equal JSON values in one form: `1.0` is `1`. Key order is left to json.dumps."""
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _call_digest(tool: str, arguments: Any) -> str:
    text = json.dumps([tool, _canonical(arguments)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class UploadStore:
    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._uploads: dict[str, Upload] = {}
        self._consumed: dict[str, float] = {}

    # MARK: The tool call

    def request(self, tool: str, arguments: Any, principal: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        """The answer that asks the client to upload `items`, with a target for each."""
        self.sweep()
        ensure_private_dir(support_dir())
        root = ensure_private_dir(uploads_dir())
        now = int(time.time())  # Whole seconds, as `expiresAt` has them.
        files: dict[str, str] = {}
        targets = []
        with self._lock:
            held = sum(upload.size for upload in self._uploads.values())
            if (len(self._uploads) + len(items) > MAX_FILES
                    or held + sum(item["size"] for item in items) > MAX_BYTES):
                raise WriteError(
                    "Too many uploads are waiting for their tool call.",
                    code="uploads_full",
                    exit_code=1,
                    fix="Try again in 20 minutes, when the unused ones expire, or send small files inline.",
                )
            for item in items:
                upload_id = files[item["id"]] = secrets.token_urlsafe(24)
                declared = item["mimeType"]
                content_type = declared if _MEDIA_TYPE.fullmatch(declared) else "application/octet-stream"
                self._uploads[upload_id] = Upload(
                    root / upload_id, item["size"], content_type, principal, now + START_SECONDS, now + STATE_SECONDS
                )
                targets.append({
                    "fileId": item["id"],
                    "path": f"/uploads/{upload_id}",
                    "method": "PUT",
                    "headers": {"Content-Type": content_type},
                    "credentials": "include",
                    "expiresAt": datetime.fromtimestamp(now + START_SECONDS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
        state = {
            "call": _call_digest(tool, arguments),
            "principal": principal,
            # Its presence also says an upload was asked for, so no second one follows.
            "files": files,
            "expires": now + STATE_SECONDS,
            "nonce": secrets.token_urlsafe(16),
        }
        return {
            "resultType": "input_required",
            "requestState": self._sign(state),
            "_meta": {FILES_EXTENSION: {"uploads": targets}},
        }

    def verify(self, request_state: Any, tool: str, arguments: Any, principal: str) -> dict[str, Any]:
        """The state, if this server issued it for this very call and caller and it is unused."""
        body, _, signature = request_state.partition(".") if isinstance(request_state, str) else ("", "", "")
        if not hmac.compare_digest(signature.encode("utf-8", "replace"), self._signature(body).encode("ascii")):
            raise JsonRpcError(INVALID_PARAMS, "requestState is not one this server issued, or the server restarted")
        state = json.loads(base64.urlsafe_b64decode(body))
        with self._lock:
            used = state["nonce"] in self._consumed
        if used or state["expires"] < time.time():
            raise JsonRpcError(INVALID_PARAMS, "requestState was already used or has expired")
        if state["call"] != _call_digest(tool, arguments) or state["principal"] != principal:
            raise JsonRpcError(INVALID_PARAMS, "requestState belongs to a different call or caller")
        return state

    def arrived(self, state: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Path]:
        """Each uploaded file's path by its id. Every byte is there, and matches a digest if one was given."""
        paths: dict[str, Path] = {}
        with self._lock:
            found = {item["id"]: self._uploads.get(state["files"][item["id"]]) for item in items}
        for item in items:
            upload = found[item["id"]]
            if upload is None or upload.sha256 is None:
                raise WriteError(f"The file {item['id']!r} has not arrived. No draft was made.", code="upload_missing")
            check_digest(item, upload.sha256)
            paths[item["id"]] = upload.path
        return paths

    def consume(self, state: dict[str, Any]) -> None:
        """Use the state up, just before the draft is made. Of two repeats at once, one gets through."""
        with self._lock:
            if state["nonce"] in self._consumed:
                raise JsonRpcError(INVALID_PARAMS, "requestState was already used or has expired")
            self._consumed[state["nonce"]] = state["expires"]
            for upload_id in state["files"].values():
                if upload_id in self._uploads:
                    self._uploads[upload_id].expires = time.time() + STATE_SECONDS

    def release(self, state: dict[str, Any]) -> None:
        """The command is done: forget its files. Until now they count as waiting."""
        with self._lock:
            for upload_id in state["files"].values():
                self._drop(upload_id)

    # MARK: The PUT

    def receive(
        self, upload_id: str, principal: str, length: int, content_type: str | None, stream: BinaryIO
    ) -> tuple[int, str]:
        """Store one PUT body. Returns the HTTP status and a message."""
        with self._lock:
            upload = self._uploads.get(upload_id)
            if upload is None or upload.principal != principal or time.time() > upload.start_by:
                return 404, "No upload is waiting here, or it expired"
            if upload.writing or upload.sha256 is not None:
                return 409, "This upload target takes one write"
            if length != upload.size:
                return 400, f"This upload must be exactly {upload.size} bytes"
            if content_type != upload.content_type:
                return 400, f"This upload's Content-Type must be {upload.content_type}"
            upload.writing = True
        digest = hashlib.sha256()
        done = False
        try:
            fd = os.open(upload.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                left = length
                while left:
                    # read1 returns what has come, so a trickle cannot outlast the deadline.
                    chunk = stream.read1(min(CHUNK, left))  # type: ignore[attr-defined]
                    if not chunk or time.time() > upload.expires:
                        return 400, "The upload stopped before its last byte"
                    handle.write(chunk)
                    digest.update(chunk)
                    left -= len(chunk)
            done = True
            return 201, "Stored"
        except OSError:
            return 400, "The upload failed"
        finally:
            with self._lock:
                upload.writing = False
                # A failed write leaves the target open for another try.
                if done and self._uploads.get(upload_id) is upload:
                    upload.sha256 = digest.digest()
                else:
                    self._unlink(upload.path)

    # MARK: Cleaning up

    def sweep(self) -> None:
        """Delete what expired. The HTTP server calls this about twice a second."""
        now = time.time()
        with self._lock:
            for upload_id in [key for key, upload in self._uploads.items() if upload.expires < now]:
                self._drop(upload_id)
            self._consumed = {nonce: expires for nonce, expires in self._consumed.items() if expires >= now}

    def clear(self) -> None:
        """Delete every upload on disk. Only for the server's start and stop: one server owns the folder."""
        with self._lock:
            self._uploads.clear()
            with contextlib.suppress(OSError):
                for path in list(uploads_dir().iterdir()):
                    self._unlink(path)

    def _drop(self, upload_id: str) -> None:
        upload = self._uploads.pop(upload_id, None)
        if upload is not None:
            self._unlink(upload.path)

    @staticmethod
    def _unlink(path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

    # MARK: Signing

    def _signature(self, body: str) -> str:
        return hmac.new(self._key, body.encode("utf-8", "replace"), hashlib.sha256).hexdigest()

    def _sign(self, state: dict[str, Any]) -> str:
        body = base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode("utf-8")).decode("ascii")
        return f"{body}.{self._signature(body)}"


__all__ = ["UploadStore"]
