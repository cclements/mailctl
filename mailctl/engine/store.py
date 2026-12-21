"""Read-only Envelope Index access. Never writes the live store."""

from __future__ import annotations

import ctypes
import fcntl
import os
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Any

from ..paths import mail_root as default_mail_root
from ..paths import snapshots_dir
from . import safefs
from .errors import EngineError, full_disk_access_error
from .schema import SchemaInfo, inspect

SNAPSHOT_PREFIX = "snapshot-"
# Each snapshot folder holds this file, locked while its read runs. A folder
# whose lock can be taken belongs to a read that ended without cleaning up
# (the host kills a read at its deadline), and is removed.
SNAPSHOT_LOCK = ".lock"
# A snapshot folder with no lock file, from an older MailCTL, is removed once
# it is this old. Reads are stopped at 180 seconds.
SNAPSHOT_UNLOCKED_MAX_AGE = 600.0

_SCHEMA_CACHE: dict[tuple[Any, ...], SchemaInfo] = {}


def envelope_index_path(mail_root: Path | str | None = None) -> Path:
    root = Path(mail_root) if mail_root is not None else default_mail_root()
    return Path(root) / "MailData" / "Envelope Index"


def sqlite_uri(path: Path | str) -> str:
    """Read-only, and never immutable=1: that skips the WAL, losing what Mail has not checkpointed."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def is_locked(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def is_tcc_denied(exc: BaseException) -> bool:
    """SQLite/TCC denial when the Envelope Index exists but this process cannot open it."""

    text = str(exc).lower()
    return any(
        needle in text
        for needle in (
            "unable to open database file",
            "authorization denied",
            "not authorized",
            "operation not permitted",
            "permission denied",
        )
    )


def cache_key(path: Path) -> tuple[Any, ...]:
    resolved = path.resolve()
    try:
        stat = resolved.stat()
        mtime = stat.st_mtime
    except OSError:
        mtime = 0.0
    wal = resolved.parent / f"{resolved.name}-wal"
    try:
        wal_mtime = wal.stat().st_mtime
    except OSError:
        wal_mtime = 0.0
    return (str(resolved), mtime, wal_mtime)


def clonefile(src: Path, dst: Path) -> None:
    """APFS clonefile(2) with copy2 fallback. Destination parent must exist."""
    src_b = str(src).encode("utf-8")
    dst_b = str(dst).encode("utf-8")
    try:
        libc = ctypes.CDLL("/usr/lib/libc.dylib", use_errno=True)
        rc = libc.clonefile(src_b, dst_b, 0)
        if rc == 0:
            return
    except (OSError, AttributeError):
        pass
    shutil.copy2(src, dst)


_AT_FDCWD = -2  # macOS


def clonefile_at(src: Path, dir_fd: int, name: str) -> None:
    """Clone `src` to `name` inside the folder `dir_fd`, never through a link.

    clonefileat(2), else a copy into a file made with O_EXCL | O_NOFOLLOW.
    """
    try:
        libc = ctypes.CDLL("/usr/lib/libc.dylib", use_errno=True)
        rc = libc.clonefileat(_AT_FDCWD, str(src).encode("utf-8"), dir_fd, name.encode("utf-8"), 0)
        if rc == 0:
            return
    except (OSError, AttributeError):
        pass
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as output, open(src, "rb") as source:
        shutil.copyfileobj(source, output)


def connect_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(sqlite_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA busy_timeout = 300")
    return conn


def connect_live(path: Path) -> sqlite3.Connection:
    """Open the live Envelope Index. `EnvelopeStore.open` falls back to a snapshot when this is locked."""
    conn = connect_readonly(path)
    try:
        # Opening never touches the file, so SQLite reports a lock only on the
        # first read. Make that read here, where the fallback can catch it.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def clone_index(index_path: Path, dest_dir: Path, *, dir_fd: int | None = None) -> Path:
    """Copy Mail's database and its WAL into `dest_dir`.

    With `dir_fd`, a checked descriptor for `dest_dir`, the copies are made
    through it, so a folder swapped for a link cannot redirect them.
    """
    if dir_fd is None:
        dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "Envelope Index"
    sources = [index_path, index_path.with_name(index_path.name + "-wal")]
    def signature():
        result = []
        for path in sources:
            try:
                info = path.stat()
                result.append((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
            except FileNotFoundError:
                result.append(None)
        return result
    before = signature()
    if dir_fd is None:
        clonefile(index_path, dest)
        if before[1] is not None:
            clonefile(sources[1], dest_dir / "Envelope Index-wal")
    else:
        clonefile_at(index_path, dir_fd, dest.name)
        if before[1] is not None:
            clonefile_at(sources[1], dir_fd, "Envelope Index-wal")
    if signature() != before:
        raise EngineError("Mail changed its database during the snapshot; retry the read", code="store_unreadable")
    # SQLite rebuilds shared-memory bookkeeping for the copied database.
    return dest


def _snapshot_is_stale(base_fd: int, name: str) -> bool:
    """True when the read that made this snapshot folder has ended."""
    try:
        info = os.lstat(name, dir_fd=base_fd)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return True  # A link or a file: never MailCTL's.
    try:
        dir_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base_fd)
    except OSError:
        return False
    try:
        try:
            lock_fd = os.open(SNAPSHOT_LOCK, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return safefs.entry_age(base_fd, name) > SNAPSHOT_UNLOCKED_MAX_AGE
        except OSError:
            return True  # The lock is a link.
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False  # Its read is still running.
        finally:
            os.close(lock_fd)
        return True
    finally:
        os.close(dir_fd)


def sweep_snapshots(base: Path) -> int:
    """Remove snapshot folders that reads left behind; return how many.

    A read killed at its deadline never reaches `close`, and its copy of
    Mail's database would stay in the support folder, readable without Full
    Disk Access. A `snapshots` that is a link is left alone here and refused
    when a snapshot is needed.
    """
    try:
        base_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return 0
    removed = 0
    try:
        if os.fstat(base_fd).st_uid != os.getuid():
            return 0
        for name in os.listdir(base_fd):
            if name.startswith(SNAPSHOT_PREFIX) and _snapshot_is_stale(base_fd, name):
                safefs.remove_tree_at(base_fd, name)
                removed += 1
    finally:
        os.close(base_fd)
    return removed


class _Snapshot:
    """A private folder for one copy of Mail's database, locked while it is in use."""

    def __init__(self, base: Path) -> None:
        self.parent_fd = -1
        self.fd = -1
        self.lock_fd = -1
        support_fd = safefs.open_private_dir(base.parent)
        try:
            self.parent_fd = safefs.open_child_dir(support_fd, base.name, label=base)
        finally:
            os.close(support_fd)
        try:
            self.name, self.fd = safefs.make_temp_dir(self.parent_fd, SNAPSHOT_PREFIX)
            self.path = base / self.name
            lock_flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_EXLOCK", 0)
            self.lock_fd = os.open(SNAPSHOT_LOCK, lock_flags, 0o600, dir_fd=self.fd)
            if not getattr(os, "O_EXLOCK", 0):
                fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.remove()
            raise

    def verify(self) -> None:
        """The folder's name still leads to the folder this snapshot made."""
        named, held = os.stat(self.path), os.fstat(self.fd)
        if (named.st_dev, named.st_ino) != (held.st_dev, held.st_ino):
            raise safefs.unsafe("The snapshot folder changed while it was read", self.path)

    def remove(self) -> None:
        if self.parent_fd >= 0 and getattr(self, "name", None):
            safefs.remove_tree_at(self.parent_fd, self.name)
        for attr in ("lock_fd", "fd", "parent_fd"):
            fd = getattr(self, attr)
            if fd >= 0:
                os.close(fd)
                setattr(self, attr, -1)


class EnvelopeStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        path: Path,
        *,
        source: str,
        mail_root: Path,
        snapshot_dir: Path | None = None,
        schema: SchemaInfo | None = None,
        snapshot: _Snapshot | None = None,
    ) -> None:
        self.conn = conn
        self.path = Path(path)
        self.source = source
        self.mail_root = Path(mail_root)
        self.snapshot_dir = snapshot_dir
        self._snapshot = snapshot
        self._schema = schema

    def __enter__(self) -> EnvelopeStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None  # type: ignore[assignment]
        if self._snapshot is not None:
            self._snapshot.remove()
            self._snapshot = None
        elif self.snapshot_dir is not None:
            shutil.rmtree(self.snapshot_dir, ignore_errors=True)
        self.snapshot_dir = None

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        assert self.conn is not None
        return self.conn.execute(sql, params)

    @property
    def schema(self) -> SchemaInfo:
        if self._schema is None:
            key = cache_key(self.path if self.source == "live" else envelope_index_path(self.mail_root))
            cached = _SCHEMA_CACHE.get(key)
            if cached is not None:
                self._schema = cached
            else:
                target = envelope_index_path(self.mail_root) if self.source == "snapshot" else self.path
                info = inspect(self.conn, target, mail_root=self.mail_root, census=False)
                _SCHEMA_CACHE[key] = info
                self._schema = info
        return self._schema

    def refresh_schema(self, *, census: bool = False) -> SchemaInfo:
        info = inspect(self.conn, envelope_index_path(self.mail_root), mail_root=self.mail_root, census=census)
        if not census:
            _SCHEMA_CACHE[cache_key(envelope_index_path(self.mail_root))] = info
        self._schema = info
        return info

    def meta(self) -> dict[str, Any]:
        schema = self.schema
        return {
            "source": self.source,
            "writeGeneration": schema.write_generation,
            "storeUUID": schema.uuid,
            "schema": schema.schema_label,
        }

    @classmethod
    def open(
        cls,
        mail_root: Path | str | None = None,
        *,
        snapshot_root: Path | str | None = None,
    ) -> EnvelopeStore:
        root = Path(mail_root) if mail_root is not None else default_mail_root()
        index_path = envelope_index_path(root)
        base = Path(snapshot_root) if snapshot_root is not None else snapshots_dir()
        sweep_snapshots(base)
        if not index_path.exists():
            raise EngineError(
                f"Envelope Index not found: {index_path}",
                code="store_unreadable",
            )
        snapshot: _Snapshot | None = None
        try:
            conn = connect_live(index_path)
            source = "live"
        except sqlite3.OperationalError as exc:
            if is_tcc_denied(exc):
                raise full_disk_access_error() from exc
            if not is_locked(exc):
                raise EngineError(
                    f"Envelope Index is not readable: {exc}",
                    code="store_unreadable",
                ) from exc
            conn = None
            try:
                snapshot = _Snapshot(base)
                clone = clone_index(index_path, snapshot.path, dir_fd=snapshot.fd)
                conn = connect_readonly(clone)
                snapshot.verify()
                source = "snapshot"
            except Exception as clone_exc:
                if conn is not None:
                    conn.close()
                if snapshot is not None:
                    snapshot.remove()
                raise EngineError(
                    f"Envelope Index is busy and the snapshot fallback failed: {clone_exc}",
                    code="store_unreadable",
                ) from clone_exc
        except sqlite3.Error as exc:
            if is_tcc_denied(exc):
                raise full_disk_access_error() from exc
            raise EngineError(
                f"Envelope Index is not readable: {exc}",
                code="store_unreadable",
            ) from exc
        return cls(
            conn,
            index_path if snapshot is None else snapshot.path / "Envelope Index",
            source=source,
            mail_root=root,
            snapshot_dir=None if snapshot is None else snapshot.path,
            snapshot=snapshot,
        )


def open_store(mail_root: Path | str | None = None) -> EnvelopeStore:
    return EnvelopeStore.open(mail_root)
