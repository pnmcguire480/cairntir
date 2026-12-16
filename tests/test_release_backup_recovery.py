"""Recovery checks for corrupted databases, stale coordinators and safe retention."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cairntir import backups
from cairntir.errors import BackupError, MemoryStoreError
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import (
    DrawerStore,
    backup_database,
    inspect_database_integrity,
    reindex_database,
)
from cairntir.memory.taxonomy import Drawer


@pytest.fixture
def configured(tmp_path):
    source = (tmp_path / "source.db").resolve()
    with DrawerStore(source, HashEmbeddingProvider(dimension=32)) as store:
        store.add(Drawer(wing="release", room="evidence", content="Verified before backup."))
    backups.configure(source, tmp_path / "copies")
    return source


def _publish(source, state, when):
    return backups._publish_snapshot(source, state, when, time.monotonic() + 15)


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        (
            "CREATE TABLE broken(x INTEGER CHECK (x>0)); "
            "PRAGMA ignore_check_constraints=ON; INSERT INTO broken VALUES(-1)",
            "integrity check failed",
        ),
        (
            "CREATE TABLE broken(x INTEGER REFERENCES drawers(id)); "
            "PRAGMA foreign_keys=OFF; INSERT INTO broken VALUES(9999)",
            "foreign-key check failed",
        ),
    ],
)
def test_corruption_cannot_replace_the_last_restorable_snapshot(
    configured, tmp_path, damage, reason
):
    source = configured
    state = backups._load(source)
    first = _publish(source, state, datetime.now(UTC))
    archive = Path(first["path"])
    before = set(archive.parent.parent.iterdir())
    with closing(sqlite3.connect(source)) as db:
        db.executescript(damage)
        assert (
            db.execute("PRAGMA foreign_key_check").fetchall()
            or db.execute("SELECT x FROM broken WHERE x <= 0").fetchall()
        )
    with pytest.raises(BackupError, match=reason):
        _publish(source, state, datetime.now(UTC))
    assert set(archive.parent.parent.iterdir()) == before
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == first["sha256"]
    restored = backup_database(archive, tmp_path / "restored.db")
    assert inspect_database_integrity(restored).ok
    with DrawerStore(restored, HashEmbeddingProvider(dimension=32)) as store:
        assert store.search("Verified before backup.")[0][0].content == "Verified before backup."


@pytest.mark.parametrize("race", ["disable", "another-writer"])
def test_due_check_is_repeated_after_exclusive_lock(configured, race, monkeypatch):
    original_load = backups._load
    first_read = True

    def read_then_compete(source):
        nonlocal first_read
        stale = original_load(source)
        if first_read:
            first_read = False
            if race == "disable":
                backups.disable(source)
            else:
                assert backups.run(source)["status"] == "created"
        return stale

    monkeypatch.setattr(backups, "_load", read_then_compete)
    result = backups.run(configured, force=False)
    expected = "disabled" if race == "disable" else "not_due"
    assert result["status"] == expected
    state = original_load(configured)
    assert len(state["snapshots"]) == (0 if race == "disable" else 1)
    files = list(backups._namespace(state).rglob("snapshot.db"))
    assert files == [Path(item["path"]) for item in state["snapshots"]]


def test_disabled_unconfigured_policy_never_creates_files(tmp_path):
    source = tmp_path / "missing" / "store.db"
    assert not backups.disable(source)["enabled"]
    with pytest.raises(BackupError, match="force must be a boolean"):
        backups.run(source, force="false")
    assert not source.parent.exists()
    with backups._lock(source, create=False) as acquired:
        assert not acquired
    with (
        pytest.raises(BackupError, match="directory is unavailable"),
        backups._lock(source, create=True),
    ):
        pytest.fail("missing lock directory was treated as a successful acquisition")
    assert not source.parent.exists()


def test_configuration_unavailable_when_parent_or_lock_is_occupied(tmp_path):
    blocked = tmp_path / "occupied"
    blocked.write_bytes(b"unrelated file")
    with pytest.raises(BackupError, match="configuration directory"):
        backups.configure(blocked / "store.db", tmp_path / "backups")
    assert blocked.read_bytes() == b"unrelated file"
    source = tmp_path / "store.db"
    manifest, lock = backups._paths(source)
    lock.mkdir()
    with pytest.raises(BackupError, match="cannot open backup coordination lock"):
        backups.configure(source, tmp_path / "backups")
    assert not manifest.exists() and lock.is_dir()


def test_unreadable_source_error_preserves_existing_policy(configured, monkeypatch):
    before = backups.status(configured)
    resolve = Path.resolve

    def inaccessible(path, *args, **kwargs):
        if path == configured:
            raise PermissionError("offline source")
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", inaccessible)
        with pytest.raises(BackupError, match="resolve backup source"):
            backups.disable(configured)
    assert backups.status(configured) == before


def test_cold_snapshot_deadline_does_not_publish_partial_archive(configured):
    state = backups._load(configured)
    first = _publish(configured, state, datetime.now(UTC))
    namespace = backups._namespace(state)
    before = set(namespace.iterdir())
    with pytest.raises(BackupError, match="time limit"):
        backups._publish_snapshot(configured, state, datetime.now(UTC), time.monotonic() - 1)
    assert set(namespace.iterdir()) == before
    assert backups._verified(first, state, time.monotonic() + 10)


def test_failed_retention_delete_is_retryable_and_ignores_relocated_archive(
    configured, tmp_path, monkeypatch
):
    state = backups._load(configured)
    now = datetime(2026, 10, 1, tzinfo=UTC)
    early, later, relocated = [
        _publish(configured, state, now - timedelta(days=28, hours=n)) for n in (2, 1, 0)
    ]
    outside = tmp_path / "unmanaged"
    Path(relocated["path"]).parent.rename(outside)
    relocated["path"] = str(outside / "snapshot.db")
    state["snapshots"] = [early, later, relocated]
    unlink = Path.unlink

    def deny_oldest(path, *args, **kwargs):
        if path == Path(early["path"]):
            raise PermissionError("archive in use")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_oldest)
        with pytest.warns(backups.BackupWarning, match="retention.*archive in use"):
            backups._prune(state, now, time.monotonic() + 10)
    assert state["snapshots"] == [early, later, relocated]
    assert all(Path(item["path"]).is_file() for item in state["snapshots"])
    backups._prune(state, now, time.monotonic() + 10)
    assert state["snapshots"] == [later, relocated]
    assert not Path(early["path"]).exists()
    for item in (later, relocated):
        assert hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() == item["sha256"]


def test_claim_cleanup_error_warns_without_discarding_valid_snapshot(configured, monkeypatch):
    state = backups._load(configured)
    unlink = Path.unlink

    def deny_claim_cleanup(path, *args, **kwargs):
        if path.name.startswith(".partial-") and path.suffix == ".lock":
            raise PermissionError("claim still open")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_claim_cleanup)
        with pytest.warns(backups.BackupWarning, match="claim cleanup deferred"):
            item = _publish(configured, state, datetime.now(UTC))
    assert backups._verified(item, state, time.monotonic() + 10)
    (orphan,) = backups._namespace(state).glob(".partial-*.lock")
    assert orphan.is_file()
    latest = _publish(configured, state, datetime.now(UTC))
    assert item["path"] != latest["path"]
    assert backups._verified(latest, state, time.monotonic() + 10)


def test_corrupt_header_cannot_be_checkpointed_or_backed_up(tmp_path):
    source = tmp_path / "source.db"
    original = b"invalid SQLite header" * 250
    source.write_bytes(original)
    with pytest.raises(MemoryStoreError, match="checkpoint"):
        reindex_database(source, HashEmbeddingProvider(dimension=32))
    with pytest.raises(MemoryStoreError, match="failed to back up"):
        backup_database(source, tmp_path / "destination.db")
    assert source.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp*"))
    with pytest.raises(MemoryStoreError, match="failed to open read-only"):
        DrawerStore(source, HashEmbeddingProvider(dimension=32), read_only=True)
    assert source.read_bytes() == original
