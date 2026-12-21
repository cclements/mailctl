"""Optional MailCTL FTS5 body index. Never required by default search."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from ..paths import body_index_path
from . import safefs
from .emlx import body_text, parse_emlx_path
from .errors import EngineError
from .locator import locate_emlx

INDEX_MODE = 0o600
# PRAGMA application_id of every index MailCTL makes: "MCTL". The engine writes
# the index with Full Disk Access, so it opens only a file that is its own.
APPLICATION_ID = 0x4D43544C
_SIDE_FILES = ("-journal", "-wal", "-shm")
# What an index made before APPLICATION_ID existed holds: these tables, plus
# FTS5's own tables for `bodies`.
_LEGACY_TABLES = frozenset({"meta", "files", "bodies"})
_UNAVAILABLE = "body_index_unavailable"
_DROP_FIX = "Run `mailctl index drop`, then `mailctl index build`."
# A build saves its work this often, so a run that is cut off keeps it.
COMMIT_EVERY = 2000


def _refuse(message: str, path: Path) -> EngineError:
    return EngineError(f"{message}: {path}", code=_UNAVAILABLE, fix=_DROP_FIX)


def _checked_file(path: Path, *, create: bool) -> os.stat_result:
    """Check the index file before SQLite opens it by name, and return its identity.

    The folder is reached without following links, a new file is made here
    with O_EXCL and mode 0600, and an existing one must be a plain file of
    this user's with one name. A link at the journal, WAL or shared-memory
    name is refused too, since SQLite writes those beside the file.
    """
    try:
        dir_fd = safefs.open_private_dir(path.parent, create=create)
    except FileNotFoundError as exc:
        raise _refuse("The body index does not exist", path) from exc
    except EngineError as exc:
        raise EngineError(str(exc), code=_UNAVAILABLE, fix=_DROP_FIX) from exc
    try:
        for suffix in _SIDE_FILES:
            if not safefs.side_file_is_safe(dir_fd, path.name + suffix):
                raise _refuse("A file beside the body index is a link", Path(str(path) + suffix))
        flags = os.O_RDONLY | os.O_NOFOLLOW | ((os.O_CREAT | os.O_EXCL) if create else 0)
        try:
            fd = os.open(path.name, flags, INDEX_MODE, dir_fd=dir_fd)
        except FileNotFoundError as exc:
            raise _refuse("The body index does not exist", path) from exc
        except FileExistsError as exc:
            raise _refuse("The body index appeared while it was being made", path) from exc
        except OSError as exc:  # ELOOP: a link
            raise _refuse("The body index is a link, not MailCTL's file", path) from exc
        try:
            info = os.fstat(fd)
            safefs.check_own_file(info, path, code=_UNAVAILABLE)
            if info.st_mode & 0o077:
                os.fchmod(fd, INDEX_MODE)  # An index made before 0600 was the rule.
        finally:
            os.close(fd)
        return info
    finally:
        os.close(dir_fd)


def _is_mailctl_index(conn: sqlite3.Connection) -> bool:
    """MailCTL's own index: its application id, an empty file, or an index made before the id."""
    if int(conn.execute("PRAGMA application_id").fetchone()[0]) == APPLICATION_ID:
        return True
    if int(conn.execute("PRAGMA page_count").fetchone()[0]) == 0:
        return True
    names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    own = {name for name in names if name in _LEGACY_TABLES or name.startswith("bodies_")}
    if "meta" not in names or names != own:
        return False
    keys = {str(row[0]) for row in conn.execute("SELECT key FROM meta")}
    return bool(keys & {"mailRoot", "storeUUID", "writeGeneration"})


