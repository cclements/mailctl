"""Files the engine writes, opened without following links.

The engine runs inside the Capability Host with Full Disk Access, and the
support folder (`~/Library/Application Support/MailCTL`) can be written by
every process of the user. A link planted there must never send one of the
engine's writes into a folder its caller could not write itself. So every
file the engine makes there is reached through a folder descriptor that was
opened with O_NOFOLLOW and checked, and created with O_EXCL | O_NOFOLLOW.

The client uses `export_name`, `create_exclusive` and `inside_mail_folder`
too, when it copies saved attachments out of the host's staging folder.
"""

from __future__ import annotations

import os
import secrets
import shutil
import stat
import time
import unicodedata
from pathlib import Path

from .errors import EngineError

UNSAFE_PATH_CODE = "unsafe_path"
# `attachments --save` inside the host writes into <support>/exports/export-<random>.
EXPORTS_DIR = "exports"
EXPORT_PREFIX = "export-"

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_NEW_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def unsafe(message: str, path: Path | str, *, code: str = UNSAFE_PATH_CODE) -> EngineError:
    return EngineError(
        f"{message}: {path}",
        code=code,
        fix="Remove it. MailCTL makes a new one in its own folder.",
    )


def check_link_free(path: Path | str) -> None:
    """Refuse a link in `path` or any folder between it and the home folder.

    Only folders under home are checked: above it, macOS itself keeps links
    (`/var`, `/tmp`), and a same-user process cannot change them.
    """
    target = Path(os.path.abspath(path))
    home = Path(os.path.abspath(Path.home()))
    try:
        relative = target.relative_to(home)
    except ValueError:
        chain = [target]
    else:
        chain = [home.joinpath(*relative.parts[: index + 1]) for index in range(len(relative.parts))]
    for item in chain:
        try:
            info = os.lstat(item)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            raise unsafe("MailCTL does not write through a link", item)


def _checked_dir(fd: int, path: Path | str) -> int:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise unsafe("MailCTL's folder is not a folder of yours", path)
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.fchmod(fd, 0o700)
    return fd


def open_private_dir(path: Path | str, *, create: bool = True) -> int:
    """A descriptor for one of MailCTL's own folders, made 0700 when missing.

    Refused when it, or a folder between it and home, is a link, or when it is
    not a folder owned by this user. The caller closes the descriptor.
    """
    target = Path(os.path.abspath(path))
    check_link_free(target)
    if create:
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
        except FileExistsError:
            pass  # A file or a link where the folder should be; refused below.
        check_link_free(target)
    try:
        fd = os.open(target, _DIR_FLAGS)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise unsafe("MailCTL's folder is a link or not a folder", target) from exc
    return _checked_dir(fd, target)


def open_child_dir(parent_fd: int, name: str, *, create: bool = True, label: Path | str | None = None) -> int:
    """A checked descriptor for folder `name` inside `parent_fd`, made 0700 when missing."""
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise unsafe("MailCTL's folder is a link or not a folder", label or name) from exc
    return _checked_dir(fd, label or name)


def make_temp_dir(parent_fd: int, prefix: str) -> tuple[str, int]:
    """A new private folder inside `parent_fd`: its name and a descriptor for it."""
    for _ in range(100):
        name = prefix + secrets.token_hex(8)
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            continue
        return name, open_child_dir(parent_fd, name, create=False)
    raise EngineError("could not make a private folder", code=UNSAFE_PATH_CODE)


def check_own_file(info: os.stat_result, path: Path | str, *, code: str = UNSAFE_PATH_CODE) -> None:
    """A regular file of this user's with one name: not a link, and not a hard link."""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise unsafe("MailCTL's file is not a plain file of yours", path, code=code)


def side_file_is_safe(dir_fd: int, name: str) -> bool:
    """True when `name` is absent or a plain file: never a link a write would follow."""
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode)


def write_atomic(dir_fd: int, name: str, data: bytes) -> None:
    """Replace `name` inside `dir_fd` with `data`, 0600, never through a link."""
    temporary = f".{name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(temporary, _NEW_FILE_FLAGS, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        # rename() replaces a link at `name`; it never writes through one.
        os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def read_nofollow(dir_fd: int, name: str, *, limit: int = 1024 * 1024) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit)


