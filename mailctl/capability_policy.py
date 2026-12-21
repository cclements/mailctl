"""Which commands exist, where each runs, and the one line that describes it.

docs/commands.md is the reference for what each command does.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from typing import Any


CAPABILITY_HOST_MODE_ENV = "MAILCTL_CAPABILITY_HOST"
CAPABILITY_HOST_ACTIVE_ENV = "MAILCTL_CAPABILITY_HOST_ACTIVE"
SKIP_ONBOARD_ENV = "MAILCTL_SKIP_ONBOARD"
CAPABILITY_HOST_MODES = frozenset({"auto", "force", "direct"})

# One line per command. `mailctl --help` lists them and each command's own
# `--help` opens with its line, so the two cannot drift apart.
LOCAL_SUMMARIES = {
    "onboard": "Guided setup: permissions, a test read, and your AI apps",
    "doctor": "Check the installation, permissions, and access to Mail",
    "permissions": "Check or request macOS permissions, or restart the host",
    "capabilities": "Report what MailCTL can read and change right now",
    "mcp": "Connect AI apps, or run the MCP server",
    "template": "Manage draft templates",
    "open": "Open a message in Mail",
    "completion": "Print a shell completion script",
    "version": "Print the version",
    "help": "Show this help, or one command's",
    "splash": "Show the MailCTL banner",
}
LOCAL_COMMANDS = frozenset(LOCAL_SUMMARIES)

# Reads. Each runs in the engine the Capability Host starts.
HOSTED_SUMMARIES = {
    "inbox": "Every account's inbox, newest first",
    "primary": "Primary, plus anything time-sensitive",
    "transactions": "Mail's Transactions category",
    "updates": "Mail's Updates category",
    "promotions": "Mail's Promotions category",
    "uncategorized": "Inbox messages Mail has not categorized",
    "categories": "Message counts per category",
    "accounts": "Mail accounts and their addresses",
    "mailboxes": "Every mailbox, with its role and counts",
    "mailbox": "Messages in one mailbox",
    "smart-mailboxes": "Smart mailbox definitions",
    "vips": "VIP senders",
    "flags": "Mail's flags, with the unread count for each",
    "rules": "Mail rules, and whether each is on",
    "signatures": "Signatures",
    "search": "Search by sender, subject, date, flags, and more",
    "recent": "Newest messages in every mailbox",
    "unread": "Unread messages",
    "flagged": "Flagged messages",
    "urgent": "Messages Mail marked time-sensitive",
    "high-impact": "Messages Mail marked high-impact",
    "follow-up": "Mail's Follow Up suggestions",
    "remind-me": "Messages set to Remind Me",
    "send-later": "Messages scheduled with Send Later",
    "drafts": "Drafts",
    "show": "Read one message",
    "info": "Everything MailCTL knows about one message",
    "thread": "The conversation a message belongs to",
    "body": "One message's text only",
    "headers": "One message's headers",
    "attachments": "List, save, or fetch a message's attachments",
    "links": "Links in a message",
    "events": "Calendar invitations in a message",
    "unsubscribe-info": "How a message says to unsubscribe",
    "summaries": "Apple Intelligence summaries",
    "businesses": "Businesses and brands Mail recognizes",
    "senders": "Mail's records of senders",
    "stats": "Counts for the whole mail store",
    "schema": "What this version of Mail's database supports",
    "index": "Optional index that speeds up `search --body`",
}
HOSTED_READ_COMMANDS = frozenset(HOSTED_SUMMARIES)

# Built, and run in the client. Each one reads what it needs out of the
# Envelope Index through the host, then asks Apple Mail to make the change over
# an Apple Event sent by the Capability Host. Neither half belongs in the
# engine, so the engine never sees these and `run` refuses them.
#
# The three draft verbs save a draft and stop. `reply` and `forward` below stay
# refused: they are the names of sending, and nothing in MailCTL sends.
WRITE_SUMMARIES = {
    "archive": "Move messages to their account's archive mailbox",
    "move": "Move messages to a mailbox you name",
    "flag": "Flag messages",
    "unflag": "Clear the flag on messages",
    "mark-read": "Mark messages read",
    "mark-unread": "Mark messages unread",
    "draft-create": "Save a new message as a draft. Never sends",
    "reply-draft": "Save a reply as a draft. Never sends",
    "forward-draft": "Save a forward as a draft. Never sends",
    "mailbox-create": "Create a mailbox in an account",
    "rule-enable": "Turn a Mail rule on",
    "rule-disable": "Turn a Mail rule off",
}
CLIENT_WRITE_VERBS = frozenset(WRITE_SUMMARIES)

# The writes that act on a message the caller names. Each one refuses a
# `mid:` or `gid:` reference that names more than one row, and takes `--expect`,
# which holds it to the row the caller checked (mailctl/writes.py). The other
# four writes name no message. A program reads this list, in `capabilities`,
# to decide whether a write can be held to one message.
MESSAGE_WRITE_VERBS = (
    "archive",
    "move",
    "flag",
    "unflag",
    "mark-read",
    "mark-unread",
    "reply-draft",
    "forward-draft",
)
# What an expectation may name: `id` is the row (messages.ROWID), `gid` the
# row's globalMessageId.
EXPECT_KEYS = ("id", "gid")
# The writes whose answer says, under `source`, which row they were built from.
# One answer cannot: the replay of a request id that an older build recorded,
# which says `source.identity: "unknown"` (mailctl/drafts.py).
SOURCE_VERBS = ("reply-draft", "forward-draft")
# The version of the read engine's contract these checks need (see
# ENGINE_CONTRACT in mailctl/engine/commands_reads.py).
ENGINE_IDENTITY_VERSION = 1

# Unimplemented actions. Some need private Mail APIs; destructive changes
# require a separate design and approval. The client answers these itself.
RESERVED_WRITE_VERBS = frozenset(
    {
        "trash",
        "junk",
        "not-junk",
        "remind",
        "unremind",
        "unsubscribe",
        "categorize-sender",
    }
)

REFUSED_VERBS = frozenset(
    {
        "send",
        "reply",
        "forward",
        "delete",
        "compose",
        "osascript",
    }
)

MCP_RUN_ALLOWLIST = HOSTED_READ_COMMANDS | frozenset({"doctor", "capabilities", "schema"})

# `mailctl_run` stays a reader. Every write has its own MCP tool with named
# arguments, so a change is never something an agent stumbles into by passing a
# different string to one general-purpose tool.
MCP_RUN_DENIED = (
    frozenset({"mcp", "onboard", "permissions", "help", "splash", "completion", "open"})
    | CLIENT_WRITE_VERBS
    | RESERVED_WRITE_VERBS
    | REFUSED_VERBS
)

_REQUEST_SCHEMAS = {
    "ping": frozenset({"protocolVersion", "operation"}),
    "status": frozenset({"protocolVersion", "operation"}),
    "permissionStatus": frozenset({"protocolVersion", "operation"}),
    "openFullDiskAccess": frozenset({"protocolVersion", "operation"}),
    "run": frozenset({"protocolVersion", "operation", "argv", "deadlineEpoch"}),
    "automationStatus": frozenset({"protocolVersion", "operation", "ask"}),
    "mailEvent": frozenset(
        {
            "protocolVersion",
            "operation",
            "verb",
            "targets",
            "destination",
            "draft",
            "mailbox",
            "rule",
            "deadlineEpoch",
            "outcomes",
        }
    ),
}


class CapabilityPolicyError(ValueError):
    """The requested command is outside the fixed host policy."""


def command_scope_payload() -> dict[str, list[str]]:
    return {
        "local": sorted(LOCAL_COMMANDS),
        "hosted": sorted(HOSTED_READ_COMMANDS),
        "writes": sorted(CLIENT_WRITE_VERBS),
        "reservedWrites": sorted(RESERVED_WRITE_VERBS),
        "refused": sorted(REFUSED_VERBS),
    }


def command_scope(command: str | None) -> str:
    if command in CLIENT_WRITE_VERBS:
        return "write"
    if command in HOSTED_READ_COMMANDS:
        return "hosted"
    if command in RESERVED_WRITE_VERBS:
        return "reserved"
    if command in LOCAL_COMMANDS:
        return "local"
    if command in REFUSED_VERBS:
        raise CapabilityPolicyError(f"read_only:{command}")
    raise CapabilityPolicyError(f"unknown command: {command}. Run `mailctl --help` for the list.")


def capability_host_mode(environ: dict[str, str] | None = None) -> str:
    environment = os.environ if environ is None else environ
    if environment.get(CAPABILITY_HOST_ACTIVE_ENV) == "1":
        return "direct"
    raw = environment.get(CAPABILITY_HOST_MODE_ENV, "auto").strip().lower()
    mode = raw or "auto"
    if mode not in CAPABILITY_HOST_MODES:
        choices = ", ".join(sorted(CAPABILITY_HOST_MODES))
        raise CapabilityPolicyError(
            f"invalid {CAPABILITY_HOST_MODE_ENV} value {raw!r}; expected {choices}"
        )
    return mode


def request_schema(operation: str) -> frozenset[str]:
    try:
        return _REQUEST_SCHEMAS[operation]
    except KeyError as exc:
        raise CapabilityPolicyError(f"unknown broker operation: {operation!r}") from exc


def validate_hosted_argv(argv: Iterable[str]) -> list[str]:
    values = list(argv)
    if not values or len(values) > 128:
        raise CapabilityPolicyError("hosted argv must contain between 1 and 128 arguments")
    if any(not isinstance(value, str) or "\x00" in value for value in values):
        raise CapabilityPolicyError("hosted argv contains a non-string or NUL byte")
    if sum(len(value.encode("utf-8")) for value in values) > 48 * 1024:
        raise CapabilityPolicyError("hosted argv exceeds 48 KiB")
    command = next((item for item in values if not item.startswith("-")), None)
    if command is None:
        raise CapabilityPolicyError("hosted argv is missing a command")
    if command in REFUSED_VERBS:
        raise CapabilityPolicyError(f"read_only:{command}")
    if command not in HOSTED_READ_COMMANDS:
        raise CapabilityPolicyError(f"command {command!r} must run in the client")
    return values


def first_command(argv: Iterable[str]) -> str | None:
    for item in argv:
        if not item.startswith("-"):
            return item
    return None


def _names_save(item: str) -> bool:
    """Whether the engine's argparse would read `item` as `--save`.

    argparse takes any unique prefix of a long option, with or without
    `=value`. `attachments` is the only read with `--save`, and no other
    option of it starts with `--s`, so `--s`, `--sa`, `--sav` and `--save`
    all mean `--save` there.
    """
    name = item.split("=", 1)[0]
    return len(name) >= 3 and "--save".startswith(name)


def validate_mcp_run_argv(argv: Iterable[str]) -> list[str]:
    """Hold `mailctl_run` to the reads, for every MCP caller.

    `attachments --save` is refused too: it writes files on this Mac, with the
    Capability Host's Full Disk Access, into a folder the caller names, and a
    model that has read a hostile email can be talked into naming one.
    `mailctl_attachment_fetch` returns an attachment's bytes instead.
    """
    values = [str(item) for item in argv]
    command = first_command(values)
    if command is None:
        raise CapabilityPolicyError("mailctl_run needs at least one command argument")
    if any(_names_save(item) for item in values):
        raise CapabilityPolicyError(
            "mailctl_run refuses `--save`: MCP callers do not write files on this Mac. "
            "Use mailctl_attachment_fetch to get an attachment's bytes."
        )
    if command == "index":
        rest = [item for item in values if not item.startswith("-") and item != "index"]
        action = rest[0] if rest else "status"
        if action in {"build", "update", "drop"}:
            raise CapabilityPolicyError("mailctl_run refuses `mailctl index build|update|drop`")
    if command in MCP_RUN_DENIED or command not in MCP_RUN_ALLOWLIST:
        raise CapabilityPolicyError(f"mailctl_run refuses `mailctl {command}`")
    return values


def identity_block() -> dict[str, Any]:
    """How a write is held to one message, as `capabilities` reports it.

    `version` is the version of this report's meaning, not of MailCTL. Every
    command listed really does what its list says; a caller may send those
    commands `--expect` and rely on `reference_ambiguous` and
    `expectation_failed` meaning that nothing changed.
    """
    return {
        "version": 1,
        "refuseAmbiguous": list(MESSAGE_WRITE_VERBS),
        "expect": list(MESSAGE_WRITE_VERBS),
        "expectKeys": list(EXPECT_KEYS),
        "source": list(SOURCE_VERBS),
    }


def writes_capability_block(
    *, automation: str | None = None, engine_identity: bool | None = None
) -> dict[str, Any]:
    """What MailCTL can change, and what still stands between it and doing so.

    `automation` is what macOS last said about letting MailCTL Capability Host
    control Mail: "authorized", "denied", "undetermined", "mailNotRunning", or
    None when nobody has asked. The verbs are built either way; the grant
    decides whether Mail will accept them.

    `engine_identity` is whether the read engine that will serve these writes
    counts the rows a reference names: True, False when it answered and does
    not (a host older than this client), or None when it could not be asked.
    `identity` is left out only on False. An engine that could not be asked
    serves no write either, and one that turns out to be old makes every
    `mid:` and `gid:` write fail with `protocol_mismatch` before anything
    changes, so the report never promises a check that will not be made.
    """
    available = automation == "authorized"
    block: dict[str, Any] = {
        "transport": "apple-events",
        "target": "com.apple.mail",
        "available": available,
        "automation": automation or "unknown",
        "verbs": {verb: True for verb in sorted(CLIENT_WRITE_VERBS)},
        "reserved": {verb: False for verb in sorted(RESERVED_WRITE_VERBS)},
        "refused": sorted(REFUSED_VERBS),
        # Gmail has labels, not folders, and Apple Mail's scripting interface
        # can add a label to a message but never take one away. So a move on
        # such an account would leave the message in two places, and MailCTL
        # refuses it. `mailctl accounts` reports `gmailLabelStores` per account.
        "limits": {"gmailLabelStores": ["archive", "move"]},
    }
    if engine_identity is not False:
        block["identity"] = identity_block()
    if not available and automation == "mailNotRunning":
        # macOS answers the Automation question only about an app that is
        # running, so with Mail closed the grant is unknown, and it is also
        # beside the point: every write is Mail doing the work.
        block["reason"] = "mail_not_running"
        block["fix"] = "Open Apple Mail. MailCTL does not open it for you. Reads work without it."
    elif not available:
        # Three different answers, and they are not the same thing. macOS said
        # no; macOS has no answer on record yet; or nobody has asked macOS.
        block["reason"] = {
            "denied": "automation_denied",
            "undetermined": "automation_not_granted",
        }.get(automation or "", "automation_unknown")
        block["fix"] = (
            "Run `mailctl permissions automation` and allow MailCTL Capability Host "
            "to control Mail. macOS asks once."
        )
    return block
