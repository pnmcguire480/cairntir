"""Regression coverage for the offline reindex maintenance window and diagnostics."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cairntir.cli import app
from cairntir.errors import EmbeddingError, MemoryStoreError
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import (
    DrawerStore,
    inspect_database_integrity,
    inspect_embedding_space,
    reindex_database,
)
from cairntir.memory.taxonomy import Drawer
from cairntir.reindex_progress import ReindexProgress


def seed(home: Path, count: int = 1) -> Path:
    db = home / "cairntir.db"
    with DrawerStore(db, HashEmbeddingProvider(dimension=32)) as store:
        for i in range(count):
            store.add(Drawer(wing="pilot", room="test", content=f"private drawer {i}"))
    return db


def test_cold_store_is_portable_and_independent_of_other_store_leases(tmp_path: Path) -> None:
    original = seed(tmp_path)
    assert {p.name for p in tmp_path.iterdir() if p.is_file()} == {original.name}
    copy = tmp_path / "standalone" / "copy.db"
    copy.parent.mkdir()
    copy.write_bytes(original.read_bytes())
    provider = HashEmbeddingProvider(dimension=32)
    with DrawerStore(copy, provider, read_only=True) as snapshot:
        assert snapshot.get(1).content == "private drawer 0"
    assert list(copy.parent.iterdir()) == [copy]
    second = original.with_name("other.db")
    second.write_bytes(copy.read_bytes())
    with DrawerStore(original, provider):
        assert reindex_database(second, provider).drawer_count == 1
        with pytest.raises(MemoryStoreError, match="maintenance"):
            reindex_database(original, provider)


def test_active_clients_refuse_maintenance_before_backup_and_retry(
    tmp_cairntir_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = seed(tmp_cairntir_home)
    backup = db.with_name("before.db")
    provider = HashEmbeddingProvider(dimension=32)
    monkeypatch.setattr("cairntir.cli.production_embedding_provider", lambda: provider)
    args = ["reindex", "--yes", "--backup", str(backup)]
    with DrawerStore(db, provider), DrawerStore(db, provider):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1
        assert "maintenance" in result.output and "stop" in result.output.lower()
        assert not backup.exists()
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert inspect_database_integrity(db).ok
    with DrawerStore(backup, provider) as original, DrawerStore(db, provider) as current:
        assert original.get(1).content == current.get(1).content == "private drawer 0"


def test_restarting_client_and_second_rebuild_refused_during_embedding(
    tmp_cairntir_home: Path,
) -> None:
    db = seed(tmp_cairntir_home)
    code = """
import sys
from pathlib import Path
from cairntir.errors import MemoryStoreError
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore

try:
    with DrawerStore(Path(sys.argv[1]), HashEmbeddingProvider(dimension=32)):
        sys.exit("unexpectedly opened the live store")
except MemoryStoreError as error:
    print(error)
"""

    class Paused(HashEmbeddingProvider):
        attempted = False

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            if not self.attempted:
                self.attempted = True
                client = subprocess.run(  # noqa: S603 - fixed interpreter and isolated fixture
                    [sys.executable, "-c", code, str(db)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert client.returncode == 0, client.stderr
                assert "maintenance" in client.stdout and "private drawer" not in client.stdout
                with pytest.raises(MemoryStoreError, match="maintenance"):
                    inspect_embedding_space(db, HashEmbeddingProvider(dimension=32))
                with pytest.raises(MemoryStoreError, match="maintenance"):
                    inspect_database_integrity(db)
                with pytest.raises(MemoryStoreError, match="maintenance"):
                    reindex_database(db, HashEmbeddingProvider(dimension=32))
            return super().embed(texts)

    provider = Paused(dimension=64)
    assert reindex_database(db, provider).drawer_count == 1
    assert provider.attempted
    with DrawerStore(db, provider) as reopened:
        assert reopened.get(1).content == "private drawer 0"
        assert reopened.embedding_status().verified


def test_process_death_releases_maintenance_without_deleting_a_lock(
    tmp_cairntir_home: Path,
) -> None:
    db = seed(tmp_cairntir_home)
    code = """
import os, sys
from pathlib import Path
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import reindex_database

class Interrupted(HashEmbeddingProvider):
    def embed(self, texts):
        os._exit(17)

reindex_database(Path(sys.argv[1]), Interrupted(dimension=64))
"""
    child = subprocess.run(  # noqa: S603 - fixed interpreter and isolated fixture
        [sys.executable, "-c", code, str(db)], capture_output=True, timeout=30
    )
    assert child.returncode == 17, child.stderr
    assert inspect_database_integrity(db).ok
    with DrawerStore(db, HashEmbeddingProvider(dimension=32)) as store:
        assert store.get(1).content == "private drawer 0"
        assert store.embedding_status().verified
    assert reindex_database(db, HashEmbeddingProvider(dimension=64)).dimension == 64
    assert not list(db.parent.glob("*.tmp*"))


def test_bounded_flushed_progress_for_slow_provider(
    tmp_cairntir_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = seed(tmp_cairntir_home, 51)

    class Slow(HashEmbeddingProvider):
        first = True

        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            if self.first:
                self.first = False
                time.sleep(0.08)
                assert b"embedding" in sys.stderr.buffer.getvalue()  # type: ignore[attr-defined]
            return super().embed(texts)

    monkeypatch.setattr("cairntir.cli.production_embedding_provider", lambda: Slow(dimension=32))
    result = CliRunner().invoke(app, ["reindex", "--yes", "--batch-size", "1"])
    assert result.exit_code == 0, result.output
    lines = [line for line in result.stderr.splitlines() if line.startswith("reindex:")]
    for phase in ("preflight", "backup", "embedding", "validation", "replacement", "complete"):
        assert any(phase in line for line in lines)
    assert len(lines) < 35
    assert "51/51 drawers" in result.stderr and "elapsed" in result.stderr
    assert "private drawer" not in result.output and "\r" not in result.stderr
    assert "drawers:     51" in result.stdout
    assert inspect_database_integrity(db).ok


def test_progress_reports_liveness_while_model_is_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cairntir.reindex_progress._HEARTBEAT_SECONDS", 0.03)
    live = threading.Event()
    lines: list[str] = []

    def emit(message: str) -> None:
        lines.append(message)
        if len(lines) > 1:
            live.set()

    progress = ReindexProgress(emit)
    with progress.monitor():
        progress.update("preflight")
        assert live.wait(timeout=5)
    assert all("preflight" in line and "elapsed" in line for line in lines)
    assert not any(t.name == "reindex-progress" for t in threading.enumerate())


def test_failure_names_phase_and_releases_lease(
    tmp_cairntir_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = seed(tmp_cairntir_home)

    class Failure(HashEmbeddingProvider):
        def embed(self, texts: Sequence[str]) -> list[list[float]]:
            raise EmbeddingError("provider unavailable")

    monkeypatch.setattr("cairntir.cli.production_embedding_provider", lambda: Failure(dimension=32))
    result = CliRunner().invoke(app, ["reindex", "--yes"])
    assert result.exit_code == 1
    assert "failed during embedding" in result.output and "retry" in result.output.lower()
    assert "private drawer" not in result.output
    assert inspect_database_integrity(db).ok
    assert reindex_database(db, HashEmbeddingProvider(dimension=32)).drawer_count == 1
