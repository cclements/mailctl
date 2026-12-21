"""The command sets are a contract: adding, moving or dropping a name must be deliberate."""

from __future__ import annotations

import pytest

from mailctl.capability_policy import (
    CLIENT_WRITE_VERBS,
    HOSTED_READ_COMMANDS,
    LOCAL_COMMANDS,
    MCP_RUN_ALLOWLIST,
    REFUSED_VERBS,
    RESERVED_WRITE_VERBS,
    CapabilityPolicyError,
    capability_host_mode,
    command_scope,
    validate_hosted_argv,
    validate_mcp_run_argv,
    writes_capability_block,
)

PLAN_LOCAL = {
    "splash",
    "help",
    "version",
    "doctor",
    "capabilities",
    "onboard",
    "permissions",
    "mcp",
    "completion",
    "open",
    "template",
}

PLAN_HOSTED_READ = {
    "inbox",
    "primary",
    "transactions",
    "updates",
    "promotions",
    "uncategorized",
    "categories",
    "accounts",
    "mailboxes",
    "mailbox",
    "smart-mailboxes",
    "vips",
    "flags",
    "rules",
    "signatures",
    "search",
    "recent",
    "unread",
    "flagged",
    "urgent",
    "high-impact",
    "follow-up",
    "remind-me",
    "send-later",
    "drafts",
    "show",
    "info",
    "thread",
    "body",
    "headers",
    "attachments",
    "links",
    "events",
    "unsubscribe-info",
    "summaries",
    "businesses",
    "senders",
    "stats",
    "schema",
    "index",
}

# The twelve changes Apple Mail makes for MailCTL, and below them the seven
# names reserved for changes it does not make.
PLAN_CLIENT_WRITES = {
    "mark-read",
    "mark-unread",
    "flag",
    "unflag",
    "move",
    "archive",
    "draft-create",
    "reply-draft",
    "forward-draft",
    "mailbox-create",
    "rule-enable",
    "rule-disable",
}

PLAN_RESERVED_WRITES = {
    "trash",
    "junk",
    "not-junk",
    "remind",
    "unremind",
    "unsubscribe",
    "categorize-sender",
}

PLAN_WRITES = PLAN_CLIENT_WRITES | PLAN_RESERVED_WRITES

PLAN_REFUSED = {"send", "reply", "forward", "delete", "compose"}


def test_local_hosted_write_sets_match_plan():
    assert LOCAL_COMMANDS == PLAN_LOCAL
    assert HOSTED_READ_COMMANDS == PLAN_HOSTED_READ
    assert CLIENT_WRITE_VERBS == PLAN_CLIENT_WRITES
    assert RESERVED_WRITE_VERBS == PLAN_RESERVED_WRITES
    assert CLIENT_WRITE_VERBS | RESERVED_WRITE_VERBS == PLAN_WRITES
    assert PLAN_REFUSED <= REFUSED_VERBS
    assert not LOCAL_COMMANDS & HOSTED_READ_COMMANDS
    assert not LOCAL_COMMANDS & PLAN_WRITES
    assert not HOSTED_READ_COMMANDS & PLAN_WRITES
    assert not CLIENT_WRITE_VERBS & RESERVED_WRITE_VERBS


def test_refused_includes_plan_verbs():
    # PLAN names send/reply/forward/delete/compose. capability_policy also
    # refuses `osascript` so a spawned script never becomes a surface.
    extra = REFUSED_VERBS - PLAN_REFUSED
    assert extra <= {"osascript"}


def test_command_scope():
    assert command_scope("doctor") == "local"
    assert command_scope("open") == "local"
    assert command_scope("inbox") == "hosted"
    # A write verb runs in the client: it reads the Envelope Index through the
    # host, then sends Mail an Apple Event. Neither half is a hosted read.
    assert command_scope("mark-read") == "write"
    assert command_scope("draft-create") == "write"
    # Reserved verbs are answered by the client; they never reach the host.
    assert command_scope("trash") == "reserved"
    with pytest.raises(CapabilityPolicyError, match="read_only"):
        command_scope("send")
    with pytest.raises(CapabilityPolicyError, match="read_only"):
        command_scope("compose")


def test_writes_capability_block_matches_plan():
    block = writes_capability_block()
    assert block["transport"] == "apple-events"
    assert block["target"] == "com.apple.mail"
    assert set(block["verbs"]) == PLAN_CLIENT_WRITES
    assert all(value is True for value in block["verbs"].values())
    assert set(block["reserved"]) == PLAN_RESERVED_WRITES
    assert all(value is False for value in block["reserved"].values())
    assert set(block["limits"]["gmailLabelStores"]) == {"archive", "move"}


