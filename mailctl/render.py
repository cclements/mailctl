"""Human list rendering. Glyphs never appear in JSON."""

from __future__ import annotations

import re
import shutil
from datetime import datetime
from typing import Any

from .jsonutil import dumps

# Control characters a terminal acts on (C0 but newline and tab, DEL, C1) and
# the bidirectional overrides and isolates. Mail text is the sender's: an ESC
# sequence in a subject or body could move the cursor, retitle the window,
# write the clipboard (OSC 52) or show a link that opens somewhere else (OSC 8).
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_LINE_ENDS = re.compile(r"\r\n?")
REPLACEMENT = "\ufffd"


def clean(text: str) -> str:
    """Text safe to print to a terminal: unsafe characters become U+FFFD.

    A carriage return becomes a line break, so it cannot send the cursor back
    to write over the start of a line.
    """
    return _UNSAFE.sub(REPLACEMENT, _LINE_ENDS.sub("\n", text))


def _width() -> int:
    return min(shutil.get_terminal_size((80, 24)).columns, 120)


def _clip(text: str, width: int) -> str:
    if width <= 1:
        return text[:width]
    if len(text) <= width:
        return text
    return text[: width - 1] + "…"


def _from_label(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or value.get("address") or "")
    return str(value or "")


def _when(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        stamp = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return iso[:16]
    now = datetime.now().astimezone()
    if stamp.date() == now.date():
        return stamp.strftime("%H:%M")
    if stamp.year == now.year:
        return stamp.strftime("%b %d")
    return stamp.strftime("%Y-%m-%d")


def _marks(row: dict[str, Any]) -> str:
    marks: list[str] = []
    if row.get("unread"):
        marks.append("●")
    if row.get("flagged"):
        marks.append("⚑")
    if row.get("timeSensitive"):
        marks.append("⏱")
    category = row.get("category") or {}
    if row.get("highImpact") or (isinstance(category, dict) and category.get("highImpact")):
        marks.append("✦")
    if row.get("attachmentCount"):
        marks.append("⌁")
    return "".join(marks)


def _category_label(row: dict[str, Any]) -> str:
    category = row.get("category")
    if isinstance(category, dict):
        name = category.get("type")
        if name:
            return str(name)
        if category.get("state") == "uncategorized":
            return "uncat"
    return ""


def render_messages(payload: dict[str, Any]) -> str:
    rows = payload.get("messages") or payload.get("threads") or []
    lines: list[str] = []
    width = _width()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "messages" in row and "conversationId" in row:
            latest = row.get("latest") or (row.get("messages") or [None])[0] or row
            ident = f"c{row.get('conversationId')}"
            subject = latest.get("subject") or ""
            sender = _from_label(latest.get("from"))
            when = _when(latest.get("dateReceived"))
            marks = _marks(latest)
            cat = _category_label(latest)
        else:
            ident = str(row.get("id") or "")
            subject = row.get("subject") or ""
            sender = _from_label(row.get("from"))
            when = _when(row.get("dateReceived"))
            marks = _marks(row)
            cat = _category_label(row)
        sender_width = max(12, min(28, width - 55))
        prefix = f"{ident:>7}  {when:<8}  {marks:<4} {cat:<12} {_clip(sender, sender_width):<{sender_width}}  "
        if len(prefix) + 16 > width:
            prefix = f"{ident:>7}  {when:<8}  {marks:<4} {_clip(sender, 12):<12}  "
        if len(prefix) + 16 > width:
            prefix = f"{ident} {marks}  "
        prefix = _clip(prefix, max(0, width - 1))
        remain = width - len(prefix)
        lines.append(prefix + _clip(str(subject), remain))
    # `count` is the matching total; a page can hold fewer rows.
    shown = len(lines)
    total = payload.get("count")
    if isinstance(total, int) and total > shown:
        lines.append(f"{shown:,} of {total:,} shown")
    else:
        lines.append(f"{shown:,} shown")
    if (payload.get("meta") or {}).get("bodyTruncated"):
        lines.append("Only the text of the newest messages was searched, up to --body-limit (at most 500). "
                     "Add filters such as from: or older-than: to reach the rest.")
    return "\n".join(lines + _missing_mail(payload))


def _missing_mail(payload: dict[str, Any]) -> list[str]:
    """A line for each warning that mail is missing from the result, or was found slowly."""
    lines = []
    for warning in payload.get("warnings") or []:
        kind, _, name = str(warning).partition(":")
        if kind == "inbox_unknown":
            lines.append(f"Not included: {name}. MailCTL does not know which mailbox is its inbox. "
                         "Find it with `mailctl mailboxes`, then list it with `mailctl mailbox NAME`.")
        elif kind == "mailbox_unmatched":
            lines.append(f"No mailbox matches {name}. `mailctl mailboxes` lists them.")
        elif kind == "body_index_incomplete":
            lines.append(f"The body index is incomplete ({name} messages so far), so search read message "
                         "bodies instead. Run `mailctl index update` to finish it.")
    return lines


def render_stats(payload: dict[str, Any]) -> str:
    """`stats` keeps a summary object under "messages", not a list of rows."""
    totals = payload.get("messages") or {}
    lines = [
        f"{label:<16} {totals.get(key, 0):>9}"
        for label, key in (
            ("total", "total"),
            ("unread", "unread"),
            ("flagged", "flagged"),
            ("deleted", "deleted"),
        )
    ]
    accounts = [row for row in (payload.get("accounts") or []) if isinstance(row, dict)]
    if accounts:
        lines.append("")
        for row in accounts:
            lines.append(f"{_clip(str(row.get('name') or ''), 16):<16} {row.get('messages', 0):>9}")
    return "\n".join(lines)


def render_payload(payload: dict[str, Any]) -> str:
    """A result laid out for a person, with every character a terminal would act on replaced."""
    return clean(_render_payload(payload))


def _render_payload(payload: dict[str, Any]) -> str:
    rows = payload.get("messages")
    if isinstance(rows, list) and any(isinstance(row, dict) and "body" in row for row in rows):
        return "\n\n".join(render_message(row) for row in rows)  # `thread --bodies`
    if isinstance(payload.get("messages"), list) or isinstance(payload.get("threads"), list):
        return render_messages(payload)
    if isinstance(payload.get("messages"), dict) and isinstance(payload.get("accounts"), list):
        return render_stats(payload)
    if "categories" in payload and isinstance(payload.get("categories"), list):
        lines = []
        for item in payload["categories"]:
            lines.append(
                f"{item.get('type') or item.get('code'):<14} {item.get('count'):>6}  "
                f"high-impact {item.get('highImpact') or 0}"
            )
        if payload.get("uncategorized") is not None:
            lines.append(f"{'uncategorized':<14} {payload.get('uncategorized'):>6}")
        return "\n".join(lines + _missing_mail(payload)) or dumps(payload)
    if payload.get("id") is not None and "body" in payload:
        return render_message(payload)
    # `show`, `body` and `headers` of a message that is not on this Mac. `info`
    # (which carries `server`) and `body --part` (which carries `part`)
    # say not_downloaded about something else, and keep their JSON.
    if (
        payload.get("id") is not None
        and payload.get("bodyAvailability") == "not_downloaded"
        and "server" not in payload
        and "part" not in payload
    ):
        return render_message(payload)
    return dumps(payload)


def _address(value: Any) -> str:
    if not isinstance(value, dict):
        return str(value or "")
    name, address = value.get("name"), value.get("address")
    return f"{name} <{address}>" if name and address else str(name or address or "")


def render_message(payload: dict[str, Any]) -> str:
    """`show` and `body` for a person: a header when the payload has one, then the text.

    `show` carries the subject, sender, recipients and date; `body` carries
    only the text, so it prints the text alone.
    """
    lines: list[str] = []
    if "subject" in payload or "from" in payload:
        lines.append(f"#{payload.get('id')}  {payload.get('subject') or ''}".rstrip())
        if payload.get("from"):
            lines.append(f"From: {_address(payload.get('from'))}")
        to = [_address(row) for row in payload.get("recipients") or []
              if isinstance(row, dict) and (row.get("type") or {}).get("name") == "to"]
        if to:
            lines.append(f"To: {', '.join(to)}")
        when = payload.get("dateReceived") or payload.get("displayDate")
        if when:
            try:
                stamp = datetime.fromisoformat(str(when).replace("Z", "+00:00")).astimezone()
                lines.append(f"Date: {stamp.strftime('%Y-%m-%d %H:%M')}")
            except ValueError:
                lines.append(f"Date: {when}")
        lines.append("")
    if "body" in payload:
        body = str(payload.get("body") or "")
        lines.append(body)
        if payload.get("truncated"):
            lines.append(f"\n[Cut at {len(body):,} characters. --max-chars N shows more.]")
    else:
        lines.append("Mail has not downloaded this message. Open it in Mail to fetch it.")
    return "\n".join(lines)
