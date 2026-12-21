"""Turn a draft tool's `attachments` argument into `--attach` paths.

An MCP client names an attachment one of three ways:

- `{"path": "/Users/.../file.pdf"}`, a file on this Mac. Only a client on this
  Mac can mean that, so the Tailscale endpoint refuses it: a remote client
  holding the bearer token could otherwise attach any file this user can read
  and read it back out of Drafts.
- `{"name": "file.pdf", "content_base64": "..."}`, the bytes themselves. They
  are written to a private temporary directory for the length of the call, and
  the CLI then treats them like any other file: checked, staged, attached.
- A `FileInput` of the draft Files extension (`io.modelcontextprotocol/files`):
  `id`, `mimeType`, `size`, and the bytes in `data`, or no `data` when the
  client uploads them apart from the call (see uploads.py, HTTP only).

The bytes never reach a log: they go from the request to that file and on.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from ..drafts import MAX_FILE_BYTES, MAX_TOTAL_BYTES, _safe_name
from ..writes import WriteError
from .jsonrpc import INVALID_PARAMS, JsonRpcError

# Decoded bytes one call may carry inline. The CLI's own limits still apply.
INLINE_MAX_BYTES = 18 * 1024 * 1024

# FileInput `data` one HTTP request may carry. Base64 makes it 2.7 MiB, which
# leaves 1.3 MiB of the 4 MiB body for the rest: enough for the longest body
# text, 100,000 characters, with every one escaped (1.2 MB).
HTTP_INLINE_MAX_BYTES = 2 * 1024 * 1024

_ASCII_SPACE = str.maketrans("", "", " \t\r\n\f\v")

ATTACHMENT_ITEM = {
    "type": "object",
    "description": (
        "One attachment: {\"path\": ...} for a file on this Mac (refused over the Tailscale "
        "endpoint), or {\"name\": ..., \"content_base64\": ...} for the bytes themselves."
    ),
    "properties": {
        "path": {"type": "string", "description": "Absolute path of a file on this Mac.", "maxLength": 4096},
        "name": {"type": "string", "description": "File name for inline bytes.", "maxLength": 255},
        "content_base64": {
            "type": "string",
            "description": "The file's bytes, base64.",
            "maxLength": 26 * 1024 * 1024,
        },
    },
    "additionalProperties": False,
}

# Listed only to a client that declared the Files extension. `x-mcp-file` tells
# its host to fill the object in itself, so the model never types file bytes.
FILE_INPUT = {
    "type": "object",
    "x-mcp-file": {"maxSize": MAX_FILE_BYTES},
    "description": "A file the app sends: its bytes in data, or uploaded separately.",
    "properties": {
        "id": {"type": "string", "minLength": 1, "maxLength": 128},
        "name": {"type": "string", "maxLength": 1024},
        "mimeType": {"type": "string", "maxLength": 255},
        "size": {"type": "integer", "minimum": 0},
        "digest": {
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "enum": ["sha-256"]},
                "value": {"type": "string", "maxLength": 64},
            },
            "required": ["algorithm", "value"],
            "additionalProperties": False,
        },
        "data": {"type": "string"},
    },
    "required": ["id", "mimeType", "size"],
    "additionalProperties": False,
}


def _refused(message: str, code: str = "attachment_refused") -> WriteError:
    """A file the draft cannot take. The client gets it as a failed tool call, like the CLI's own refusals."""
    return WriteError(message, code=code)


def _decode(text: str) -> bytes:
    # `base64` ends with a newline and MIME wraps at 76 columns. Line breaks
    # and spaces go; anything else must still be base64.
    return base64.b64decode(text.translate(_ASCII_SPACE), validate=True)


def refuse_null_data(arguments: Any) -> None:
    """The Files draft treats `data: null` as undecodable data, not as a malformed argument."""
    items = arguments.get("attachments") if isinstance(arguments, dict) else None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and "data" in item and item["data"] is None:
            raise _refused("An attachment's data is null; send base64, or leave data out to upload the file.")


def is_file_input(item: dict[str, Any]) -> bool:
    return "mimeType" in item


def check_digest(item: dict[str, Any], sha256: bytes) -> None:
    digest = item.get("digest")
    expected = base64.urlsafe_b64encode(sha256).decode("ascii").rstrip("=")
    if digest is not None and digest["value"].rstrip("=") != expected:
        raise _refused(f"The file {item['id']!r} does not match its sha-256 digest.")