def test_writes_capability_block_follows_the_automation_grant():
    # The verbs exist either way. The Automation grant decides whether Mail
    # accepts the Apple Event, so it alone sets `available`.
    denied = writes_capability_block(automation="denied")
    assert denied["available"] is False
    assert denied["reason"] == "automation_denied"
    assert "permissions automation" in denied["fix"]

    # Three answers that are not the same thing, and MailCTL keeps them apart.
    undetermined = writes_capability_block(automation="undetermined")
    assert undetermined["reason"] == "automation_not_granted"

    # macOS answers only about a running app, so a closed Mail is its own
    # reason, with its own fix: asking for the grant again would not help.
    not_running = writes_capability_block(automation="mailNotRunning")
    assert not_running["available"] is False
    assert not_running["reason"] == "mail_not_running"
    assert "Open Apple Mail" in not_running["fix"]
    assert "permissions automation" not in not_running["fix"]

    unasked = writes_capability_block(automation=None)
    assert unasked["available"] is False
    assert unasked["automation"] == "unknown"
    assert unasked["reason"] == "automation_unknown"

    granted = writes_capability_block(automation="authorized")
    assert granted["available"] is True
    assert "reason" not in granted
    assert set(granted["verbs"]) == PLAN_CLIENT_WRITES


def test_hosted_argv_accepts_reads_rejects_local_and_refused():
    assert validate_hosted_argv(["inbox", "--limit", "3", "--json"])[0] == "inbox"
    # A client write never crosses the socket as argv. The client sends the
    # host a `mailEvent` request instead, so the argv validator refuses it.
    with pytest.raises(CapabilityPolicyError, match="must run in the client"):
        validate_hosted_argv(["mark-read", "12"])
    with pytest.raises(CapabilityPolicyError, match="must run in the client"):
        validate_hosted_argv(["trash", "12"])
    with pytest.raises(CapabilityPolicyError, match="read_only"):
        validate_hosted_argv(["send"])
    with pytest.raises(CapabilityPolicyError):
        validate_hosted_argv(["doctor"])


def test_mcp_run_allowlist_matches_plan_reads():
    assert PLAN_HOSTED_READ <= MCP_RUN_ALLOWLIST
    assert "doctor" in MCP_RUN_ALLOWLIST
    assert "capabilities" in MCP_RUN_ALLOWLIST
    assert validate_mcp_run_argv(["inbox", "--limit", "3"]) == ["inbox", "--limit", "3"]
    assert validate_mcp_run_argv(["schema"]) == ["schema"]
    assert validate_mcp_run_argv(["index", "status"]) == ["index", "status"]
    with pytest.raises(CapabilityPolicyError):
        validate_mcp_run_argv(["index", "build"])
    with pytest.raises(CapabilityPolicyError):
        validate_mcp_run_argv(["index", "update"])
    with pytest.raises(CapabilityPolicyError):
        validate_mcp_run_argv(["index", "drop"])
    for denied in ("onboard", "mcp", "permissions", "help", "splash", "completion", "open"):
        with pytest.raises(CapabilityPolicyError):
            validate_mcp_run_argv([denied])
    for verb in PLAN_WRITES | PLAN_REFUSED:
        with pytest.raises(CapabilityPolicyError):
            validate_mcp_run_argv([verb])


def test_mcp_run_allows_the_two_local_reports():
    assert validate_mcp_run_argv(["doctor", "--for-agent"])[0] == "doctor"
    assert validate_mcp_run_argv(["capabilities"])[0] == "capabilities"


def test_capability_host_mode(monkeypatch):
    monkeypatch.delenv("MAILCTL_CAPABILITY_HOST", raising=False)
    monkeypatch.delenv("MAILCTL_CAPABILITY_HOST_ACTIVE", raising=False)
    assert capability_host_mode() == "auto"
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "force")
    assert capability_host_mode() == "force"
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "direct")
    assert capability_host_mode() == "direct"
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "nope")
    with pytest.raises(CapabilityPolicyError):
        capability_host_mode()


def test_client_parser_and_help_cover_exactly_the_policy_commands():
    """A command the client parses but the policy lacks has no route. One missing
    from `mailctl --help` cannot be found. Reads parse in the engine, which
    test_commands_reads checks against the same set."""
    import argparse

    from mailctl.cli import HELP_GROUPS, build_parser

    subcommands = next(
        action for action in build_parser()._actions if isinstance(action, argparse._SubParsersAction)
    )
    assert set(subcommands.choices) == LOCAL_COMMANDS | CLIENT_WRITE_VERBS
    listed = [name for _title, names in HELP_GROUPS for name in names]
    assert sorted(listed) == sorted(LOCAL_COMMANDS | HOSTED_READ_COMMANDS | CLIENT_WRITE_VERBS)
    groups = (LOCAL_COMMANDS, HOSTED_READ_COMMANDS, CLIENT_WRITE_VERBS, RESERVED_WRITE_VERBS, REFUSED_VERBS)
    assert sum(len(group) for group in groups) == len(frozenset().union(*groups)), "a command is in two groups"
