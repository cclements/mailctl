"""Engine errors. Never mix into success JSON; the client maps these to stderr."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

FULL_DISK_ACCESS_CODE = "full_disk_access"
# The folders MailCTL reads, keyed as the host's status reports them. From
# macOS 27.3, Choose Folders can grant MailCTL Capability Host just these;
# Full Disk Access, on any version, covers them and everything else.
MAIL_FOLDERS = {
    "mail": "~/Library/Mail",
    "accounts": "~/Library/Accounts",
    "mailContainer": "~/Library/Containers/com.apple.mail",
}
# Keep in step with FullDiskAccess.fix in the host.
FULL_DISK_ACCESS_FIX = (
    "In System Settings → Privacy & Security, give MailCTL Capability Host access to Mail's data: "
    "on macOS 27.3 and later, Choose Folders for ~/Library/Mail, ~/Library/Accounts and "
    "~/Library/Containers/com.apple.mail; on any macOS, Full Disk Access. "
    "Then `mailctl permissions restart-host`. Never grant either to Terminal or Python."
)
FULL_DISK_ACCESS_MESSAGE = "MailCTL Capability Host cannot read Apple Mail's data. " + FULL_DISK_ACCESS_FIX


def folders_fix(missing: list[str]) -> str:
    """How to add folders a Choose Folders grant left out."""
    return (
        f"Add {' and '.join(missing)} to MailCTL Capability Host's Choose Folders grant: in System "
        "Settings → Privacy & Security → Files & Folders, click ⓘ next to it, then click +. "
        "Or turn on Full Disk Access for it instead. Then `mailctl permissions restart-host`."
    )


def mail_folder(path: object) -> str | None:
    """The entry of MAIL_FOLDERS that holds `path`, or None."""
    if not isinstance(path, str) or not path:
        return None
    home = str(Path.home())
    path = os.path.abspath(path)
    for folder in MAIL_FOLDERS.values():
        root = home + folder[1:]
        if path == root or path.startswith(root + "/"):
            return folder
    return None


class EngineError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        reason: str | None = None,
        details: Any | None = None,
        fix: str | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason
        self.details = details
        self.fix = fix
        self.exit_code = exit_code


def full_disk_access_error() -> EngineError:
    return EngineError(
        FULL_DISK_ACCESS_MESSAGE,
        code=FULL_DISK_ACCESS_CODE,
        reason="denied",
        fix=FULL_DISK_ACCESS_FIX,
    )


def folder_access_error(folder: str) -> EngineError:
    """macOS refused a read inside one of Mail's folders: a grant that leaves it out."""
    fix = folders_fix([folder])
    return EngineError(
        f"MailCTL Capability Host cannot read {folder}. " + fix,
        code=FULL_DISK_ACCESS_CODE,
        reason="denied",
        details={"folder": folder},
        fix=fix,
    )


class UsageError(EngineError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(message, code=kwargs.pop("code", "usage"), exit_code=2, **kwargs)


def refused_message(verb: str) -> str:
    """Why a refused verb is refused. The code stays `read_only` for callers."""
    return (
        f"`mailctl {verb}` is refused. MailCTL never sends or deletes mail, and never runs "
        "AppleScript. `mailctl draft-create`, `reply-draft` and `forward-draft` leave a "
        "draft in Mail for you to send."
    )
