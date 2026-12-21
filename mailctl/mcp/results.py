"""Tool result envelopes."""

from __future__ import annotations

import json
from typing import Any

from ..jsonutil import RESULT_BYTE_LIMIT, STDERR_BYTE_LIMIT, clip, dumps, parse_json, wrap_list


# The keys a list result keeps its rows under.
_ROW_KEYS = ("messages", "threads", "reminders", "businesses", "senders", "mailboxes", "items")


def _compact(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _fit_rows(payload: Any, limit: int) -> dict[str, Any] | None:
    """A list too large for one reply, cut to the rows that fit.

    A JSON string cut off mid-row is no use to a model. A shorter page that
    says how many rows it left out, and where to resume, is. Only a list that
    pages carries an integer `offset`, and only that list gets `nextOffset`:
    a thread or the mailboxes takes no offset, so it says what it left out
    and nothing more.
    """
    if not isinstance(payload, dict):
        return None
    key = next((name for name in _ROW_KEYS if isinstance(payload.get(name), list) and payload[name]), None)
    if key is None:
        return None
    rows = payload[key]
    offset = payload.get("offset")
    pages = isinstance(offset, int) and not isinstance(offset, bool)
    fitted = {**payload, key: [], "omitted": len(rows)}
    if pages:
        fitted["nextOffset"] = 10**9  # room for the real number
    latest = payload.get("latest")
    if isinstance(latest, dict) and "body" in latest and isinstance(rows[0], dict) and latest.get("id") == rows[0].get("id"):
        # A thread repeats its first message as `latest`. That message is
        # always kept, so the copy of its body goes before any message does.
        fitted["latest"] = {name: value for name, value in latest.items() if name != "body"}
    if isinstance(fitted.get("meta"), dict):
        fitted["meta"] = {**fitted["meta"], "returned": len(rows)}
    size = len(_compact(fitted))
    keep = 0
    for row in rows:
        size += len(_compact(row)) + 1
        if size > limit:
            break
        keep += 1
    if keep == 0:
        return None
    fitted[key] = rows[:keep]
    fitted["omitted"] = len(rows) - keep
    if pages:
        fitted["nextOffset"] = offset + keep
    if isinstance(fitted.get("meta"), dict):
        fitted["meta"]["returned"] = keep
    return fitted


# What a write's answer says about one message, and never loses. `expected` and
# `found` are what an `expectation_failed` row says in place of an outcome;
# `cause` is why an outcome is unknown.
_OUTCOME_KEYS = ("id", "changed", "verified", "code", "cause", "expected", "found")
_CUT = "…"


def _cut(value: Any, length: int) -> Any:
    """A string no longer than `length` characters; any other value unchanged."""
    if isinstance(value, str) and len(value) > length:
        return value[: length - 1] + _CUT
    return value


def _few_warnings(payload: dict[str, Any], out: dict[str, Any]) -> None:
    """Keep the first warnings, cut short: they say why a write is partial."""
    warnings = payload.get("warnings")
    if isinstance(warnings, list) and warnings:
        out["warnings"] = [_cut(item, 200) for item in warnings[:5]]
        if len(warnings) > 5:
            out["warningsOmitted"] = len(warnings) - 5


def _rows_of(payload: dict[str, Any], change: Any) -> dict[str, Any]:
    """`payload` with `change` applied to every row of a write's answer.

    The rows are `results` in an answer and `details.results` in an error.
    """
    out = dict(payload)
    if isinstance(out.get("results"), list):
        out["results"] = [change(row) if isinstance(row, dict) else row for row in out["results"]]
    details = out.get("details")
    if isinstance(details, dict) and isinstance(details.get("results"), list):
        rows = [change(row) if isinstance(row, dict) else row for row in details["results"]]
        out["details"] = {**details, "results": rows}
    return out


def _less_text(payload: dict[str, Any]) -> dict[str, Any]:
    """Subjects and explanations cut short. Every field is still there."""
    out = _rows_of(payload, lambda row: {key: _cut(value, 80) if key in {"subject", "message"} else value
                                         for key, value in row.items()})
    if isinstance(out.get("warnings"), list):
        out["warnings"] = [_cut(item, 200) for item in out["warnings"]]
    return out


def _named_rows(payload: dict[str, Any]) -> dict[str, Any]:
    """Each row down to its outcome and the Message-ID or reference that names it."""
    keep = (*_OUTCOME_KEYS, "messageId", "reference")
    out = _rows_of(payload, lambda row: {key: _cut(row[key], 200) for key in keep if key in row})
    out.pop("warnings", None)
    _few_warnings(payload, out)
    return out


def _outcomes_only(payload: dict[str, Any]) -> dict[str, Any]:
    """The least a write's answer can say: each row's outcome, and the answer's own plain values.

    Lists and objects other than the rows are left out, such as the
    recipients and attachments of a draft. The first few warnings stay, cut
    short, and so does a saved template's name. Every row is kept, in its place:
    the rows are in request order, and with `messageId` gone their position
    is what says which message each is. So this is the smallest form, not a
    form of a promised size. It can still be over the limit, and it is
    returned all the same (`fit_write`).
    """

    def plain(mapping: dict[str, Any]) -> dict[str, Any]:
        return {
            key: _cut(value, 300)
            for key, value in mapping.items()
            if value is None or isinstance(value, (str, int, float, bool))
        }

    def outcome(row: dict[str, Any]) -> dict[str, Any]:
        return {key: _cut(row[key], 64) for key in _OUTCOME_KEYS if key in row}

    out = plain(payload)
    _few_warnings(payload, out)
    if isinstance(payload.get("template"), dict) and isinstance(payload["template"].get("name"), str):
        out["template"] = {"name": payload["template"]["name"]}
    if isinstance(payload.get("results"), list):
        out["results"] = [outcome(row) for row in payload["results"] if isinstance(row, dict)]
    if isinstance(payload.get("source"), dict):
        # Which message a draft answers is its outcome too.
        out["source"] = plain(payload["source"])
    details = payload.get("details")
    if isinstance(details, dict):
        kept = plain(details)
        if isinstance(details.get("results"), list):
            kept["results"] = [outcome(row) for row in details["results"] if isinstance(row, dict)]
        if isinstance(details.get("matches"), list):
            # The rows of an ambiguous reference. The refusal stands without
            # them, and `info --all` lists them again.
            rows = [row for row in details["matches"] if isinstance(row, dict)]
            kept["matches"] = [{key: row[key] for key in ("id", "gid") if key in row} for row in rows[:200]]
            if len(rows) > 200:
                kept["matchesOmitted"] = len(rows) - 200
        out["details"] = kept
    return out


def fit_write(payload: dict[str, Any], limit: int) -> dict[str, Any]:
    """A write's answer, or its error, shortened toward `limit` bytes.

    A read too large for a reply can be asked for again in smaller pieces. A
    write cannot: repeating it to recover the answer would make the change a
    second time. So its answer is never cut off as text. Text goes first:
    subjects and explanations are cut short, then dropped, then the rows are
    reduced to `id`, `changed`, `verified`, `code` and `cause`. The answer says
    `shortened: true`, and every message keeps a row, in request order.

    `limit` is a target. The last form is returned even if it is over it:
    every message's outcome matters more than the limit does.
    """
    fitted = payload
    for shorten in (_less_text, _named_rows, _outcomes_only):
        fitted = {**shorten(payload), "shortened": True}
        if len(_compact(fitted)) <= limit:
            break
    return fitted


def envelope(
    *,
    tool: str,
    exit_code: int,
    stdout: str,
    stderr: str,
    duration_seconds: float,
    limit: int | None = None,
    write: bool = False,
) -> dict[str, Any]:
    """The result of one tool call.

    `write` is true for a tool that asks for a change. Its answer and its
    error are shortened as JSON (`fit_write`) instead of being cut off.
    """
    limit = limit or RESULT_BYTE_LIMIT
    result: Any = {}
    text = ""
    truncated = False
    parsed = parse_json(stdout)
    if parsed is not None:
        parsed = wrap_list(parsed)
        encoded = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) <= limit:
            result = parsed
        elif write and isinstance(parsed, dict):
            result, truncated = fit_write(parsed, limit), True
        elif (fitted := _fit_rows(parsed, limit)) is not None:
            result, truncated = fitted, True
        else:
            text, truncated = clip(stdout, limit)
    else:
        text, truncated = clip(stdout, limit)
    failure = parse_json(stderr) if write and len(stderr.encode("utf-8")) > STDERR_BYTE_LIMIT else None
    if isinstance(failure, dict):
        # A write's error is one JSON object, and it stays one.
        stderr = dumps(fit_write(failure, STDERR_BYTE_LIMIT), pretty=False) + "\n"
        stderr_truncated = True
    else:
        stderr, stderr_truncated = clip(stderr, STDERR_BYTE_LIMIT)
    return {
        "tool": tool,
        "exitCode": int(exit_code),
        "succeeded": exit_code == 0,
        "result": result,
        "stdout": text,
        "stderr": stderr,
        "durationSeconds": round(duration_seconds, 6),
        "truncated": truncated or stderr_truncated,
    }


def text_content(structured: dict[str, Any]) -> str:
    return json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
