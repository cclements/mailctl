"""Unsubscribe bitmask, List-Unsubscribe headers, and user decisions. Read-only."""

from __future__ import annotations

import re
from email.parser import BytesParser, HeaderParser
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from .emlx import SAFE_POLICY
from .plists import unwrap_ubiquitous

# +[EMListUnsubscribeDetector validatedUnsubscribeTypeForHeader:dkimVerified:]
# store values {0,1,2,3,6,7} only; never 4 or 5 alone.
UNSUBSCRIBE_MAILTO = 1
UNSUBSCRIBE_HTTP = 2
UNSUBSCRIBE_ONE_CLICK = 4

UNSUBSCRIBE_FLAGS = (
    (UNSUBSCRIBE_MAILTO, "mailto"),
    (UNSUBSCRIBE_HTTP, "http"),
    (UNSUBSCRIBE_ONE_CLICK, "oneClick"),
)

_ANGLE = re.compile(r"<([^>]+)>")
_BARE_URI = re.compile(r"(?i)\b((?:mailto|https?):[^\s,>]+)")
# A folded header line: a line break and the whitespace that starts the next line.
_FOLD = re.compile(r"\r?\n[ \t]+")
_SPACE = re.compile(r"\s")
# The longest List-Unsubscribe or List-Id read. Real ones are a few hundred
# bytes; the patterns above take time that grows with the square of a header
# made of `<`.
HEADER_MAX_CHARS = 8 * 1024
# The schemes an unsubscribe target may have. Anything else (shortcuts:,
# file:, javascript:, x-apple...) is dropped, not passed on under a label.
TARGET_SCHEMES = {"mailto": "mailto", "http": "http", "https": "http"}


def decode_unsubscribe_type(value: Any) -> dict[str, Any]:
    """Bitmask: 1 mailto, 2 http, 4 oneClick. 0 = header seen but unusable; NULL = none."""
    if value is None:
        return {
            "code": None,
            "mailto": False,
            "http": False,
            "oneClick": False,
            "flags": [],
            "present": False,
            "usable": False,
        }
    try:
        code = int(value)
    except (TypeError, ValueError):
        return {
            "code": value,
            "mailto": False,
            "http": False,
            "oneClick": False,
            "flags": [],
            "present": True,
            "usable": False,
        }
    flags = [name for bit, name in UNSUBSCRIBE_FLAGS if code & bit]
    return {
        "code": code,
        "mailto": bool(code & UNSUBSCRIBE_MAILTO),
        "http": bool(code & UNSUBSCRIBE_HTTP),
        "oneClick": bool(code & UNSUBSCRIBE_ONE_CLICK),
        "flags": flags,
        "present": True,
        "usable": code != 0,
    }


def _target_type(uri: str) -> str | None:
    """`mailto` or `http` (for http and https), by the URI's own scheme; None for any other."""
    try:
        scheme = urlsplit(uri).scheme.lower()
    except ValueError:
        return None
    if scheme == "mailto" or (scheme in ("http", "https") and uri.lower().startswith(scheme + "://")):
        return TARGET_SCHEMES[scheme]
    return None


def _unfolded(uri: str) -> str | None:
    """The URI inside <...> with header folding taken out, or None when the
    sender wrote a space into it. A fold is a line break and the whitespace
    after it; dropping it restores the URI as written. Any other whitespace
    would have to be guessed away, which makes a URI the sender did not write.
    """
    joined = _FOLD.sub("", uri).strip()
    return None if _SPACE.search(joined) else joined


def parse_list_unsubscribe(header: str | None) -> list[dict[str, str]]:
    """List-Unsubscribe targets: http, https and mailto URIs only.

    Pass the header with its line breaks (ParsedEmlx.header_map(folded=...)),
    so a URI folded across two lines is read whole.
    """
    if not header or not str(header).strip():
        return []
    text = str(header)[:HEADER_MAX_CHARS]
    candidates = [_unfolded(match.group(1)) for match in _ANGLE.finditer(text)]
    if not candidates:
        candidates = [match.group(1).strip() for match in _BARE_URI.finditer(text)]
    seen: set[str] = set()
    targets: list[dict[str, str]] = []
    for uri in candidates:
        if not uri or uri in seen:
            continue
        kind = _target_type(uri)
        if kind is None:
            continue
        seen.add(uri)
        targets.append({"type": kind, "uri": uri})
    return targets


def parse_list_unsubscribe_post(header: str | None) -> bool:
    if not header:
        return False
    return "list-unsubscribe=one-click" in str(header).lower()


