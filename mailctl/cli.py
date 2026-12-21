"""MailCTL command-line entry and command routing."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:
    import argparse

from . import TAGLINE, VERSION
from .capability_policy import (
    HOSTED_SUMMARIES,
    LOCAL_SUMMARIES,
    REFUSED_VERBS,
    RESERVED_WRITE_VERBS,
    WRITE_SUMMARIES,
    CapabilityPolicyError,
    command_scope,
    first_command,
)
from .engine.errors import refused_message
from .jsonutil import emit_error, emit_json


class _UsageError(Exception):
    """A client-side command was given an argument it does not take."""


# `mailctl --help`: every command once, under the heading a person would look
# for it. The lines come from the summaries in capability_policy.py.
HELP_GROUPS = (
    ("Lists", (
        "inbox", "primary", "transactions", "updates", "promotions", "uncategorized",
        "recent", "unread", "flagged", "urgent", "high-impact", "follow-up", "remind-me",
        "send-later", "drafts", "mailbox", "search",
    )),
    ("One message, by the id in a list's first column", (
        "show", "thread", "body", "headers", "attachments", "links", "events",
        "summaries", "unsubscribe-info", "info", "open",
    )),
    ("Accounts and the mail store", (
        "accounts", "mailboxes", "categories", "smart-mailboxes", "rules", "signatures",
        "vips", "flags", "senders", "businesses", "stats", "schema", "index",
    )),
    ("Changes, made by Apple Mail (Mail must be open)", (
        "archive", "move", "flag", "unflag", "mark-read", "mark-unread",
        "mailbox-create", "rule-enable", "rule-disable",
    )),
    ("Drafts, saved for you to send from Mail", (
        "draft-create", "reply-draft", "forward-draft", "template",
    )),
    ("Setup", (
        "onboard", "doctor", "permissions", "capabilities", "mcp", "completion",
        "version", "help", "splash",
    )),
)


def help_text() -> str:
    summaries = {**LOCAL_SUMMARIES, **HOSTED_SUMMARIES, **WRITE_SUMMARIES}
    lines = [
        "usage: mailctl COMMAND [OPTIONS]",
        "",
        f"{TAGLINE} MailCTL reads the mail Apple Mail has",
        "downloaded and asks Mail to make changes. It never sends or deletes mail.",
    ]
    for title, names in HELP_GROUPS:
        lines += ["", f"{title}:"]
        lines += [f"  {name:<18}{summaries[name]}" for name in names]
    lines += [
        "",
        "Options:",
        "  --json            Print JSON, for scripts and agents",
        "  --no-color        Print without colors",
        "  -V, --version     Print the version",
        "",
        "`mailctl COMMAND --help` shows a command's options. `mctl` and `mail` are the",
        "same command. If something fails, run `mailctl doctor`.",
        "Guides: https://github.com/viticci/mailctl#documentation",
    ]
    return "\n".join(lines)


def _output_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print JSON")
    parser.add_argument("--no-color", action="store_true", help="Print without colors")


def build_parser() -> argparse.ArgumentParser:
    """The parser for commands that run in the client. Reads parse in the engine."""
    import argparse  # Not at module level: a read never builds the parser.

    class Parser(argparse.ArgumentParser):
        # argparse answers a bad argument with usage text and an exit. Every
        # MailCTL failure is one JSON object, so raise and let `main` say it.
        def error(self, message: str) -> None:
            raise _UsageError(f"{self.prog}: {message}")

    parser = Parser(prog="mailctl", allow_abbrev=False, add_help=False)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--version", "-V", action="store_true")
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND", parser_class=Parser)

    def local(name: str, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("description", LOCAL_SUMMARIES[name] + ".")
        command = sub.add_parser(name, help=LOCAL_SUMMARIES[name], **kwargs)
        _output_flags(command)
        return command

    local("splash")
    local("help").add_argument("topic", nargs="?", metavar="COMMAND", help="Show this command's options")
    local("version")

    doctor = local("doctor")
    doctor.add_argument("--for-agent", action="store_true", help="Add a note that tells an AI agent what to do next")

    local("capabilities")

    onboard = local(
        "onboard",
        description=(
            "Guided setup. Checks that MailCTL Capability Host is running, walks you through "
            "giving it access to Mail's data, reads your inbox to prove it works, then offers the Automation "
            "permission for Mail and connecting the AI apps it finds. With Tailscale installed, "
            "a last step (default no) serves the same tools to your other devices. Asks before "
            "each change. With --json it only reports, unless --yes is also given: then it "
            "connects the AI apps it finds. --json never sets up Tailscale."
        ),
    )
    onboard.add_argument("--no-mcp", action="store_true", help="Skip connecting AI apps and the Tailscale step")
    onboard.add_argument("--no-tailscale", action="store_true", help="Skip the Tailscale step only")
    onboard.add_argument("--yes", action="store_true", help="Connect the AI apps it finds without asking; Tailscale still asks")

    permissions = local(
        "permissions",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Both permissions belong to MailCTL Capability Host, never to Terminal or Python.\n\n"
            "  status            Report access to Mail's data and Automation (default)\n"
            "  full-disk-access  Open System Settings at Privacy & Security, where you grant\n"
            "                    Choose Folders (macOS 27.3 and later) or Full Disk Access\n"
            "  automation        Ask macOS to let the host control Mail, which changes need\n"
            "  restart-host      Restart the host, as macOS requires after you change its access\n"
            "  trash-junk [on|off]\n"
            "                    Whether move and archive may file mail into Trash or Junk, where\n"
            "                    Mail can erase it for good. Off unless you turn it on. Only this\n"
            "                    command changes it; no MCP tool can"
        ),
    )
    permissions.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("status", "full-disk-access", "automation", "restart-host", "trash-junk"),
        metavar="ACTION",
    )
    permissions.add_argument("state", nargs="?", choices=("on", "off"), metavar="on|off", help="With trash-junk: turn it on or off")

    from .mcp.cli import register_mcp_command

    register_mcp_command(sub)

    completion = local(
        "completion",
        description="Print a completion script for bash, zsh (default), or fish. Load it from your shell's startup file.",
    )
    completion.add_argument("shell", nargs="?", default="zsh", choices=("bash", "zsh", "fish"))

    local("open", description="Open one message in Apple Mail.").add_argument(
        "id", help="Message id from any list, mid:<Message-ID>, or gid:<id>"
    )

    from .templates import register as register_template

    register_template(sub)
    _register_write_commands(sub)
    return parser


def _register_write_commands(sub: Any) -> None:
    """The verbs Apple Mail performs for MailCTL.

    Each takes the message ids that `inbox`, `search` and the rest print. The
    id is resolved against Apple Mail's own index first, and the change itself
    is made by Mail: see mailctl/writes.py.
    """
    ids_help = "Message ids, as `mailctl inbox` and `mailctl search` print them"

    def verb(name: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=WRITE_SUMMARIES[name], description=WRITE_SUMMARIES[name] + ".")

    def expect(parser: argparse.ArgumentParser, help_text: str) -> None:
        # Counted against the messages in mailctl/writes.py, which answers a
        # wrong number of them with the one JSON object every failure is.
        parser.add_argument("--expect", action="append", metavar="id=ROW[,gid=GID]", help=help_text)

    def message_verb(name: str) -> argparse.ArgumentParser:
        parser = verb(name)
        # `nargs="*"`, not `"+"`, and `--mailbox` is not argparse-required:
        # argparse answers a missing argument with usage text on stderr, and
        # MailCTL's contract is that every failure is one JSON object. Both
        # checks live in mailctl/writes.py, which emits that object.
        parser.add_argument("ids", nargs="*", metavar="ID", help=ids_help)
        parser.add_argument(
            "--account",
            help="Refuse unless each message is in this Mail account (name, id or address)",
        )
        expect(
            parser,
            "Change nothing unless a message is this row. One per ID, in the same order",
        )
        _output_flags(parser)
        return parser

    archive = message_verb("archive")
    archive.add_argument("--mailbox", help="Archive somewhere other than the account's archive mailbox")

    move = message_verb("move")
    move.add_argument("--mailbox", help="Destination mailbox, as Mail names it (required)")

    message_verb("flag")
    message_verb("unflag")
    message_verb("mark-read")
    message_verb("mark-unread")

    def draft_verb(name: str) -> argparse.ArgumentParser:
        parser = verb(name)
        parser.add_argument("--to", action="append", metavar="ADDRESS", help="Recipient; repeat for several")
        parser.add_argument("--cc", action="append", metavar="ADDRESS", help="Cc recipient; repeat for several")
        parser.add_argument("--bcc", action="append", metavar="ADDRESS", help="Bcc recipient; repeat for several")
        parser.add_argument("--body", help="Message body as plain text")
        parser.add_argument("--body-file", metavar="FILE", help="Read the body from a file")
        parser.add_argument(
            "--attach", action="append", metavar="FILE", help="Attach a file you own; repeat for several"
        )
        parser.add_argument(
            "--request-id",
            metavar="ID",
            help="Name this draft. Calling again with the same id returns it instead of making another",
        )
        _output_flags(parser)
        return parser

    draft = draft_verb("draft-create")
    draft.add_argument("--subject", help="Subject line")
    draft.add_argument("--account", help="Send from this Mail account's address")
    draft.add_argument("--template", metavar="NAME", help="Start from a saved template (`mailctl template list`)")
    draft.add_argument("--var", action="append", metavar="NAME=VALUE", help="Fill a template placeholder")

    reply = draft_verb("reply-draft")
    reply.add_argument("id", nargs="?", metavar="ID", help="The message to answer, by the id `mailctl inbox` prints")
    reply.add_argument("--all", action="store_true", help="Reply to everyone, as Mail's Reply All does")
    reply.add_argument("--account", help="Refuse unless the message is in this Mail account")
    expect(reply, "Save nothing unless the message is this row")

    forward = draft_verb("forward-draft")
    forward.add_argument("id", nargs="?", metavar="ID", help="The message to forward, by the id `mailctl inbox` prints")
    forward.add_argument("--account", help="Refuse unless the message is in this Mail account")
    expect(forward, "Save nothing unless the message is this row")

    mailbox = verb("mailbox-create")
    mailbox.add_argument("name", nargs="?", metavar="PATH", help="Mailbox path, levels separated by /")
    mailbox.add_argument("--account", help='Account name, id or address, or "On My Mac"')
    _output_flags(mailbox)

    for name in ("rule-enable", "rule-disable"):
        rule = verb(name)
        rule.add_argument("name", nargs="?", metavar="RULE", help="The rule's exact name, as `mailctl rules` prints it")
        _output_flags(rule)


def _run_trash_junk(state: str | None, *, json_mode: bool) -> int:
    """`mailctl permissions trash-junk [on|off]`: report or change the setting.

    It is the only way to change it. `mailctl_run` refuses `permissions`, so an
    MCP client cannot reach it.
    """
    from . import preferences

    changed = False
    if state is not None:
        changed = preferences.set_trash_junk_allowed(state == "on")
    allowed = preferences.trash_junk_allowed()
    if json_mode:
        emit_json({"status": "ok", "setting": preferences.TRASH_JUNK, "allowed": allowed, "changed": changed})
    elif allowed:
        print(
            "Moving mail into Trash or Junk is on. `mailctl move` and `archive --mailbox`, and the MCP "
            "tools that call them, can file messages there, where Mail can erase them for good. "
            "Turn it off with `mailctl permissions trash-junk off`."
        )
    else:
        print(
            "Moving mail into Trash or Junk is off: move and archive refuse those mailboxes. "
            "Turn it on with `mailctl permissions trash-junk on`."
        )
    return 0


def _print_splash(*, json_mode: bool = False, no_color: bool = False) -> int:
    from .splash import print_splash

    return print_splash(json_mode=json_mode, no_color=no_color)


def _asks_for_help(raw: list[str]) -> bool:
    """`-h` or `--help` before any `--`, which argparse would answer with help."""
    for item in raw:
        if item == "--":
            return False
        if item in {"-h", "--help"}:
            return True
    return False


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        return _print_splash()
    if raw == ["--json"]:
        emit_json({"name": "mailctl", "version": VERSION, "tagline": TAGLINE})
        return 0
    if raw[0] in {"-V", "--version"} or raw in (["--json", "-V"], ["--json", "--version"]):
        if "--json" in raw:
            emit_json({"name": "mailctl", "version": VERSION, "protocolVersion": 1})
        else:
            print(f"mailctl {VERSION}")
        return 0

    command = first_command(raw)
    json_mode = "--json" in raw
    no_color = "--no-color" in raw
    if command is None and ("--help" in raw or "-h" in raw):
        _print_splash(no_color=no_color)
        print(help_text())
        return 0
    if command in REFUSED_VERBS:
        emit_error(code="read_only", message=refused_message(command))
        return 1
    if command in RESERVED_WRITE_VERBS:
        emit_error(
            code="write_unavailable",
            message=f"`mailctl {command}` is reserved and unavailable.",
            reason="maild_entitlement_required",
        )
        return 1
    try:
        scope = command_scope(command) if command else "local"
    except CapabilityPolicyError as exc:
        emit_error(code="usage", message=str(exc))
        return 2

    if command == "help":
        # `mailctl help X` is `mailctl X --help`, wherever X runs.
        topic = next((item for item in raw[raw.index("help") + 1:] if not item.startswith("-")), None)
        if topic and topic != "help":
            return main([topic, "--help"])
        if json_mode:
            emit_json({"help": "mailctl <command> --json", "topic": None})
        else:
            _print_splash(no_color=no_color)
            print(help_text())
        return 0

    if scope == "hosted":
        # A read never needs the argument parser: the engine parses its own
        # argv. Building it here cost every read ~15 ms.
        from .broker import run as broker_run, should_route

        if _asks_for_help(raw):
            # Help is the engine's argparse text and reads no mail, so it is
            # answered here: it works while the host is down or before it has
            # Full Disk Access.
            from .engine.dispatch import run_hosted

            try:
                return run_hosted(raw, human=not json_mode)
            except SystemExit as exc:
                return int(exc.code or 0)
        if should_route(command):
            return broker_run(raw, json_mode=json_mode)
        from .engine.dispatch import run_hosted

        return run_hosted(raw, human=not json_mode)

    try:
        args, unknown = build_parser().parse_known_args(raw)
        # The output flags may sit anywhere on the line. Anything else unknown
        # is refused: `archive 12 --dry-run` used to archive the message.
        unknown = [item for item in unknown if item not in {"--json", "--no-color"}]
        if command == "template" and args.name is None:
            # argparse reads ACTION and NAME in one run of words, so a flag
            # between them (`template show --json NAME`) leaves NAME over.
            name = next((item for item in unknown if not item.startswith("-")), None)
            if name is not None:
                args.name = name
                unknown.remove(name)
        if unknown:
            prog = f"mailctl {command}" if command else "mailctl"
            raise _UsageError(f"{prog}: unrecognized arguments: {' '.join(unknown)}")
    except _UsageError as exc:
        emit_error(code="usage", message=str(exc))
        return 2

    if scope == "write":
        # A write is parsed here, resolved against the index, and then performed
        # by Apple Mail. It never goes through the engine, so it never reaches
        # the host's `run`.
        from .writes import run_write

        try:
            return run_write(command, args, json_mode=json_mode)
        except Exception as exc:  # noqa: BLE001 - never a traceback, whatever broke
            emit_error(code="internal", message=f"{type(exc).__name__}: {exc}")
            return 1

    json_mode = json_mode or args.json
    if command == "version" or args.version:
        if json_mode:
            emit_json({"name": "mailctl", "version": VERSION, "protocolVersion": 1})
        else:
            print(f"mailctl {VERSION}")
        return 0
    if command in {None, "splash"}:
        return _print_splash(json_mode=json_mode, no_color=no_color)
    if command == "doctor":
        from .doctor import run_doctor

        return run_doctor(json_mode=json_mode, for_agent=args.for_agent)
    if command == "capabilities":
        from .doctor import run_capabilities

        return run_capabilities(json_mode=json_mode)
    if command == "onboard":
        from .onboard import run_onboard

        return run_onboard(json_mode=json_mode, no_mcp=args.no_mcp, no_tailscale=args.no_tailscale, yes=args.yes)
    if command == "permissions":
        if args.action == "trash-junk":
            return _run_trash_junk(args.state, json_mode=json_mode)
        if args.state is not None:
            emit_error(code="usage", message=f"mailctl permissions {args.action}: unrecognized arguments: {args.state}")
            return 2
        from .local_commands import run_permissions

        return run_permissions(action=args.action, json_mode=json_mode)
    if command == "mcp":
        from .mcp.cli import dispatch as mcp_dispatch

        args.json = json_mode
        return mcp_dispatch(args)
    if command == "completion":
        from .local_commands import run_completion

        return run_completion(shell=args.shell, json_mode=json_mode)
    if command == "open":
        from .local_commands import run_open

        return run_open(token=args.id, json_mode=json_mode)
    if command == "template":
        from .templates import run_template

        return run_template(args, json_mode=json_mode)
    emit_error(code="usage", message=f"unknown command: {command}")
    return 2
