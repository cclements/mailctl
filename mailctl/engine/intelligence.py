"""Generated summaries, Follow Up, Remind Me, Send Later, urgent, high-impact."""

from __future__ import annotations

import plistlib
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping


def epoch_to_iso(value: Any) -> str | None:
    """Unix epoch seconds → ISO 8601 UTC with a Z suffix. 0 and None are null."""
    if value is None or value is False:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return text
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts == 0:
        return None
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_uid(obj: Any, objects: list[Any], stack: frozenset[int] | None = None) -> Any:
    """Walk an NSKeyedArchiver UID into `$objects`. No Foundation."""
    seen = stack if stack is not None else frozenset()
    if isinstance(obj, plistlib.UID):
        idx = int(obj.data)
        if idx in seen or idx < 0 or idx >= len(objects):
            return None
        return resolve_uid(objects[idx], objects, seen | {idx})
    if isinstance(obj, dict):
        if "NS.string" in obj:
            return resolve_uid(obj["NS.string"], objects, seen)
        # Live generated_summaries store NSAttributedString {NSString, NSAttributes}.
        if "NSString" in obj and ("NSAttributes" in obj or "$class" in obj):
            return resolve_uid(obj["NSString"], objects, seen)
        if "NS.keys" in obj and "NS.objects" in obj:
            keys = resolve_uid(obj["NS.keys"], objects, seen)
            vals = resolve_uid(obj["NS.objects"], objects, seen)
            if isinstance(keys, list) and isinstance(vals, list):
                return {key: val for key, val in zip(keys, vals)}
        resolved: dict[str, Any] = {}
        for key, val in obj.items():
            if key in {"$class", "$classes", "$classname"}:
                continue
            resolved[key] = resolve_uid(val, objects, seen)
        return resolved
    if isinstance(obj, list):
        return [resolve_uid(item, objects, seen) for item in obj]
    return obj


def walk_keyed_archiver(plist: Mapping[str, Any]) -> Any:
    """Resolve `$top` through `$objects`. Returns the decoded top mapping."""
    objects = list(plist.get("$objects") or [])
    top = plist.get("$top", {})
    return resolve_uid(top, objects)


def _summary_text(value: Any) -> str | None:
    """Normalize a walked summary leaf to a string. `$null` is absent."""
    if value is None or value is False:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "$null":
            return None
        return value
    if isinstance(value, Mapping):
        if "NSString" in value:
            return _summary_text(value.get("NSString"))
        if "NS.string" in value:
            return _summary_text(value.get("NS.string"))
    return str(value)


def _pick_summary_fields(resolved: Any) -> dict[str, Any]:
    top_line = None
    synopsis = None
    if isinstance(resolved, dict):
        top_line = resolved.get("generatedSummary.topLine")
        synopsis = resolved.get("generatedSummary.synopsis")
        nested = resolved.get("generatedSummary")
        if isinstance(nested, dict):
            if top_line is None:
                top_line = nested.get("topLine") or nested.get("generatedSummary.topLine")
            if synopsis is None:
                synopsis = nested.get("synopsis") or nested.get("generatedSummary.synopsis")
        root = resolved.get("root")
        if isinstance(root, dict):
            if top_line is None:
                top_line = root.get("topLine") or root.get("generatedSummary.topLine")
            if synopsis is None:
                synopsis = root.get("synopsis") or root.get("generatedSummary.synopsis")
    return {
        "topLine": _summary_text(top_line),
        "synopsis": _summary_text(synopsis),
    }


def decode_generated_summary(blob: bytes | bytearray | Mapping[str, Any] | None) -> dict[str, Any]:
    """Decode generated_summaries.summary via plistlib + UID walk."""
    empty = {"topLine": None, "synopsis": None}
    if blob is None:
        return empty
    if isinstance(blob, Mapping):
        plist: Any = blob
    else:
        try:
            plist = plistlib.loads(bytes(blob))
        except Exception:
            return empty
    if not isinstance(plist, Mapping):
        return empty
    if "$objects" in plist or "$top" in plist:
        return _pick_summary_fields(walk_keyed_archiver(plist))
    return _pick_summary_fields(plist)


