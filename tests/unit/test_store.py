from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from mailctl.engine.errors import EngineError
from mailctl.engine.store import (
    EnvelopeStore,
    cache_key,
    clone_index,
    connect_live,
    is_locked,
    sqlite_uri,
)
from tests.unit.conftest import make_v10


def test_opens_readonly_and_query_only(mail_env):
    store = EnvelopeStore.open(mail_env)
    try:
        row = store.execute("PRAGMA query_only").fetchone()
        assert int(row[0]) == 1
        assert store.source == "live"
        assert store.meta()["source"] == "live"
        assert store.meta()["writeGeneration"] == 42
        with pytest.raises(sqlite3.OperationalError):
            store.execute("UPDATE properties SET value = 'x' WHERE key = 'version'")
    finally:
        store.close()


def test_schema_cache_keyed_by_path_mtime(mail_env):
    first = cache_key(mail_env / "MailData" / "Envelope Index")
    store = EnvelopeStore.open(mail_env)
    schema_a = store.schema
    schema_b = store.schema
    store.close()
    assert schema_a is schema_b
    assert first[0].endswith("Envelope Index")


def test_mailctl_mail_root_override(tmp_path, monkeypatch):
    v10 = make_v10(tmp_path)
    monkeypatch.setenv("MAILCTL_MAIL_ROOT", str(v10))
    store = EnvelopeStore.open()
    try:
        assert store.mail_root == v10
        assert store.execute("SELECT count(*) FROM messages").fetchone()[0] > 0
    finally:
        store.close()


def test_missing_index_errors(tmp_path):
    with pytest.raises(EngineError) as exc:
        EnvelopeStore.open(tmp_path / "missing")
    assert exc.value.code == "store_unreadable"


def test_tcc_denied_open_is_full_disk_access(mail_env):
    def boom(_path):
        raise sqlite3.OperationalError("unable to open database file")

    with patch("mailctl.engine.store.connect_live", side_effect=boom):
        with pytest.raises(EngineError) as exc:
            EnvelopeStore.open(mail_env)
    assert exc.value.code == "full_disk_access"
    assert exc.value.fix
    assert "MailCTL Capability Host" in str(exc.value)


def test_is_locked_detects_busy():
    assert is_locked(sqlite3.OperationalError("database is locked"))
    assert is_locked(sqlite3.OperationalError("database is busy"))
    assert not is_locked(sqlite3.OperationalError("no such table: x"))


