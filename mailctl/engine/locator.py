"""Mailbox URL → on-disk .mbox tree → emlx / Attachments."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class MailboxURL:
    raw: str
    scheme: str
    account: str
    segments: tuple[str, ...]

    @property
    def path(self) -> str:
        return "/".join(self.segments)

    @property
    def name(self) -> str:
        if not self.segments:
            return ""
        return self.segments[-1]


@dataclass(frozen=True)
class EmlxLocation:
    path: Path
    kind: str


def parse_mailbox_url(url: str) -> MailboxURL:
    # urlsplit, not urlparse: urlparse cuts an `imap` path at `;` (`Notes; Q1`).
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    account = unquote(parsed.netloc or parsed.hostname or "")
    raw_path = parsed.path or ""
    parts = tuple(unquote(part) for part in raw_path.split("/") if part)
    return MailboxURL(raw=url, scheme=scheme, account=account, segments=parts)


def digit_dirs(rowid: int) -> tuple[str, ...]:
    """Reversed decimal digits of N//1000; empty when N < 1000."""
    n = int(rowid) // 1000
    if n <= 0:
        return ()
    return tuple(str(n)[::-1])


def _safe_segment(segment: str, url: str) -> str:
    """One folder name from a mailbox URL. A name that would climb out of the
    Mail folder (`..`, an encoded `/`, a NUL) is refused, not followed."""
    if segment in ("", ".", "..") or "/" in segment or "\x00" in segment:
        raise ValueError(f"mailbox URL names a path outside the Mail folder: {url!r}")
    return segment


def mbox_path(mail_root: Path | str, url: str) -> Path:
    """The folder of the mailbox at `url`, always inside `mail_root`.

    Raises ValueError for a URL whose account or mailbox names would lead
    elsewhere, such as `imap://<account>/..%2F..%2Foutside`.
    """
    parsed = parse_mailbox_url(url)
    root = Path(mail_root)
    current = root / _safe_segment(parsed.account, url) if parsed.account else root
    for segment in parsed.segments:
        current = current / f"{_safe_segment(segment, url)}.mbox"
    base = os.path.normpath(os.path.abspath(root))
    if os.path.commonpath([base, os.path.normpath(os.path.abspath(current))]) != base:
        raise ValueError(f"mailbox URL names a path outside the Mail folder: {url!r}")
    return current


def data_dir(mail_root: Path | str, url: str, store_uuid: str, rowid: int) -> Path:
    base = mbox_path(mail_root, url) / store_uuid / "Data"
    digits = digit_dirs(rowid)
    return base.joinpath(*digits) if digits else base


def messages_dir(mail_root: Path | str, url: str, store_uuid: str, rowid: int) -> Path:
    return data_dir(mail_root, url, store_uuid, rowid) / "Messages"


def attachments_dir(mail_root: Path | str, url: str, store_uuid: str, rowid: int) -> Path:
    return data_dir(mail_root, url, store_uuid, rowid) / "Attachments" / str(int(rowid))


def candidate_emlx_paths(messages: Path, rowid: int) -> list[tuple[Path, str]]:
    n = int(rowid)
    return [
        (messages / f"{n}.emlx", "emlx"),
        (messages / f"{n}.partial.emlx", "partial.emlx"),
        (messages / f"{n}.emlxpart", "emlxpart"),
    ]


def locate_emlx(
    mail_root: Path | str,
    url: str,
    store_uuid: str,
    rowid: int,
) -> EmlxLocation | None:
    try:
        messages = messages_dir(mail_root, url, store_uuid, rowid)
    except ValueError:
        return None
    for path, kind in candidate_emlx_paths(messages, rowid):
        try:
            if path.is_file():
                return EmlxLocation(path=path, kind=kind)
        except (OSError, ValueError):
            continue
    return None


def locate_attachment(
    mail_root: Path | str,
    url: str,
    store_uuid: str,
    rowid: int,
    attachment_id: str,
    filename: str | None = None,
) -> Path | None:
    """The file Mail saved for one attachment, or None.

    The id and file name come from the message, so from its sender: a name
    too long for the disk, or one holding a NUL, finds nothing rather than
    failing the read.
    """
    try:
        return _locate_attachment(mail_root, url, store_uuid, rowid, attachment_id, filename)
    except (OSError, ValueError):
        return None


def _locate_attachment(
    mail_root: Path | str,
    url: str,
    store_uuid: str,
    rowid: int,
    attachment_id: str,
    filename: str | None,
) -> Path | None:
    root = attachments_dir(mail_root, url, store_uuid, rowid).resolve()
    folder = (root / attachment_id).resolve()
    if not folder.is_relative_to(root):
        return None
    if not folder.is_dir():
        return None
    if filename:
        try:
            target = folder / filename
            if target.resolve().is_relative_to(folder) and target.is_file():
                return target
        except (OSError, ValueError):
            pass
    files = [p for p in folder.iterdir() if p.resolve().is_relative_to(folder) and p.is_file() and not p.name.startswith(".")]
    if len(files) == 1:
        return files[0]
    if filename:
        lowered = filename.lower()
        for path in files:
            if path.name.lower() == lowered:
                return path
    return files[0] if files else None