def follow_up_window(start: Any, end: Any) -> dict[str, Any] | None:
    """follow_up_start_date / follow_up_end_date. None when both are unset."""
    if start in (None, 0, "", False) and end in (None, 0, "", False):
        return None
    return {"start": epoch_to_iso(start), "end": epoch_to_iso(end)}


def normalize_message_hash(value: Any) -> int | str | None:
    """remindMe.plist keys are messages.message_id hashes (K3)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit() or (text[0] in "+-" and text[1:].isdigit()):
            return int(text)
        return text
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _hash_keys(value: Any) -> set[Any]:
    normalized = normalize_message_hash(value)
    keys: set[Any] = {value}
    if normalized is not None:
        keys.add(normalized)
        keys.add(str(normalized))
        if isinstance(normalized, int):
            keys.add(normalized)
    if isinstance(value, str) and value.isdigit():
        keys.add(int(value))
    return keys


def join_remind_me(
    remind_me: Mapping[str, Any] | None,
    messages_by_hash: Mapping[Any, Any] | None,
) -> list[dict[str, Any]]:
    """Join remindMe.plist keys to messages.message_id (K3)."""
    if not remind_me:
        return []
    from .plists import unwrap_ubiquitous

    mapping = unwrap_ubiquitous(remind_me)
    index: dict[Any, Any] = {}
    for key, row in (messages_by_hash or {}).items():
        for alias in _hash_keys(key):
            index[alias] = row
        if isinstance(row, Mapping):
            for field in ("message_id", "messageIdHash", "messageId"):
                if field in row:
                    for alias in _hash_keys(row[field]):
                        index[alias] = row

    items: list[dict[str, Any]] = []
    for key, raw in mapping.items():
        value = raw if isinstance(raw, Mapping) else {}
        hash_value = normalize_message_hash(key)
        message = None
        for alias in _hash_keys(key) | _hash_keys(hash_value):
            if alias in index:
                message = index[alias]
                break
        row: dict[str, Any] = {
            "messageIdHash": hash_value,
            "date": epoch_to_iso(value.get("date")),
            "displayDate": epoch_to_iso(value.get("display-date", value.get("display_date"))),
            "messageId": value.get("message-id", value.get("message_id")),
            "id": None,
            "source": "remindMe",
        }
        if isinstance(message, Mapping):
            row["id"] = message.get("id", message.get("ROWID"))
            row["message"] = dict(message)
        elif message is not None:
            row["message"] = message
        items.append(row)
    return items


def send_later_sql_predicate(*, mailbox_ids: list[Any] | None = None) -> tuple[str, list[Any]]:
    parts = [
        "(message_global_data.send_later_date IS NOT NULL AND message_global_data.send_later_date != 0)"
    ]
    params: list[Any] = []
    if mailbox_ids:
        marks = ", ".join("?" * len(mailbox_ids))
        parts.append(f"messages.mailbox IN ({marks})")
        params.extend(mailbox_ids)
    else:
        parts.append("mailboxes.url LIKE '%SendLater%'")
    return "(" + " OR ".join(parts) + ")", params


def follow_up_sql_predicate() -> str:
    return (
        "("
        "(message_global_data.follow_up_start_date IS NOT NULL AND message_global_data.follow_up_start_date != 0) "
        "OR (message_global_data.follow_up_end_date IS NOT NULL AND message_global_data.follow_up_end_date != 0)"
        ")"
    )


def urgent_sql_predicate() -> str:
    return "messages.is_urgent = 1"


def high_impact_sql_predicate() -> str:
    return "message_global_data.model_high_impact = 1"


def remind_me_hash_sql(hashes: Iterable[Any]) -> tuple[str, list[Any]]:
    values = [normalize_message_hash(item) for item in hashes]
    values = [item for item in values if item is not None]
    if not values:
        return "0", []
    marks = ", ".join("?" * len(values))
    return f"messages.message_id IN ({marks})", values


def read_later_sql_predicate() -> str:
    return "(message_global_data.read_later_date IS NOT NULL AND message_global_data.read_later_date != 0)"