# Bidirectional overrides and isolates: they make a name read in another order
# than it is stored ("invoice‮fdp.exe" reads as "invoiceexe.pdf").
BIDI_CONTROLS = frozenset("‪‫‬‭‮⁦⁧⁨⁩")
NAME_BYTES_MAX = 255


def export_name(filename: str | None, fallback: str = "attachment") -> str:
    """A safe file name for a saved attachment, from the name the sender chose.

    Only the last path piece is kept, control and bidirectional characters
    become `_`, and a leading dot becomes `_`, so a mail cannot name a file
    `.zshenv` or hide it. The result fits the 255-byte name limit.
    """
    text = str(filename or "").replace("\\", "/").split("/")[-1]
    cleaned = "".join(
        "_" if (unicodedata.category(ch) == "Cc" or ch in BIDI_CONTROLS) else ch for ch in text
    ).strip()
    if cleaned in ("", ".", ".."):
        cleaned = fallback
    if cleaned.startswith("."):
        cleaned = "_" + cleaned[1:]
    return _fit_bytes(cleaned)


def _fit_bytes(name: str) -> str:
    if len(name.encode("utf-8")) <= NAME_BYTES_MAX - 8:  # room for a "-NNNN" suffix
        return name
    stem, suffix = os.path.splitext(name)
    if len(suffix.encode("utf-8")) > 32:
        stem, suffix = name, ""
    budget = NAME_BYTES_MAX - 8 - len(suffix.encode("utf-8"))
    return stem.encode("utf-8")[:budget].decode("utf-8", "ignore") + suffix


def create_exclusive(dir_fd: int, name: str, *, mode: int = 0o600, attempts: int = 10_000) -> tuple[int, str]:
    """Create a new file inside `dir_fd`, never replacing one: `a.pdf`, then `a-2.pdf`, ...

    Returns the open descriptor and the name used. A link at a name counts as
    taken: O_EXCL never follows it.
    """
    stem, suffix = os.path.splitext(name)
    if not stem:
        stem, suffix = name, ""
    for index in range(1, attempts + 1):
        candidate = name if index == 1 else f"{stem}-{index}{suffix}"
        try:
            return os.open(candidate, _NEW_FILE_FLAGS, mode, dir_fd=dir_fd), candidate
        except FileExistsError:
            continue
    raise FileExistsError(name)


def inside_mail_folder(path: Path | str, folders: list[Path | str]) -> bool:
    """True when `path`, or a folder above it, is one of `folders`.

    Compared by identity, not by spelling: on a disk that ignores letter case
    `~/library/mail` is `~/Library/Mail`, and `/System/Volumes/Data/Users/...`
    is another name for the same folder. The spelling is checked as well,
    ignoring case, for a folder that does not exist yet.
    """
    candidate = Path(os.path.abspath(os.path.expanduser(str(path))))
    spelled = str(candidate).casefold()
    for folder in folders:
        text = os.path.abspath(os.path.expanduser(str(folder))).casefold()
        if spelled == text or spelled.startswith(text.rstrip("/") + "/"):
            return True
    targets = []
    for folder in folders:
        try:
            targets.append(os.stat(folder))
        except (OSError, ValueError):
            continue
    if not targets:
        return False
    for item in (candidate, *candidate.parents):
        try:
            info = os.stat(item)
        except (OSError, ValueError):
            continue
        if any((info.st_dev, info.st_ino) == (target.st_dev, target.st_ino) for target in targets):
            return True
    return False


def mail_folders() -> list[Path]:
    """The folders `--save` must never write into: Mail's, and the one MailCTL reads."""
    from ..paths import mail_root

    return [Path.home() / "Library" / "Mail", mail_root()]


def remove_tree_at(parent_fd: int, name: str) -> None:
    """Remove folder `name` inside `parent_fd`. rmtree with a descriptor never follows links."""
    try:
        info = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(name, dir_fd=parent_fd, ignore_errors=True)
    else:
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            pass


def entry_age(dir_fd: int, name: str) -> float:
    try:
        return time.time() - os.lstat(name, dir_fd=dir_fd).st_mtime
    except OSError:
        return 0.0