def check_files(arguments: dict[str, Any], *, max_inline: int) -> tuple[dict[str, bytes], list[dict[str, Any]]]:
    """Check a call's FileInputs: the bytes of the inline ones by id, and the items still to upload.

    These are the CLI's own limits, checked early so that a file it would
    refuse is never uploaded.
    """
    items = [item for item in arguments.get("attachments") or [] if is_file_input(item)]
    if len({item["id"] for item in items}) != len(items):
        raise _refused("Two attachments have the same id.")
    for item in items:
        if item["size"] == 0:
            raise _refused(f"The file {item['id']!r} is empty.")
        if item["size"] > MAX_FILE_BYTES:
            raise _refused(
                f"The file {item['id']!r} is {item['size']} bytes; a draft attachment can be at most {MAX_FILE_BYTES}.",
                "attachment_too_large",
            )
    total = sum(item["size"] for item in items)
    if total > MAX_TOTAL_BYTES:
        raise _refused(
            f"The attachments come to {total} bytes; a draft can carry at most {MAX_TOTAL_BYTES}.",
            "attachment_too_large",
        )
    inline = [item for item in items if "data" in item]
    if sum(item["size"] for item in inline) > max_inline:
        raise _refused(f"Inline files can come to at most {max_inline} bytes here.", "attachment_too_large")
    files: dict[str, bytes] = {}
    for item in inline:
        try:
            data = _decode(item["data"])
        except (binascii.Error, ValueError):
            raise _refused(f"The data of the file {item['id']!r} is not base64.") from None
        if len(data) != item["size"]:
            raise _refused(f"The file {item['id']!r} says {item['size']} bytes and has {len(data)}.")
        check_digest(item, hashlib.sha256(data).digest())
        files[item["id"]] = data
    return files, [item for item in items if "data" not in item]


def prepare_attachments(
    arguments: dict[str, Any], *, remote: bool, files: dict[str, bytes | Path] | None = None
) -> tuple[dict[str, Any], Callable[[], None]]:
    """Return the arguments with `attach_paths` filled in, and a cleanup to run after.

    `files` holds what each FileInput's id stands for, already checked: the
    bytes sent inline, or the path of a finished upload, which is moved here
    so that the same cleanup covers it.
    """
    items = arguments.get("attachments") or []
    folder: Path | None = None

    def cleanup() -> None:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)

    def place(index: int, name: str, content: bytes | Path) -> str:
        nonlocal folder
        if folder is None:
            folder = Path(tempfile.mkdtemp(prefix="mailctl-inline-"))
        sub = folder / str(index)
        sub.mkdir(mode=0o700)
        target = sub / _safe_name(name)
        if isinstance(content, Path):
            shutil.move(content, target)
        else:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
        return str(target)

    paths: list[str] = []
    total = 0
    try:
        for index, item in enumerate(items):
            if is_file_input(item):
                name = item.get("name") or "attachment" + (mimetypes.guess_extension(item["mimeType"]) or "")
                paths.append(place(index, name, (files or {})[item["id"]]))
                continue
            has_path = "path" in item
            has_bytes = "content_base64" in item
            if has_path == has_bytes:
                raise JsonRpcError(
                    INVALID_PARAMS,
                    f"attachments[{index}] needs either path, or name and content_base64.",
                )
            if has_path:
                if remote:
                    raise JsonRpcError(
                        INVALID_PARAMS,
                        "Over the Tailscale endpoint, attach files inline with name and content_base64. "
                        "A path names a file on the Mac serving MailCTL, and remote callers cannot attach those.",
                    )
                paths.append(str(item["path"]))
                continue
            if not item.get("name"):
                raise JsonRpcError(INVALID_PARAMS, f"attachments[{index}] needs a name for its bytes.")
            try:
                data = _decode(str(item["content_base64"]))
            except (binascii.Error, ValueError):
                raise JsonRpcError(INVALID_PARAMS, f"attachments[{index}].content_base64 is not base64.") from None
            total += len(data)
            if total > INLINE_MAX_BYTES:
                raise JsonRpcError(INVALID_PARAMS, f"Inline attachments can come to at most {INLINE_MAX_BYTES} bytes.")
            paths.append(place(index, str(item["name"]), data))
    except BaseException:
        cleanup()
        raise
    prepared = dict(arguments)
    prepared["attach_paths"] = paths
    return prepared, cleanup


__all__ = [
    "ATTACHMENT_ITEM",
    "FILE_INPUT",
    "HTTP_INLINE_MAX_BYTES",
    "INLINE_MAX_BYTES",
    "check_digest",
    "check_files",
    "is_file_input",
    "prepare_attachments",
    "refuse_null_data",
]