def _header_lookup(headers: Mapping[str, Any], name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            if value is None:
                return None
            return str(value)
    return None


def headers_from_rfc822(raw: bytes | bytearray | str) -> dict[str, str]:
    """Header values by name. List-Unsubscribe keeps its line breaks (see parse_list_unsubscribe)."""
    if isinstance(raw, str):
        parsed = HeaderParser(policy=SAFE_POLICY).parsestr(raw)
    else:
        parsed = BytesParser(policy=SAFE_POLICY).parsebytes(bytes(raw))
    out: dict[str, str] = {}
    for key, value in parsed.items():
        out[key] = value
    for key, value in parsed.raw_items():
        if key.lower() == "list-unsubscribe":
            out[key] = str(value).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return out


def _skip_emlx_count_line(raw: bytes) -> bytes:
    """emlx framing: first line is a decimal byte count. Best-effort without engine.emlx."""
    if not raw:
        return raw
    if raw[:1] in b"0123456789" and b"\n" in raw[:32]:
        first, rest = raw.split(b"\n", 1)
        if first.strip().isdigit():
            return rest
    return raw


def headers_from_emlx_bytes(raw: bytes | bytearray) -> dict[str, str]:
    return headers_from_rfc822(_skip_emlx_count_line(bytes(raw)))


def list_unsubscribe_from_headers(headers: Mapping[str, Any] | None) -> list[dict[str, str]]:
    if not headers:
        return []
    return parse_list_unsubscribe(_header_lookup(headers, "List-Unsubscribe"))


def one_click_from_headers(headers: Mapping[str, Any] | None) -> bool:
    if not headers:
        return False
    return parse_list_unsubscribe_post(_header_lookup(headers, "List-Unsubscribe-Post"))


def decode_unsubscribe_decisions(plist: Any) -> list[dict[str, Any]]:
    """listUnsubscribeInfo.plist keys L:<list-id> / S:<sender>; values accepted|ignored."""
    items: list[dict[str, Any]] = []
    mapping = unwrap_ubiquitous(plist) if plist else {}
    for key, value in mapping.items():
        decision = value.get("value", value) if isinstance(value, Mapping) else value
        if isinstance(decision, Mapping):
            decision = decision.get("decision") or decision.get("value")
        key_text = str(key)
        kind = None
        identifier = key_text
        if key_text.startswith("L:"):
            kind = "list"
            identifier = key_text[2:]
        elif key_text.startswith("S:"):
            kind = "sender"
            identifier = key_text[2:]
        items.append(
            {
                "key": key_text,
                "kind": kind,
                "identifier": identifier,
                "decision": decision,
            }
        )
    return items


def _identifier_key(value: Any) -> str:
    """Compare form of a list id or address: the <...> token when there is one
    (`Weekly Digest <weekly.example.test>` gives weekly.example.test), lowercase."""
    text = str(value or "")[:HEADER_MAX_CHARS]
    match = _ANGLE.search(text)
    return (match.group(1) if match else text).strip().lower()


def lookup_decision(
    decisions: Iterable[Mapping[str, Any]] | None,
    *,
    list_id: str | None = None,
    sender: str | None = None,
) -> str | None:
    """Mail's saved answer for this list, else for this sender.

    Keys are `L:<list-id>` and `S:<address>` (NOTES-FOR-BUILDERS K14). Pass the
    sender as a bare address; the List-Id header may be passed whole.
    """
    items = list(decisions or [])
    for kind, value in (("list", list_id), ("sender", sender)):
        wanted = _identifier_key(value)
        if not wanted:
            continue
        for item in items:
            if item.get("kind") == kind and _identifier_key(item.get("identifier")) == wanted:
                decision = item.get("decision")
                return str(decision) if decision is not None else None
    return None


def unsubscribe_info(
    *,
    unsubscribe_type: Any = None,
    headers: Mapping[str, Any] | bytes | bytearray | str | None = None,
    decisions: Iterable[Mapping[str, Any]] | None = None,
    list_id: str | None = None,
    sender: str | None = None,
) -> dict[str, Any]:
    decoded = decode_unsubscribe_type(unsubscribe_type)
    header_map: Mapping[str, Any] | None
    if isinstance(headers, Mapping):
        header_map = headers
    elif isinstance(headers, (bytes, bytearray)):
        header_map = headers_from_emlx_bytes(headers)
    elif isinstance(headers, str):
        header_map = headers_from_rfc822(headers)
    else:
        header_map = None
    targets = list_unsubscribe_from_headers(header_map)
    one_click_header = one_click_from_headers(header_map)
    if header_map is not None and list_id is None:
        list_id = _header_lookup(header_map, "List-Id")
    return {
        "type": decoded,
        "targets": targets,
        "oneClickHeader": one_click_header,
        "decision": lookup_decision(decisions, list_id=list_id, sender=sender),
    }
