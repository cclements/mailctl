"""Local setup commands: doctor, onboard, permissions, mcp, completion, open."""

from __future__ import annotations

import subprocess
import textwrap

from . import HOST_UNAVAILABLE_FIX
from .broker import (
    HostedBrokerError,
    open_full_disk_access,
    permission_status,
    restart_host,
    run_hosted,
)
from .capability_policy import (
    CLIENT_WRITE_VERBS,
    HOSTED_READ_COMMANDS,
    LOCAL_COMMANDS,
    REFUSED_VERBS,
    RESERVED_WRITE_VERBS,
)
from .engine.errors import FULL_DISK_ACCESS_FIX, MAIL_FOLDERS, folders_fix
from .jsonutil import emit_error, emit_json


def _command_names() -> list[str]:
    """Every command the parser accepts, the write verbs included."""
    return sorted(
        LOCAL_COMMANDS | HOSTED_READ_COMMANDS | CLIENT_WRITE_VERBS | RESERVED_WRITE_VERBS | REFUSED_VERBS
    )


def completion_script(shell: str) -> str:
    commands = " ".join(_command_names())
    if shell == "zsh":
        return textwrap.dedent(
            f"""\
            #compdef mailctl mctl mail
            _mailctl() {{
              local -a commands
              commands=({commands})
              _arguments '1:command:({commands})' '*::arg:_files'
            }}
            compdef _mailctl mailctl mctl mail
            """
        ).strip()
    if shell == "bash":
        return textwrap.dedent(
            f"""\
            _mailctl() {{
              COMPREPLY=( $(compgen -W "{commands}" -- "${{COMP_WORDS[COMP_CWORD]}}") )
            }}
            complete -F _mailctl mailctl mctl mail
            """
        ).strip()
    return textwrap.dedent(
        f"""\
        complete -c mailctl -n __fish_use_subcommand -a "{commands}"
        complete -c mctl -n __fish_use_subcommand -a "{commands}"
        complete -c mail -n __fish_use_subcommand -a "{commands}"
        """
    ).strip()


def run_completion(*, shell: str, json_mode: bool) -> int:
    if json_mode:
        emit_json({"status": "ok", "shell": shell, "commands": _command_names()})
        return 0
    print(completion_script(shell))
    return 0


def run_open(*, token: str, json_mode: bool) -> int:
    if not token or not str(token).strip():
        emit_error(code="usage", message="mailctl open requires a message id")
        return 2
    try:
        payload = run_hosted(["info", str(token), "--json"], timeout=30)
    except HostedBrokerError as exc:
        emit_error(code=exc.code, message=exc.message, fix="Pass a numeric id, mid:<Message-ID>, or gid:<id>.")
        return 1 if exc.code != "usage" else 2
    # `info` derives deepLink from the Message-ID header; a message without one has no link.
    link = payload.get("deepLink") if isinstance(payload, dict) else None
    if not link:
        emit_error(code="usage", message=f"Could not resolve {token} to a message:// deep link.")
        return 2
    opened = subprocess.run(["/usr/bin/open", link], capture_output=True, text=True, check=False)
    result = {
        "status": "ok",
        "id": str(token),
        "deepLink": link,
        "exitCode": opened.returncode,
    }
    if opened.returncode != 0:
        # One error object on stderr, with or without --json.
        emit_error(
            code="open_failed",
            message=(opened.stderr or "").strip() or "open(1) failed",
            details={"id": str(token), "deepLink": link, "exitCode": opened.returncode},
        )
        return 1
    if json_mode:
        emit_json(result)
    else:
        print(link)
    return 0


def _mail_access(permissions: dict) -> tuple[bool, str, str | None]:
    """Whether the host can read all of Mail's data, a line saying how, and a fix."""
    access = permissions.get("access")
    folders = permissions.get("folders")
    if not isinstance(folders, dict):  # a host from before Choose Folders
        state = permissions.get("fullDiskAccess")
        return state == "authorized", f"Full Disk Access: {state}", None if state == "authorized" else FULL_DISK_ACCESS_FIX
    missing = [path for key, path in MAIL_FOLDERS.items() if folders.get(key) != "authorized"]
    if not missing:
        if access == "fullDiskAccess":
            return True, "Mail data: Full Disk Access", None
        return True, "Mail data: Choose Folders (" + ", ".join(MAIL_FOLDERS.values()) + ")", None
    if len(missing) == len(MAIL_FOLDERS):
        return False, "Mail data: no access", FULL_DISK_ACCESS_FIX
    return False, "Mail data: missing " + ", ".join(missing), folders_fix(missing)


def run_permissions(*, action: str, json_mode: bool) -> int:
    if action == "restart-host":
        payload = restart_host()
        if payload.get("status") != "restarted":
            # One error object on stderr, with or without --json.
            emit_error(
                code="restart_failed",
                message=payload.get("stderr") or "launchd could not restart MailCTL Capability Host.",
                fix="Run `mailctl doctor`.",
                details={key: payload[key] for key in ("label", "exitCode") if key in payload} or None,
            )
            return 1
        if json_mode:
            emit_json(payload)
        else:
            print("MailCTL Capability Host restarted.")
        return 0
    if action == "full-disk-access":
        try:
            opened = open_full_disk_access()
            try:
                permissions = permission_status()
            except Exception:
                permissions = {"fullDiskAccess": "unknown"}
            payload = {"status": "ok", **permissions, "opened": opened.get("opened", True)}
        except Exception as exc:
            emit_error(
                code="capability_host_unavailable",
                message=str(exc),
                fix=f"Run `mailctl doctor`. {HOST_UNAVAILABLE_FIX}.",
            )
            return 1
        ready, line, _fix = _mail_access(payload)
        if json_mode:
            emit_json(payload)
        else:
            print("System Settings is open at Privacy & Security.")
            print(line)
            print(FULL_DISK_ACCESS_FIX)
        return 0 if ready else 1
    if action == "automation":
        # macOS asks once whether MailCTL Capability Host may control Mail, and
        # it asks only when something actually tries. This is that something:
        # it raises the alert on purpose and waits for the answer, so nobody has
        # to trip over it in the middle of archiving a message.
        from .broker import automation_status

        try:
            payload = automation_status(ask=True)
        except Exception as exc:
            emit_error(
                code="capability_host_unavailable",
                message=str(exc),
                fix="Check `mailctl doctor --json`, then try again.",
            )
            return 1
        state = payload.get("automation")
        if json_mode:
            emit_json(payload)
        else:
            print(f"Automation (Apple Mail): {state}")
            if state != "authorized":
                print(payload.get("fix") or "")
        return 0 if state == "authorized" else 1
    try:
        payload = permission_status()
    except Exception as exc:
        emit_error(code="capability_host_unavailable", message=str(exc))
        return 1
    try:
        from .broker import automation_status

        payload = {**payload, "automation": automation_status(ask=False).get("automation")}
    except Exception:
        payload = {**payload, "automation": "unknown"}
    ready, line, fix = _mail_access(payload)
    if json_mode:
        emit_json(payload)
    else:
        print(line)
        if fix:
            print(f"  fix: {fix}")
        print(f"Automation (Apple Mail): {payload.get('automation')}")
    return 0 if ready else 1