def test_a_locked_database_is_read_from_a_snapshot(mail_env, tmp_path):
    """Really locked, not a patched open: the lock used to surface on the first
    query, outside the fallback, as an `internal` error."""
    live = mail_env / "MailData" / "Envelope Index"
    holder = sqlite3.connect(live, isolation_level=None)
    holder.execute("PRAGMA journal_mode = DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        store = EnvelopeStore.open(mail_env, snapshot_root=tmp_path / "snaps")
        try:
            assert store.meta()["source"] == "snapshot"
            assert store.execute("SELECT count(*) FROM messages").fetchone()[0] > 0
            snapshot_dir = store.snapshot_dir
        finally:
            store.close()
        assert snapshot_dir is not None and not snapshot_dir.exists()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    connect_live(live).close()  # The original is readable again.


def test_clone_index_copies_wal_siblings(mail_env, tmp_path):
    index = mail_env / "MailData" / "Envelope Index"
    (index.parent / "Envelope Index-wal").write_bytes(b"wal")
    (index.parent / "Envelope Index-shm").write_bytes(b"shm")
    dest = tmp_path / "clone"
    cloned = clone_index(index, dest)
    assert cloned.exists()
    assert (dest / "Envelope Index-wal").exists()
    assert not (dest / "Envelope Index-shm").exists()


def test_sqlite_uri_is_readonly(mail_env):
    uri = sqlite_uri(mail_env / "MailData" / "Envelope Index")
    assert uri.startswith("file:")
    assert "mode=ro" in uri
    assert "immutable" not in uri


def test_snapshot_reads_uncheckpointed_wal(tmp_path):
    from mailctl.engine.store import connect_readonly
    path = tmp_path / "Envelope Index"
    writer = sqlite3.connect(path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE messages(id)")
        writer.execute("INSERT INTO messages VALUES (123)")
        writer.commit()
        snapshot = connect_readonly(clone_index(path, tmp_path / "copy"))
        try:
            assert snapshot.execute("SELECT id FROM messages").fetchone()[0] == 123
            with pytest.raises(sqlite3.OperationalError):
                snapshot.execute("DELETE FROM messages")
        finally:
            snapshot.close()
    finally:
        writer.close()


def test_snapshot_refuses_a_database_changed_during_copy(tmp_path, monkeypatch):
    from mailctl.engine import store
    source = tmp_path / 'source'
    source.write_bytes(b'original')
    original_clone = store.clonefile
    def mutate(src, dest):
        original_clone(src, dest)
        source.write_bytes(b'changed while copying')
    monkeypatch.setattr(store, 'clonefile', mutate)
    with pytest.raises(store.EngineError, match='changed its database'):
        store.clone_index(source, tmp_path / 'snapshot')


# --- Snapshots left behind, and a planted link -----------

import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from mailctl.engine.store import SNAPSHOT_LOCK, sweep_snapshots

_REPO = Path(__file__).resolve().parents[2]

# Opens the store while the test holds Mail's database locked, so it reads a
# snapshot, says so, and waits to be killed.
_KILLED_READ = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mailctl.engine.store import EnvelopeStore
store = EnvelopeStore.open(Path(sys.argv[2]), snapshot_root=Path(sys.argv[3]))
print(store.source, flush=True)
time.sleep(60)
"""


def _lock(live: Path) -> sqlite3.Connection:
    holder = sqlite3.connect(live, isolation_level=None)
    holder.execute("PRAGMA journal_mode = DELETE")
    holder.execute("BEGIN EXCLUSIVE")
    return holder


def test_a_snapshot_left_by_a_killed_read_is_removed_by_the_next_read(mail_env, tmp_path):
    snaps = tmp_path / "snaps"
    holder = _lock(mail_env / "MailData" / "Envelope Index")
    try:
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", _KILLED_READ, str(_REPO), str(mail_env), str(snaps)],
            stdout=subprocess.PIPE, text=True,
        )
        try:
            assert child.stdout.readline().strip() == "snapshot"
            assert [p.name for p in snaps.iterdir()][0].startswith("snapshot-")
            # Still running: its lock keeps the folder.
            assert sweep_snapshots(snaps) == 0
        finally:
            child.send_signal(signal.SIGKILL)
            child.wait()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    with EnvelopeStore.open(mail_env, snapshot_root=snaps) as store:
        assert store.source == "live"
    assert list(snaps.iterdir()) == []


def test_a_running_snapshot_is_kept_and_an_old_unlocked_one_removed(tmp_path):
    snaps = tmp_path / "snaps"
    live = snaps / "snapshot-live"
    live.mkdir(parents=True)
    lock = os.open(live / SNAPSHOT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    legacy = snaps / "snapshot-legacy"
    legacy.mkdir()
    (legacy / "Envelope Index").write_bytes(b"copy")
    os.utime(legacy, (time.time() - 3600, time.time() - 3600))
    fresh = snaps / "snapshot-fresh"  # Being made right now: no lock file yet.
    fresh.mkdir()
    (snaps / "snapshot-link").symlink_to(tmp_path)
    try:
        assert sweep_snapshots(snaps) == 2
        assert sorted(p.name for p in snaps.iterdir()) == ["snapshot-fresh", "snapshot-live"]
        assert tmp_path.is_dir()
    finally:
        os.close(lock)


def test_a_snapshots_folder_that_is_a_link_is_refused(mail_env, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "snaps").symlink_to(elsewhere)
    holder = _lock(mail_env / "MailData" / "Envelope Index")
    try:
        with pytest.raises(EngineError) as raised:
            EnvelopeStore.open(mail_env, snapshot_root=tmp_path / "snaps")
        assert raised.value.code == "store_unreadable"
        assert "link" in str(raised.value)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert list(elsewhere.iterdir()) == []
