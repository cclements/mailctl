"""Argv helpers shared by hosted command handlers."""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
from typing import Any

from ..capability_policy import HOSTED_SUMMARIES
from .errors import UsageError

# Flags the top-level `mailctl` parser owns. They may appear anywhere on the
# line, including before the command verb, and no hosted command takes them.
GLOBAL_FLAGS = frozenset({"--no-color"})


# The largest number SQLite binds. A count past it would fail mid-query.
INT_MAX = 2**63 - 1


def positive_int(name: str, *, minimum: int = 0):
    """argparse `type` for a count of at least `minimum` that SQLite can bind."""

    def convert(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"invalid int value: {text[:40]!r}") from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f"{name} must be {minimum} or more, got {value}")
        if value > INT_MAX:
            raise argparse.ArgumentTypeError(f"{name} is out of range")
        return value

    return convert


def command_parser(command: str) -> argparse.ArgumentParser:
    """The parser every read starts from: its name, its one-line summary, and --json."""
    parser = argparse.ArgumentParser(prog=f"mailctl {command}", description=HOSTED_SUMMARIES[command] + ".")
    parser.add_argument("--json", action="store_true", help="Print JSON")
    return parser


def message_parser(
    command: str, id_help: str = "Message id from any list, mid:<Message-ID>, or gid:<id>"
) -> argparse.ArgumentParser:
    """A read of one message."""
    parser = command_parser(command)
    parser.add_argument("id", help=id_help)
    return parser


def common_list_parser(command: str) -> argparse.ArgumentParser:
    """A read that lists messages."""
    parser = command_parser(command)
    parser.add_argument("--account", help="Only this account: its name, id, or address")
    parser.add_argument("--mailbox", help="Only this mailbox: a role (inbox, sent, archive, ...), name, URL, or id")
    parser.add_argument("--all-mailboxes", action="store_true", help="Look in every mailbox, not only the inboxes")
    parser.add_argument("--unread", action="store_true", help="Unread messages only")
    # remind-me refuses --threads (each item is one message), so its help leaves it out.
    parser.add_argument("--threads", action="store_true",
                        help=argparse.SUPPRESS if command == "remind-me" else "One row per conversation")
    parser.add_argument("--since", metavar="DATE", help="Received on or after this day (2026-09-01) or time (ISO 8601)")
    parser.add_argument("--limit", type=positive_int("--limit"), default=50, metavar="N", help="Rows to return (default 50, at most 500)")
    parser.add_argument("--offset", type=positive_int("--offset"), default=0, metavar="N", help="Skip this many rows, to page through a list")
    parser.add_argument("--sort", choices=("received", "sent", "display"), default="received",
                        help="Newest first by date received (default), date sent, or the date Mail displays")
    parser.add_argument("--fields", choices=("minimal", "standard", "full"), default="standard",
                        help="How much of each message to return (default standard)")
    # Only `inbox` filters by category, so only `inbox` takes the flag;
    # anywhere else it is a usage error rather than a filter that does nothing.
    if command == "inbox":
        parser.add_argument("--category", choices=(
            "primary", "transactions", "updates", "promotions", "uncategorized", "all"
        ), help="Only this Mail category")
    return parser


def strip_argv(argv: list[str]) -> list[str]:
    """Drop the global flags and the command verb, keep the command's own args.

    The verb is the first item that is not a flag. It can be preceded by global
    flags, because `mailctl --json inbox` is as valid as `mailctl inbox --json`,
    and the MCP server always writes the first form.
    """
    rest: list[str] = []
    verb_seen = False
    for item in argv:
        if item in GLOBAL_FLAGS:
            continue
        if not verb_seen and not item.startswith("-"):
            verb_seen = True
            continue
        rest.append(item)
    return rest


def _usage_message(prog: str, captured: str) -> str:
    """Turn argparse's own output into one sentence for the JSON error."""
    for line in reversed(captured.strip().splitlines()):
        marker = ": error: "
        if marker in line:
            return f"{prog}: {line.split(marker, 1)[1].strip()}"
    return f"{prog}: invalid arguments"


def parse_known(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """Parse a hosted command's argv, raising UsageError instead of exiting.

    argparse prints its own usage text and calls sys.exit on a bad argument.
    That breaks the one-JSON-object-on-stderr contract, so the output is
    captured here and turned into a UsageError the caller renders as JSON.
    """
    rest = strip_argv(argv)
    captured = io.StringIO()
    try:
        with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(captured):
            return parser.parse_args(rest)
    except SystemExit as exc:
        if exc.code == 0:  # --help: argparse wrote the help text into the buffer.
            sys.stdout.write(captured.getvalue())
            raise
        raise UsageError(_usage_message(parser.prog, captured.getvalue())) from exc


def list_envelope(
    *,
    items: list[Any],
    key: str,
    offset: int,
    limit: int,
    scope: dict[str, Any],
    meta: dict[str, Any],
    status: str = "ok",
    warnings: list[str] | None = None,
    count: int | None = None,
) -> dict[str, Any]:
    page = len(items)
    total = page if count is None else int(count)
    meta_out = dict(meta)
    meta_out["returned"] = page
    payload: dict[str, Any] = {
        "status": status,
        "count": total,
        "offset": offset,
        "limit": limit,
        "scope": scope,
        key: items,
        "meta": meta_out,
    }
    if warnings:
        payload["warnings"] = warnings
    return payload
