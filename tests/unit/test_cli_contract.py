"""What the client answers by itself: refused and reserved verbs, unknown commands."""

from __future__ import annotations

import argparse
import json


from mailctl.capability_policy import (
    REFUSED_VERBS,
    RESERVED_WRITE_VERBS,
)
from mailctl.cli import build_parser, main

PLAN_MCP_SUBCOMMANDS = {"serve", "install", "status", "config", "remove"}

def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    raise AssertionError("parser has no subcommands")


def test_mcp_subcommands_include_plan_set():
    parser = build_parser()
    mcp = _subparsers(parser).choices["mcp"]
    mcp_subs = _subparsers(mcp)
    present = set(mcp_subs.choices)
    missing = PLAN_MCP_SUBCOMMANDS - present
    assert not missing, f"mcp subcommands missing: {sorted(missing)}"
    # Extra mcp actions (token, tools, uninstall, doctor) are allowed.


def test_reserved_writes_return_write_unavailable(monkeypatch, capsys):
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "direct")
    monkeypatch.delenv("MAILCTL_CAPABILITY_HOST_ACTIVE", raising=False)
    for verb in sorted(RESERVED_WRITE_VERBS):
        capsys.readouterr()
        code = main([verb, "12", "--json"])
        assert code == 1, verb
        captured = capsys.readouterr()
        assert captured.out == "", verb
        error = json.loads(captured.err)
        assert error["status"] == "error", verb
        assert error["code"] == "write_unavailable", verb
        assert error.get("reason") == "maild_entitlement_required", verb


def test_refused_verbs_return_read_only(monkeypatch, capsys):
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "direct")
    for verb in sorted(REFUSED_VERBS):
        capsys.readouterr()
        code = main([verb, "--json"])
        assert code == 1, verb
        captured = capsys.readouterr()
        assert captured.out == "", verb
        error = json.loads(captured.err)
        assert error["status"] == "error", verb
        assert error["code"] == "read_only", verb
        # The code stays for callers that match on it. The words may not say
        # MailCTL is read-only: it has write verbs, and an agent that read the
        # old sentence told its user MailCTL could not archive anything.
        assert "read-only" not in error["message"], verb
        assert "draft-create" in error["message"], verb


def test_unknown_command_is_usage(monkeypatch, capsys):
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "direct")
    code = main(["explode-the-moon", "--json"])
    assert code == 2
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "error"
    assert error["code"] == "usage"


def test_help_names_every_group_and_points_at_command_help(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    for heading in ("Lists:", "Setup:", "Options:"):
        assert heading in out
    assert "mailctl COMMAND --help" in out
    assert "never sends or deletes" in out


def test_help_for_a_read_is_that_commands_own_help(monkeypatch, capsys):
    """`mailctl help inbox` used to print a stub that listed only --json."""
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "direct")
    monkeypatch.delenv("MAILCTL_CAPABILITY_HOST_ACTIVE", raising=False)
    try:
        code = main(["help", "inbox"])
    except SystemExit as exc:
        code = exc.code
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: mailctl inbox")
    assert "--unread" in out and "Unread messages only" in out


def test_a_client_command_refuses_an_option_it_does_not_take(capsys):
    """Unknown options were dropped, so `archive 12 --dry-run` archived the message."""
    assert main(["archive", "12", "--dry-run", "--json"]) == 2
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "usage" and "--dry-run" in error["message"]


def test_a_bad_argument_to_a_client_command_is_one_json_error(capsys):
    assert main(["permissions", "bogus"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.err)["code"] == "usage"
    assert "usage:" not in captured.err and captured.out == ""


def test_help_for_a_read_needs_neither_the_host_nor_the_store(monkeypatch, tmp_path, capsys):
    """Help used to go through the host, so it failed while the host was down."""
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST", "force")
    monkeypatch.delenv("MAILCTL_CAPABILITY_HOST_ACTIVE", raising=False)
    monkeypatch.setenv("MAILCTL_CAPABILITY_HOST_SOCKET", str(tmp_path / "no-host.sock"))
    monkeypatch.setenv("MAILCTL_MAIL_ROOT", str(tmp_path / "no-store"))
    for argv, command in ((["inbox", "--help"], "inbox"), (["help", "send-later"], "send-later")):
        assert main(argv) == 0, argv
        assert capsys.readouterr().out.startswith(f"usage: mailctl {command}")


def test_an_unknown_flag_with_no_command_names_mailctl(capsys):
    assert main(["--bogus-flag"]) == 2
    assert json.loads(capsys.readouterr().err)["message"] == "mailctl: unrecognized arguments: --bogus-flag"


def test_trash_and_junk_are_turned_on_only_by_a_command_the_user_runs(capsys):
    """The setting that lets move and archive reach Trash or Junk: off by default,
    changed only by `mailctl permissions trash-junk`, which mailctl_run refuses."""
    from mailctl import preferences
    from mailctl.capability_policy import CapabilityPolicyError, validate_mcp_run_argv

    def answer(*argv: str) -> dict:
        capsys.readouterr()
        assert main(["permissions", "trash-junk", *argv, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    assert answer() == {"status": "ok", "setting": "move.allow-trash-junk", "allowed": False, "changed": False}
    assert answer("on")["changed"] is True and preferences.trash_junk_allowed() is True
    assert answer("on")["changed"] is False
    assert answer("off") == {"status": "ok", "setting": "move.allow-trash-junk", "allowed": False, "changed": True}
    assert main(["permissions", "status", "on", "--json"]) == 2
    try:
        validate_mcp_run_argv(["permissions", "trash-junk", "on"])
    except CapabilityPolicyError:
        pass
    else:
        raise AssertionError("mailctl_run ran `permissions`")