def _connect(
    path: Path, *, writable: bool, create: bool = False, immutable: bool = False,
) -> sqlite3.Connection:
    path = Path(os.path.abspath(path))
    if not create and not immutable and os.path.lexists(f"{path}-journal"):
        # A build that was killed leaves its journal, and the first read of a
        # writable connection rolls the file back to its last save. Make sure
        # the file is MailCTL's first, reading it as it is (`immutable` leaves
        # the journal alone), then let a writable connection roll it back.
        _connect(path, writable=False, immutable=True).close()
        if not writable:
            _connect(path, writable=True).close()
    expected = _checked_file(path, create=create)
    if writable:
        conn = sqlite3.connect(str(path))
    else:
        conn = sqlite3.connect(path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro"), uri=True)
    try:
        conn.row_factory = sqlite3.Row
        # SQLite opens the file by name. Make sure the file it has is the one
        # checked above, and that it is MailCTL's, before anything is written.
        conn.execute("PRAGMA schema_version").fetchone()
        after = os.stat(path)
        opened = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
        if (after.st_dev, after.st_ino) != (expected.st_dev, expected.st_ino) or (
            os.path.realpath(opened) != os.path.realpath(path)
        ):
            raise _refuse("The body index changed while it was being opened", path)
        if not _is_mailctl_index(conn):
            raise _refuse("This file is not MailCTL's body index", path)
    except BaseException:
        conn.close()
        raise
    return conn


def fts5_available() -> bool:
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
        conn.close()
        return True
    except sqlite3.OperationalError:
        return False


class BodyIndex:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else body_index_path()

    def exists(self) -> bool:
        # lexists: a link planted here still counts, and is refused on open.
        return os.path.lexists(self.path)

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, mtime REAL, size INTEGER)"
        )
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS bodies USING fts5(id UNINDEXED, text)")

    def _get_meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        try:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
        except sqlite3.Error:
            return {}
        return {str(row["key"]): str(row["value"]) for row in rows}

    def _set_meta(self, conn: sqlite3.Connection, values: dict[str, Any]) -> None:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def status(self, store: Any | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": str(self.path),
            "exists": self.exists(),
            "current": False,
            "complete": False,
            "count": 0,
            "fts5": fts5_available(),
            "writeGeneration": None,
            "mailRoot": None,
        }
        if not self.exists():
            payload["index"] = "absent"
            return payload
        try:
            conn = _connect(self.path, writable=False)
        except (sqlite3.Error, EngineError) as exc:
            payload["index"] = "error"
            payload["error"] = str(exc)
            return payload
        try:
            meta = self._get_meta(conn)
            try:
                payload["count"] = int(conn.execute("SELECT count(*) FROM files").fetchone()[0])
            except sqlite3.Error:
                payload["count"] = 0
            payload["writeGeneration"] = _as_int(meta.get("writeGeneration"))
            payload["mailRoot"] = meta.get("mailRoot")
            # An index from before this key existed was always saved whole.
            payload["complete"] = meta.get("complete", "1") == "1"
            if store is not None:
                current = (
                    str(payload["writeGeneration"]) == str(store.schema.write_generation)
                    and meta.get("mailRoot") == str(store.mail_root)
                    and meta.get("storeUUID") == (store.schema.uuid or "")
                )
                payload["current"] = bool(current)
            else:
                payload["current"] = False
            if not payload["complete"]:
                payload["current"] = False
                payload["index"] = "incomplete"
            else:
                payload["index"] = "ready" if payload["current"] else "stale"
        finally:
            conn.close()
        return payload

    def is_current(self, store: Any) -> bool:
        return bool(self.status(store).get("current"))

    def drop(self) -> dict[str, Any]:
        # unlink removes a link itself, never what it points at.
        for suffix in ("", *_SIDE_FILES):
            target = Path(str(self.path) + suffix)
            if os.path.lexists(target):
                target.unlink()
        return {"status": "ok", "index": "absent", "path": str(self.path)}

    def search_ids(
        self, terms: Iterable[str], *, limit: int = 500,
        message_ids: list[int] | None = None, excluded: Iterable[str] = (),
    ) -> list[int]:
        """Search indexed bodies, restricting candidates before applying the limit."""
        if message_ids == []:
            return []
        if not self.exists() or not fts5_available():
            raise EngineError("Body index is unavailable; rebuild it or scan local bodies", code="body_index_unavailable")
        match = _fts_query(list(terms))
        excluded_match = " OR ".join(_fts_query([term]) for term in excluded if term.strip())
        if not match and not excluded_match:
            return []
        where: list[str] = []
        params: list[Any] = []
        if match:
            where.append("bodies MATCH ?")
            params.append(match)
        if excluded_match:
            where.append("rowid NOT IN (SELECT rowid FROM bodies WHERE bodies MATCH ?)")
            params.append(excluded_match)
        if message_ids is not None:
            where.append(f"CAST(id AS INTEGER) IN ({','.join('?' for _ in message_ids)})")
            params.extend(message_ids)
        conn = None
        try:
            conn = _connect(self.path, writable=False)
            result = conn.execute(
                f"SELECT id FROM bodies WHERE {' AND '.join(where)} LIMIT ?",
                [*params, limit],
            ).fetchall()
            return [int(row["id"]) for row in result]
        except sqlite3.Error as exc:
            raise EngineError("Body index could not be read; rebuild it or scan local bodies", code="body_index_unavailable") from exc
        finally:
            if conn is not None:
                conn.close()

    def build(self, store: Any, *, incremental: bool = False, seconds: float | None = None) -> dict[str, Any]:
        """Index every message body Mail has on disk, saving every COMMIT_EVERY messages.

        With `seconds`, stop after about that long and save: the result has
        `complete: false`, and `update` carries on from there. The index counts
        as current only once a pass has finished.
        """
        started = time.monotonic()
        if not fts5_available():
            raise EngineError("FTS5 is not available in this Python sqlite3", code="body_index_unavailable")
        conn = _connect(self.path, writable=True, create=not os.path.lexists(self.path))
        try:
            conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            self._ensure_schema(conn)
            meta = self._get_meta(conn)
            store_uuid = store.schema.uuid or ""
            if meta.get("storeUUID") != store_uuid or meta.get("mailRoot") != str(store.mail_root):
                incremental = False
            existing: dict[int, tuple[float, int]] = {}
            if incremental:
                for row in conn.execute("SELECT id, mtime, size FROM files"):
                    existing[int(row["id"])] = (float(row["mtime"] or 0), int(row["size"] or 0))
            else:
                conn.execute("DELETE FROM files")
                conn.execute("DELETE FROM bodies")
            # Saved first, so a run cut off later resumes instead of starting over.
            self._set_meta(conn, {"mailRoot": str(store.mail_root), "storeUUID": store_uuid, "complete": 0})
            conn.commit()
            mailboxes = {
                int(row["id"]): row["url"]
                for row in store.execute("SELECT ROWID AS id, url FROM mailboxes")
            }
            rows = store.execute(
                "SELECT ROWID AS id, mailbox FROM messages WHERE deleted = 0"
            ).fetchall()
            built = 0
            skipped = 0
            complete = True
            available: set[int] = set()
            for row in rows:
                if seconds is not None and time.monotonic() - started > seconds:
                    complete = False
                    break
                rowid = int(row["id"])
                url = mailboxes.get(int(row["mailbox"]))
                if not url:
                    skipped += 1
                    continue
                location = locate_emlx(store.mail_root, url, store_uuid, rowid)
                if location is None:
                    skipped += 1
                    continue
                try:
                    stat = location.path.stat()
                except OSError:
                    skipped += 1
                    continue
                available.add(rowid)
                if incremental and rowid in existing:
                    mtime, size = existing[rowid]
                    if mtime == stat.st_mtime and size == stat.st_size:
                        continue
                    conn.execute("DELETE FROM files WHERE id = ?", (rowid,))
                    conn.execute("DELETE FROM bodies WHERE id = ?", (rowid,))
                try:
                    parsed = parse_emlx_path(location.path, kind=location.kind)
                    text, _fmt, _urls = body_text(parsed.message)
                except Exception:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO files(id, mtime, size) VALUES (?, ?, ?)",
                    (rowid, stat.st_mtime, stat.st_size),
                )
                conn.execute("INSERT INTO bodies(id, text) VALUES (?, ?)", (rowid, text))
                built += 1
                if built % COMMIT_EVERY == 0:
                    conn.commit()
            if complete:
                # Removed messages and evicted downloads must not survive an
                # update. Only a whole pass knows which those are.
                # FTS5 scans every row to match `id`, so delete in batches, not
                # one scan per message: archiving moves thousands at once.
                gone = sorted(existing.keys() - available)
                for start in range(0, len(gone), 500):
                    batch = gone[start:start + 500]
                    marks = ",".join("?" * len(batch))
                    conn.execute(f"DELETE FROM files WHERE id IN ({marks})", batch)
                    conn.execute(f"DELETE FROM bodies WHERE id IN ({marks})", batch)
                generation = store.schema.write_generation
                self._set_meta(conn, {"writeGeneration": "" if generation is None else generation, "complete": 1})
            conn.commit()
        finally:
            conn.close()
        payload = self.status(store)
        payload["status"] = "ok"
        payload["built"] = built
        payload["skipped"] = skipped
        payload["incremental"] = incremental
        return payload

    def update(self, store: Any, *, seconds: float | None = None) -> dict[str, Any]:
        return self.build(store, incremental=self.exists(), seconds=seconds)


def _as_int(value: Any) -> int | None:
    if value in (None, "", "None"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fts_query(terms: list[str]) -> str:
    parts: list[str] = []
    for term in terms:
        cleaned = term.replace('"', " ").strip()
        if not cleaned:
            continue
        parts.append('"' + cleaned.replace('"', "") + '"')
    return " AND ".join(parts)
