"""JSON emit, parse, and MCP list wrapping."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from typing import Any

RESULT_BYTE_LIMIT = 48_000
STDERR_BYTE_LIMIT = 16_000


def _json_default(value: Any) -> Any:
    """The types MailCTL reads that JSON cannot carry.

    A BLOB from SQLite, as bytes: columns known to hold bytes are decoded
    where they are read (see `rows.document_id_text`), and this is for the
    next one nobody has met yet, so that it prints as hex instead of ending
    the command in a traceback. A plist `<date>`, as a datetime: printed in
    UTC like every other MailCTL date. plistlib reads it as a naive UTC time.
    """
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex().upper()
    if isinstance(value, datetime):
        utc = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


# Characters JSON may carry raw that a terminal acts on: DEL, the C1 controls
# (U+0085 and U+009B, CSI, among them), and the bidirectional overrides and
# isolates that make text read in another order. json.dumps already escapes
# C0. Mail text holds any of them, so they are written as \uXXXX escapes: the
# same JSON value, which a terminal or a log viewer cannot act on.
_TERMINAL_UNSAFE = re.compile("[\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _escape_unsafe(text: str) -> str:
    return _TERMINAL_UNSAFE.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def dumps(value: Any, *, pretty: bool = True) -> str:
    if pretty:
        text = json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True, default=_json_default)
    else:
        text = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=_json_default
        )
    # Outside strings JSON holds only ASCII, so every match is inside a string.
    return _escape_unsafe(text)


def parse_json(text: str) -> Any | None:
    trimmed = text.strip()
    if not trimmed:
        return None
    try:
        return json.loads(trimmed)
    except json.JSONDecodeError:
        return None


def wrap_list(value: Any) -> Any:
    if isinstance(value, list):
        return {"items": value, "count": len(value)}
    return value


def emit_json(value: Any, *, pretty: bool = True, stream: Any = None) -> None:
    handle = sys.stdout if stream is None else stream
    handle.write(dumps(value, pretty=pretty) + "\n")


def emit_error(
    *,
    code: str,
    message: str,
    status: str = "error",
    reason: str | None = None,
    fix: str | None = None,
    details: Any | None = None,
) -> None:
    payload: dict[str, Any] = {"status": status, "code": code, "message": message}
    if reason is not None:
        payload["reason"] = reason
    if fix is not None:
        payload["fix"] = fix
    if details is not None:
        payload["details"] = details
    emit_json(payload, stream=sys.stderr)


def clip(text: str, limit: int) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore"), True
