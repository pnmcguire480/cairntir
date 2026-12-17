"""SQLite + sqlite-vec backed drawer store.

The store persists :class:`~cairntir.memory.taxonomy.Drawer` rows verbatim in
a regular SQLite table and mirrors their embeddings in a ``vec0`` virtual
table for fast k-nearest-neighbor search.

Every method raises :class:`~cairntir.errors.MemoryStoreError` on failure. Silent
swallowing of SQLite exceptions is explicitly banned.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import warnings
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import sqlite_vec

from cairntir.durability import (
    WorkflowExecution,
    WorkflowReceipt,
    WorkflowState,
    request_hash,
)
from cairntir.errors import (
    AnchorError,
    BackupError,
    ContentIntegrityError,
    EmbeddingError,
    EmbeddingSpaceError,
    IdempotencyConflictError,
    MemoryStoreError,
    ProvenanceError,
    WorkflowError,
)
from cairntir.memory.belief import rerank_results
from cairntir.memory.embeddings import embedding_space_id
from cairntir.memory.taxonomy import Drawer, Layer
from cairntir.provenance import TrustLevel, WriteProvenance, legacy_provenance

if TYPE_CHECKING:
    from cairntir.memory.embeddings import EmbeddingProvider


def _pack(vec: list[float]) -> bytes:
    """Pack a float vector into the little-endian float32 bytes sqlite-vec expects."""
    try:
        packed = struct.pack(f"{len(vec)}f", *vec)
    except (OverflowError, struct.error) as exc:
        raise EmbeddingSpaceError("embedding must contain representable float32 values") from exc
    stored = struct.unpack(f"{len(vec)}f", packed)
    if not all(math.isfinite(value) for value in stored) or not any(stored):
        raise EmbeddingSpaceError("embedding must have finite values and nonzero magnitude")
    return packed


def _embed_one(embedder: EmbeddingProvider, text: str) -> list[float]:
    vectors = embedder.embed([text])
    if len(vectors) != 1:
        raise EmbeddingSpaceError(f"embedder returned {len(vectors)} vectors for one input")
    return vectors[0]


_DEFAULT_CHUNK_CHARS = 6000
_VEC_KNN_LIMIT = 4096  # sqlite-vec refuses a larger k on any single query.


def _chunk_window(embedder: EmbeddingProvider) -> int:
    advertised = getattr(embedder, "max_input_chars", _DEFAULT_CHUNK_CHARS)
    if not isinstance(advertised, int) or advertised <= 0:
        raise EmbeddingSpaceError("embedder has an invalid input window")
    return min(advertised, _DEFAULT_CHUNK_CHARS)


def _chunk_spans(content: str, window: int) -> list[tuple[int, int]]:
    if not content:
        return [(0, 0)]
    return [(start, min(start + window, len(content))) for start in range(0, len(content), window)]


def _chunked_space_id(embedder: EmbeddingProvider) -> str:
    policy = f"codepoints-v2/window={_chunk_window(embedder)}/aggregation=best"
    return f"cairntir/chunks/{policy}/{embedding_space_id(embedder)}"


def _embedded_chunks(
    embedder: EmbeddingProvider, content: str, dimension: int
) -> list[tuple[int, int, bytes]]:
    spans = _chunk_spans(content, _chunk_window(embedder))
    result: list[tuple[int, int, bytes]] = []
    for offset in range(0, len(spans), 32):
        batch = spans[offset : offset + 32]
        vectors = embedder.embed([content[start:end] for start, end in batch])
        if len(vectors) != len(batch):
            raise EmbeddingSpaceError(
                f"embedder returned {len(vectors)} vectors for {len(batch)} chunks"
            )
        for (start, end), vector in zip(batch, vectors, strict=True):
            if len(vector) != dimension:
                raise EmbeddingSpaceError(
                    f"embedder declared dimension {dimension} but produced {len(vector)} values"
                )
            result.append((start, end, _pack(vector)))
    return result


SCHEMA_VERSION = 8
"""Current drawer schema version.

v1 — initial: wing, room, content, layer, metadata, created_at.
v2 — prediction-bound drawers: claim, predicted_outcome, observed_outcome,
     delta, supersedes_id (all nullable). Forward-only ALTER TABLE migration.
v3 — consolidation substrate: last_accessed_at, access_count. Powers the
     replay-weighted forgetting curve and the consolidate pass. Backfilled
     from created_at / 0 for pre-v3 rows.
v4 — belief-as-distribution: belief_mass scalar (default 1.0). Raised by
     reinforce(), lowered by weaken(), clamped at 0. Combines with the
     optional ``delta`` field to steer search ranking without a training
     pipeline.
v5 — semantic-index integrity: store metadata records the embedding-space
     identity, vector dimension, verification time, and rebuild generation.
     Legacy non-empty indexes remain readable as raw drawers but semantic
     reads/writes fail closed until an explicit reindex.
v6 — trust and durability: immutable write provenance on every drawer,
     trust/validity vector prefilters, and durable idempotency receipts for
     crash-safe multi-drawer workflows.
v7 — portable identities and immutable original records, independent of local
     retrieval state and numeric drawer ids.
v8 — bounded semantic-index spans and embedding identity are incompatible with
     schema-7 clients; a nonempty v7 index advances only after explicit reindex.
"""

_V2_COLUMNS: tuple[str, ...] = (
    "claim",
    "predicted_outcome",
    "observed_outcome",
    "delta",
    "supersedes_id",
)

_META_EMBEDDING_SPACE = "embedding_space_id"
_META_EMBEDDING_DIMENSION = "embedding_dimension"
_META_EMBEDDING_GENERATION = "embedding_generation"
_META_EMBEDDING_VERIFIED_AT = "embedding_verified_at"
_VECTOR_DIMENSION_RE = re.compile(r"\bembedding\s+FLOAT\[(\d+)\]", re.IGNORECASE)
_VECTOR_FILTER_COLUMNS = frozenset({"wing", "room", "layer", "trust", "valid_until"})

_ENVELOPE_MARKERS: tuple[str, ...] = ("</content>", "<parameter name=")
"""Byte substrings identifying a host's serialized tool-call envelope.

The same shapes ``scripts/check_store_health.py`` rule 3 hunts for after the
fact. The write-time guard in :meth:`DrawerStore.add` uses them to refuse the
damage before it is stored.
"""

_TRAILING_ENVELOPE = re.compile(
    r"</content>\s*<parameter\s+name=\"[^\"]*\">\s*(?P<json>\{.*\})\s*\Z",
    re.DOTALL,
)
"""The exact end-anchored shape of a swallowed tool call.

Same silhouette as ``scripts/repair_leaked_metadata.py`` repairs, generalized
to any parameter name. A trailing envelope with a parseable JSON payload is
the fingerprint of a broken write in every observed case; no legitimate
content ends this way.
"""


@dataclass(frozen=True)
class EmbeddingSpaceStatus:
    """Read-only health report for a store's semantic index."""

    state: str
    current_space_id: str
    stored_space_id: str | None
    vector_dimension: int | None
    stored_dimension: int | None
    generation: str | None
    drawer_count: int
    vector_count: int
    detail: str

    @property
    def verified(self) -> bool:
        """Return whether semantic reads and writes are safe."""
        return self.state == "verified"


@dataclass(frozen=True)
class EmbeddingReindexResult:
    """Receipt returned after a complete semantic-index rebuild."""

    drawer_count: int
    dimension: int
    space_id: str
    generation: str


@dataclass(frozen=True)
class DatabaseIntegrityStatus:
    """Read-only SQLite and durable-workflow health receipt."""

    ok: bool
    quick_check: tuple[str, ...]
    foreign_key_violations: int
    started_workflows: int
    failed_workflows: int


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _vector_dimension(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='vec_drawers'"
    ).fetchone()
    if row is None or row[0] is None:
        return None
    match = _VECTOR_DIMENSION_RE.search(str(row[0]))
    return int(match.group(1)) if match is not None else None


def _vector_columns(conn: sqlite3.Connection) -> set[str]:
    if not _table_exists(conn, "vec_drawers"):
        return set()
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(vec_drawers)").fetchall()}


def _create_vector_table(conn: sqlite3.Connection, dimension: int) -> None:
    conn.execute(
        "CREATE VIRTUAL TABLE vec_drawers USING vec0("
        "chunk_id INTEGER PRIMARY KEY, "
        f"embedding FLOAT[{dimension}], "
        "drawer_id INTEGER, wing TEXT, room TEXT, layer TEXT, trust TEXT, valid_until TEXT)"
    )


def _create_chunk_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embedding_chunks ("
        "chunk_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "drawer_id INTEGER NOT NULL REFERENCES drawers(id), "
        "generation TEXT NOT NULL, "
        "start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, "
        "CHECK (start_char >= 0 AND end_char >= start_char))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_embedding_chunks_drawer "
        "ON embedding_chunks(drawer_id, generation, start_char)"
    )


def _metadata(conn: sqlite3.Connection) -> dict[str, str]:
    if not _table_exists(conn, "store_metadata"):
        return {}
    rows = conn.execute("SELECT key, value FROM store_metadata").fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _current_embedding_identity(embedder: EmbeddingProvider) -> tuple[str, str | None]:
    try:
        return _chunked_space_id(embedder), None
    except (EmbeddingError, EmbeddingSpaceError) as exc:
        return "unavailable", str(exc)


def _embedding_status(
    conn: sqlite3.Connection,
    embedder: EmbeddingProvider,
) -> EmbeddingSpaceStatus:
    current_space, identity_error = _current_embedding_identity(embedder)
    if not _table_exists(conn, "drawers"):
        return EmbeddingSpaceStatus(
            state="corrupt",
            current_space_id=current_space,
            stored_space_id=None,
            vector_dimension=None,
            stored_dimension=None,
            generation=None,
            drawer_count=0,
            vector_count=0,
            detail="drawers table is missing",
        )

    drawer_count = int(conn.execute("SELECT COUNT(*) FROM drawers").fetchone()[0])
    vector_dimension = _vector_dimension(conn)
    if _table_exists(conn, "vec_drawers"):
        vector_count = int(conn.execute("SELECT COUNT(*) FROM vec_drawers").fetchone()[0])
    else:
        vector_count = 0

    metadata = _metadata(conn)
    stored_space = metadata.get(_META_EMBEDDING_SPACE)
    raw_dimension = metadata.get(_META_EMBEDDING_DIMENSION)
    generation = metadata.get(_META_EMBEDDING_GENERATION)
    try:
        stored_dimension = int(raw_dimension) if raw_dimension is not None else None
    except ValueError:
        stored_dimension = None

    def _status(state: str, detail: str) -> EmbeddingSpaceStatus:
        return EmbeddingSpaceStatus(
            state=state,
            current_space_id=current_space,
            stored_space_id=stored_space,
            vector_dimension=vector_dimension,
            stored_dimension=stored_dimension,
            generation=generation,
            drawer_count=drawer_count,
            vector_count=vector_count,
            detail=detail,
        )

    if stored_space is not None and stored_space.startswith("fastembed/text-embedding-v1/"):
        return _status(
            "unverified",
            "legacy FastEmbed index has no artifact provenance; raw drawers remain "
            "readable, but an explicit backed-up reindex is required",
        )
    if identity_error is not None:
        return _status(
            "unverified", f"active embedding artifacts are unavailable: {identity_error}"
        )
    if stored_space is None:
        return _status(
            "unverified",
            (
                "legacy semantic index has no embedding-space identity; "
                "raw drawers remain readable, but reindex is required"
            ),
        )
    if stored_space != current_space:
        return _status(
            "mismatch",
            (
                f"stored embedding space {stored_space!r} does not match "
                f"active space {current_space!r}"
            ),
        )
    if stored_dimension is None or generation is None:
        return _status(
            "corrupt",
            "embedding metadata is incomplete or has an invalid dimension",
        )
    if vector_dimension is None:
        return _status(
            "corrupt",
            "vec_drawers is missing or its dimension cannot be read",
        )
    missing_filter_columns = (_VECTOR_FILTER_COLUMNS | {"chunk_id", "drawer_id"}) - _vector_columns(
        conn
    )
    if missing_filter_columns:
        return _status(
            "corrupt",
            "vec_drawers lacks required prefilter columns: "
            + ", ".join(sorted(missing_filter_columns)),
        )
    if vector_dimension != stored_dimension:
        return _status(
            "corrupt",
            (
                f"vec_drawers dimension {vector_dimension} does not match "
                f"recorded dimension {stored_dimension}"
            ),
        )
    if not _table_exists(conn, "embedding_chunks"):
        return _status("corrupt", "embedding chunk spans are missing")
    span_count, indexed_drawers = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT drawer_id) FROM embedding_chunks WHERE generation=?",
        (generation,),
    ).fetchone()
    total_spans = int(conn.execute("SELECT COUNT(*) FROM embedding_chunks").fetchone()[0])
    if vector_count != int(span_count) or total_spans != int(span_count):
        return _status(
            "corrupt",
            f"semantic index contains {vector_count} vectors for {span_count} active spans",
        )
    if int(indexed_drawers) != drawer_count:
        return _status("corrupt", "semantic index does not cover every drawer")
    conn.create_function("cairntir_char_length", 1, len, deterministic=True)
    damaged_span = conn.execute(
        "WITH lengths AS ("
        "SELECT id, cairntir_char_length(content) AS content_length "
        "FROM drawers GROUP BY id), spans AS ("
        "SELECT c.drawer_id, c.start_char, c.end_char, "
        "lengths.content_length, "
        "LAG(c.start_char) OVER (PARTITION BY c.drawer_id ORDER BY c.chunk_id) "
        "AS previous_start, "
        "COALESCE(MAX(c.end_char) OVER (PARTITION BY c.drawer_id ORDER BY c.chunk_id "
        "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS covered_before, "
        "MAX(c.end_char) OVER (PARTITION BY c.drawer_id) AS covered_end, "
        "COUNT(*) OVER (PARTITION BY c.drawer_id) AS span_total "
        "FROM embedding_chunks AS c JOIN lengths ON lengths.id = c.drawer_id "
        "WHERE c.generation = ?) "
        "SELECT drawer_id FROM spans WHERE "
        "start_char < COALESCE(previous_start, 0) OR "
        "start_char > covered_before OR end_char > content_length OR "
        "(content_length > 0 AND start_char = end_char) OR "
        "covered_end != content_length OR "
        "(content_length = 0 AND (start_char != 0 OR end_char != 0 OR span_total != 1)) "
        "LIMIT 1",
        (generation,),
    ).fetchone()
    if damaged_span is not None:
        return _status("corrupt", f"drawer {damaged_span[0]} has incomplete embedding spans")
    return _status(
        "verified",
        "embedding space, dimension, generation, and row counts agree",
    )


def inspect_embedding_space(
    path: Path,
    embedder: EmbeddingProvider,
) -> EmbeddingSpaceStatus:
    """Inspect semantic-index health without migrating or modifying ``path``."""
    current_space, _ = _current_embedding_identity(embedder)
    if not path.exists():
        return EmbeddingSpaceStatus(
            state="missing",
            current_space_id=current_space,
            stored_space_id=None,
            vector_dimension=None,
            stored_dimension=None,
            generation=None,
            drawer_count=0,
            vector_count=0,
            detail=f"database does not exist at {path}",
        )
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        with _store_lease(path, read_only=True), closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                return EmbeddingSpaceStatus(
                    state="future_schema",
                    current_space_id=current_space,
                    stored_space_id=None,
                    vector_dimension=None,
                    stored_dimension=None,
                    generation=None,
                    drawer_count=0,
                    vector_count=0,
                    detail=(
                        f"database schema v{version} is newer than library schema v{SCHEMA_VERSION}"
                    ),
                )
            return _embedding_status(conn, embedder)
    except sqlite3.Error as exc:
        raise MemoryStoreError(f"failed to inspect embedding space at {path}: {exc}") from exc


def inspect_database_integrity(path: Path) -> DatabaseIntegrityStatus:
    """Run SQLite integrity checks without migrating or writing the database."""
    if not path.exists():
        raise MemoryStoreError(f"database does not exist at {path}")
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        with _store_lease(path, read_only=True), closing(sqlite3.connect(uri, uri=True)) as conn:
            quick = tuple(str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall())
            foreign_keys = len(conn.execute("PRAGMA foreign_key_check").fetchall())
            if _table_exists(conn, "workflow_runs"):
                rows = conn.execute(
                    "SELECT state, COUNT(*) FROM workflow_runs "
                    "WHERE state IN (?, ?) GROUP BY state",
                    (WorkflowState.STARTED.value, WorkflowState.FAILED.value),
                ).fetchall()
                counts = {str(row[0]): int(row[1]) for row in rows}
            else:
                counts = {}
    except sqlite3.Error as exc:
        raise MemoryStoreError(f"failed to inspect database integrity at {path}: {exc}") from exc
    started = counts.get(WorkflowState.STARTED.value, 0)
    failed = counts.get(WorkflowState.FAILED.value, 0)
    return DatabaseIntegrityStatus(
        ok=quick == ("ok",) and foreign_keys == 0,
        quick_check=quick,
        foreign_key_violations=foreign_keys,
        started_workflows=started,
        failed_workflows=failed,
    )


def backup_database(source: Path, destination: Path) -> Path:
    """Create a SQLite online backup without opening Cairntir's schema."""
    if not source.exists():
        raise MemoryStoreError(f"cannot back up missing database at {source}")
    if source.resolve() == destination.resolve():
        raise MemoryStoreError("backup destination must differ from source")
    if destination.exists():
        raise MemoryStoreError(f"refusing to overwrite existing backup at {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        source_conn = sqlite3.connect(source)
        destination_conn = sqlite3.connect(destination)
        try:
            source_conn.backup(destination_conn)
        finally:
            destination_conn.close()
            source_conn.close()
    except sqlite3.Error as exc:
        raise MemoryStoreError(
            f"failed to back up database from {source} to {destination}: {exc}"
        ) from exc
    return destination


def _checkpoint_database(path: Path) -> None:
    try:
        conn = sqlite3.connect(path)
        try:
            busy, _log, _checkpointed = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MemoryStoreError(f"failed to checkpoint {path} before reindex: {exc}") from exc
    if int(busy) != 0:
        raise MemoryStoreError(
            "database checkpoint is busy; stop Cairntir clients before reindexing"
        )


def _sidecar_paths(path: Path) -> tuple[Path, Path]:
    """Return the ``-wal`` and ``-shm`` companions of ``path``."""
    return path.with_name(f"{path.name}-wal"), path.with_name(f"{path.name}-shm")


def _discard_sidecars(path: Path) -> None:
    """Remove a database's ``-wal``/``-shm`` companions.

    A write-ahead log carries **no identity binding to its database**. After
    ``os.replace`` swaps a rebuilt file into place, a surviving ``-wal`` from
    the *old* file is still adjacent to the new one, and the next open will
    happily recover those frames onto it — replaying old page images over a
    freshly rebuilt store whose vec table may not even have the same vector
    dimension. Deleting them is part of the swap, not cleanup after it.
    """
    for sidecar in _sidecar_paths(path):
        try:
            sidecar.unlink(missing_ok=True)
        except OSError as exc:
            raise MemoryStoreError(
                f"failed to remove stale write-ahead sidecar {sidecar}; "
                f"stop Cairntir clients and retry: {exc}"
            ) from exc


def _discard_stale_reindex_temporaries(path: Path) -> None:
    """Remove rebuild copies a crashed reindex left next to ``path``.

    Only exact names this module generates are touched. A temporary copy is
    derived data and the source database is never involved. A file that will
    not delete may belong to a running reindex, so the refusal is surfaced.
    """
    generated = re.compile(rf"\.{re.escape(path.name)}\.reindex-[0-9a-f]{{32}}\.tmp(?:-wal|-shm)?")
    for candidate in path.parent.iterdir():
        if generated.fullmatch(candidate.name) is None:
            continue
        try:
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            raise MemoryStoreError(
                f"failed to remove stale reindex file {candidate}; "
                f"another reindex may be running: {exc}"
            ) from exc


@contextmanager
def _store_lease(path: Path, *, exclusive: bool = False, read_only: bool = False) -> Iterator[None]:
    """Keep per-store SQLite leases in the database directory's lock namespace.

    Locking the live database itself would leave an open handle at Windows
    replacement time. Never unlink the lease file, even when idle: two
    clients could otherwise lock different inodes. Process death releases
    the transaction. Snapshot-only readers must not create files.
    """
    source = path.resolve()
    # A cold store must stand alone without a new database sidecar. Keep the
    # locks beside the stores in a separate directory so all users of a given
    # path coordinate even if their home and temp directories differ.
    directory = source.parent / ".cairntir-locks"
    marker = directory / f"{source.name}.lease"
    if directory.resolve() != directory or marker.is_symlink():
        raise MemoryStoreError("invalid reindex maintenance lease path")
    if read_only and not marker.exists():
        yield
        return
    with ExitStack() as stack:
        try:
            if not read_only:
                directory.mkdir(exist_ok=True)
            lease = (
                sqlite3.connect(f"{marker.as_uri()}?mode=ro", uri=True, timeout=0)
                if read_only
                else sqlite3.connect(marker, timeout=0)
            )
            stack.callback(lease.close)
            lease.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN")
            # BEGIN is deferred until the first actual read.
            lease.execute("PRAGMA schema_version").fetchone()
        except (OSError, sqlite3.Error) as exc:
            if getattr(exc, "sqlite_errorcode", None) in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                if exclusive:
                    raise MemoryStoreError(
                        "cannot start reindex maintenance: stop Cairntir clients and "
                        "automatic restarts or wait for another reindex, then retry"
                    ) from exc
                raise MemoryStoreError(
                    "reindex maintenance in progress; retry when maintenance finishes"
                ) from exc
            raise MemoryStoreError(f"cannot obtain reindex maintenance lease: {exc}") from exc
        yield


_Progress = Callable[[str, int, int], None]


def reindex_database(
    path: Path,
    embedder: EmbeddingProvider,
    *,
    batch_size: int = 64,
    backup: Path | None = None,
    progress: _Progress | None = None,
) -> EmbeddingReindexResult:
    """Rebuild in a sidecar database and atomically replace ``path``.

    The source file is unchanged until the sidecar has a complete, verified
    index. This is the recovery path when the provider changes vector
    dimension, because sqlite-vec virtual-table DDL is not transactionally
    reversible on every supported SQLite build.

    Concurrent writes are detected with ``PRAGMA data_version`` read from a
    connection held open across the whole window. Comparing ``st_mtime_ns``
    on the database file — what this did until 1.7.0 — cannot work in WAL
    mode, which is the only mode this store ever runs in: a committing
    writer appends to ``<db>-wal`` and leaves the main file untouched until
    checkpoint, so the guard could not fire on the exact concurrency it
    existed to refuse. ``data_version`` is the documented detector for
    "another connection committed", and it is WAL-aware.
    """
    if not path.exists():
        raise MemoryStoreError(f"cannot reindex missing database at {path}")
    with _store_lease(path, exclusive=True):
        try:
            if progress:
                progress("backup", 0, -1)
            if backup is not None:
                backup_database(path, backup)
            return _rebuild_database(path, embedder, batch_size, progress)
        except (OSError, sqlite3.Error) as exc:
            raise MemoryStoreError(f"offline reindex failed: {exc}") from exc


def _rebuild_database(
    path: Path, embedder: EmbeddingProvider, batch_size: int, progress: _Progress | None
) -> EmbeddingReindexResult:
    _discard_stale_reindex_temporaries(path)
    _checkpoint_database(path)
    temporary = path.with_name(f".{path.name}.reindex-{uuid4().hex}.tmp")
    try:
        # Held open for the whole rebuild: data_version only reports commits
        # by *other* connections when read twice from the same one. Closed
        # before the swap because Windows refuses to replace an open file.
        sentinel = sqlite3.connect(path)
        try:
            before = sentinel.execute("PRAGMA data_version").fetchone()[0]
            backup_database(path, temporary)
            with closing(sqlite3.connect(temporary)) as sidecar:
                if int(sidecar.execute("PRAGMA user_version").fetchone()[0]) == 7:
                    sidecar.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    sidecar.commit()
            with DrawerStore(
                temporary, embedder, backup_migrations=False, _reindex_copy=True
            ) as store:
                result = store.reindex_embeddings(
                    batch_size=batch_size, _allow_dimension_change=True, progress=progress
                )
                store.checkpoint()
            # Keep any potentially blocking output inside the data_version guard.
            if progress:
                progress("replacement", 0, -1)
            after = sentinel.execute("PRAGMA data_version").fetchone()[0]
        finally:
            sentinel.close()
        if before != after:
            raise MemoryStoreError(
                "database changed while reindex was running; refusing to replace it. "
                "Stop Cairntir clients and retry."
            )
        _discard_sidecars(temporary)
        _discard_sidecars(path)
        try:
            os.replace(temporary, path)
        except OSError as exc:
            raise MemoryStoreError(
                f"failed to atomically replace {path}; stop Cairntir clients and retry: {exc}"
            ) from exc
        return result
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError as exc:
                raise MemoryStoreError(
                    f"failed to remove temporary reindex database {temporary}: {exc}"
                ) from exc
            _discard_sidecars(temporary)


def _parses_as_json(text: str) -> bool:
    """True when ``text`` is valid JSON.

    The failure is the answer here, not an error: an unparseable tail simply
    is not the swallowed-tool-call shape, and falls through to the
    marker-and-metadata rule. Converting the exception into a value keeps
    that intent on the page instead of hiding it in a bare handler.
    """
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    return True


def _guard_write_integrity(drawer: Drawer) -> None:
    """Reject damaged writes before they are stored.

    Two content rules, one per observed damage shape:

    * A trailing tool-call envelope with a parseable JSON payload is a
      swallowed write in every case ever observed — the real content ends
      where the envelope begins. Rejected regardless of metadata.
    * Envelope markers anywhere in the content plus an empty metadata column
      is exactly the fingerprint ``scripts/check_store_health.py`` rule 3
      reports as a leaked envelope. A swallowed tool call never carries
      metadata, because the metadata parameter was the thing that got
      swallowed; a deliberate quote of the pattern can be written with some
      metadata attached, which is what tells the two apart.

    The guard refuses; it never rewrites. Repairing rows that predate it is
    ``scripts/repair_leaked_metadata.py``'s job. Anchors are held to the same
    shape :func:`~cairntir.memory.anchors.recall_for_change` reads, on every
    write path, not only the MCP one.
    """
    content = drawer.content
    trailing = _TRAILING_ENVELOPE.search(content)
    if trailing is not None and _parses_as_json(trailing.group("json")):
        raise ContentIntegrityError(
            "write rejected: content ends with a serialized tool-call "
            "envelope (</content> + <parameter ...>). The host swallowed "
            "the tool call; retry the write with the real content."
        )
    if any(marker in content for marker in _ENVELOPE_MARKERS) and not drawer.metadata:
        raise ContentIntegrityError(
            "write rejected: content contains tool-call envelope markup and "
            "the write carries no metadata — the exact fingerprint of a "
            "swallowed tool call. If the markup is quoted deliberately, "
            "attach metadata so the store can tell the difference."
        )
    # Local import: ``anchors`` type-checks against ``DrawerStore``, so a
    # module-level import here would close a cycle. ``daemon/capture.py``
    # breaks the same shape the same way.
    from cairntir.memory.anchors import parse_anchors

    try:
        parse_anchors(drawer.metadata)
    except AnchorError as exc:
        raise AnchorError(f"write rejected: {exc}") from exc


def _open_readonly_snapshot(
    path: Path,
) -> tuple[sqlite3.Connection, TemporaryDirectory[str]]:
    """Open the existing isolated snapshot without requiring an embedding space."""
    conn: sqlite3.Connection | None = None
    snapshot: TemporaryDirectory[str] | None = None
    try:
        snapshot = TemporaryDirectory(prefix="cairntir-context-")
        copied = Path(snapshot.name) / path.name
        subprocess.run(  # noqa: S603 - fixed interpreter and code; paths are arguments
            [
                sys.executable,
                "-P",
                "-c",
                "from pathlib import Path; import sys; "
                "from cairntir.memory.store import _copy_locked_database; "
                "_copy_locked_database(Path(sys.argv[1]), Path(sys.argv[2]))",
                str(path.resolve()),
                str(copied),
            ],
            # The MCP reader already owns stdin. Its pipe must not reach the snapshot helper.
            stdin=subprocess.DEVNULL,
            check=True,
            capture_output=True,
            text=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        conn = sqlite3.connect(copied)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        conn.row_factory = sqlite3.Row
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        conn.execute("PRAGMA query_only = ON")
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        if conn is not None:
            conn.close()
        if snapshot is not None:
            snapshot.cleanup()
        detail = (
            "snapshot helper failed: "
            + (exc.stderr.strip()[-1000:] or f"exit status {exc.returncode}")
            if isinstance(exc, subprocess.CalledProcessError)
            else str(exc)
        )
        raise MemoryStoreError(f"failed to open read-only database at {path}: {detail}") from exc
    if version != SCHEMA_VERSION:
        conn.close()
        snapshot.cleanup()
        raise MemoryStoreError(
            f"read-only task context requires schema v{SCHEMA_VERSION}, found v{version}; "
            "open the store normally to migrate or upgrade Cairntir"
        )
    return conn, snapshot


def inspect_wing_counts(path: Path) -> dict[str, int]:
    """Count current drawers on a closed-on-exit snapshot without loading a provider."""
    conn, snapshot = _open_readonly_snapshot(path)
    try:
        rows = conn.execute(
            "SELECT wing, COUNT(*) AS n FROM drawers WHERE valid_until > ? GROUP BY wing",
            [datetime.now(UTC).isoformat()],
        ).fetchall()
        return {str(row["wing"]): int(row["n"]) for row in rows}
    except sqlite3.Error as exc:
        raise MemoryStoreError(f"failed to inspect drawer counts at {path}: {exc}") from exc
    finally:
        conn.close()
        snapshot.cleanup()


class DrawerStore:
    """Persistent verbatim drawer store with semantic search."""

    @contextmanager
    def _managed_foreground(self, wing: str, room: str, action_id: str) -> Iterator[None]:
        from cairntir.dream_controller import foreground

        with foreground(self._path, action_id):
            yield

    def __init__(
        self,
        db_path: Path,
        embedder: EmbeddingProvider,
        *,
        provenance: WriteProvenance | None = None,
        backup_migrations: bool = True,
        read_only: bool = False,
        automatic_backups: bool = False,
        _reindex_copy: bool = False,
    ) -> None:
        """Open (or create) the store at ``db_path`` using ``embedder``.

        Does not touch ``embedder.dimension`` unless the ``vec_drawers``
        virtual table must be created. Opening an existing database skips
        the embedder entirely, so an MCP server answers the ``initialize``
        handshake without loading a model. Semantic work remains lazy and
        ``cairntir setup`` can pre-warm it in the foreground.
        """
        self._path = db_path
        self._embedder = embedder
        self._write_provenance = provenance or WriteProvenance.create(
            host="library",
            capture_path="direct",
        )
        self._dim: int | None = None  # lazy; populated by _init_schema or first add
        self._transaction_depth = 0
        self._savepoint_counter = 0
        self._bulk_embedding: tuple[tuple[int, int, int, str], EmbeddingSpaceStatus] | None = None
        self._read_snapshot: TemporaryDirectory[str] | None = None
        self._track_access = not read_only
        self._automatic_backups = automatic_backups and not read_only
        with ExitStack() as opening:
            # A private rebuild copy is already protected by the live store's lease.
            if not _reindex_copy:
                opening.enter_context(_store_lease(db_path, read_only=read_only))
            self._conn = self._connect_readonly(db_path) if read_only else self._connect(db_path)
            if self._read_snapshot is not None:
                opening.callback(self._read_snapshot.cleanup)
            opening.callback(self._conn.close)
            if read_only:
                self._require_embedding_space()
            else:
                if backup_migrations:
                    self._backup_before_migration()
                self._init_schema()
                self._backup_if_due()
            self._lifetime = opening.pop_all()

    def _backup_if_due(self) -> None:
        if not self._automatic_backups:
            return
        from cairntir.backups import BackupWarning, run

        try:
            run(self._path, force=False)
        except BackupError as exc:
            warnings.warn(f"automatic backup failed: {exc}", BackupWarning, stacklevel=2)

    def _connect_readonly(self, path: Path) -> sqlite3.Connection:
        conn, self._read_snapshot = _open_readonly_snapshot(path)
        return conn

    def _backup_before_migration(self) -> None:
        """Create a timestamped online backup before altering an older schema."""
        try:
            existing_version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            has_drawers = _table_exists(self._conn, "drawers")
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to inspect schema before migration: {exc}") from exc
        if not has_drawers or existing_version >= SCHEMA_VERSION:
            return
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        destination = self._path.with_name(
            f"{self._path.stem}.pre-v{SCHEMA_VERSION}-{stamp}{self._path.suffix}"
        )
        backup_database(self._path, destination)

    @staticmethod
    def _connect(path: Path) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(path)
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to open sqlite-vec database at {path}: {exc}") from exc
        return conn

    def _init_schema(self) -> None:
        try:
            existing_version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if existing_version > SCHEMA_VERSION:
                raise MemoryStoreError(
                    f"database schema v{existing_version} is newer than "
                    f"this library's schema v{SCHEMA_VERSION}; upgrade Cairntir"
                )
            with self._conn:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS drawers (
                        id                INTEGER PRIMARY KEY AUTOINCREMENT,
                        wing              TEXT NOT NULL,
                        room              TEXT NOT NULL,
                        content           TEXT NOT NULL,
                        layer             TEXT NOT NULL,
                        metadata          TEXT NOT NULL,
                        created_at        TEXT NOT NULL,
                        claim             TEXT,
                        predicted_outcome TEXT,
                        observed_outcome  TEXT,
                        delta             TEXT,
                        supersedes_id     INTEGER,
                        last_accessed_at  TEXT,
                        access_count      INTEGER NOT NULL DEFAULT 0,
                        belief_mass       REAL NOT NULL DEFAULT 1.0,
                        trust             TEXT NOT NULL,
                        valid_until       TEXT NOT NULL,
                        provenance        TEXT NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_drawers_wing_room ON drawers(wing, room)"
                )
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_drawers_layer ON drawers(layer)")
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS store_metadata (
                        key   TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workflow_runs (
                        idempotency_key TEXT PRIMARY KEY,
                        operation       TEXT NOT NULL,
                        request_hash    TEXT NOT NULL,
                        state           TEXT NOT NULL,
                        attempt_count   INTEGER NOT NULL DEFAULT 1,
                        started_at      TEXT NOT NULL,
                        updated_at      TEXT NOT NULL,
                        result          TEXT,
                        error           TEXT
                    )
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_workflow_runs_state ON workflow_runs(state)"
                )
                vec_exists = _table_exists(self._conn, "vec_drawers")
                if not vec_exists:
                    # First-time DB: creating the virtual table needs a concrete
                    # dimension, so the embedder loads here. Existing DBs skip
                    # this branch entirely — see __init__ docstring.
                    self._dim = self._embedder.dimension
                    _create_chunk_table(self._conn)
                    _create_vector_table(self._conn, self._dim)
                elif _vector_columns(self._conn) >= {"chunk_id", "drawer_id"}:
                    _create_chunk_table(self._conn)
                self._migrate()
                self._initialize_portable_records()
                self._initialize_procedures()
                self._initialize_embedding_metadata_if_safe()
                if existing_version != SCHEMA_VERSION and not (
                    existing_version == 7
                    and self._conn.execute(
                        "SELECT EXISTS(SELECT 1 FROM drawers) OR EXISTS(SELECT 1 FROM vec_drawers)"
                    ).fetchone()[0]
                ):
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to initialize schema: {exc}") from exc

    def _initialize_procedures(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS procedure_records ("
            "drawer_id INTEGER PRIMARY KEY REFERENCES drawers(id), "
            "root_id INTEGER NOT NULL REFERENCES drawers(id), "
            "parent_id INTEGER UNIQUE REFERENCES procedure_records(drawer_id), "
            "payload TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS procedure_evaluations ("
            "drawer_id INTEGER PRIMARY KEY REFERENCES drawers(id), payload TEXT NOT NULL)"
        )

    def _procedure_record(self, drawer_id: int) -> dict[str, Any] | None:
        try:
            row = self._conn.execute(
                "SELECT root_id, payload FROM procedure_records WHERE drawer_id=?", (drawer_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"procedure registry read failed: {exc}") from exc
        return {**json.loads(row["payload"]), "root_id": int(row["root_id"])} if row else None

    def _verify_practice_record_inventory(self, wing: str) -> None:
        """Verify the original practice inventory without touching retrieval state."""
        try:
            rows = self._conn.execute(
                "SELECT p.identity,p.drawer_id,p.record,d.id,d.wing,d.room "
                "FROM portable_records p LEFT JOIN drawers d ON d.id=p.drawer_id"
            ).fetchall()
            for row in rows:
                try:
                    record = json.loads(row["record"])
                    original = record["drawer"]
                    original_wing, original_room = original["wing"], original["room"]
                except (ValueError, TypeError, KeyError):
                    if row["id"] is not None and row["wing"] != wing:
                        continue
                    raise
                relevant = (original_wing == wing and original_room == "practice-reviews") or (
                    row["wing"] == wing and row["room"] == "practice-reviews"
                )
                if relevant and (
                    row["id"] is None
                    or record["identity"] != row["identity"]
                    or original["wing"] != row["wing"]
                    or original["room"] != row["room"]
                ):
                    raise MemoryStoreError("practice record inventory is incomplete")
            missing = self._conn.execute(
                "SELECT 1 FROM drawers d LEFT JOIN portable_records p ON p.drawer_id=d.id "
                "WHERE d.wing=? AND d.room='practice-reviews' AND p.drawer_id IS NULL LIMIT 1",
                (wing,),
            ).fetchone()
            if missing is not None:
                raise MemoryStoreError("practice record inventory is incomplete")
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise MemoryStoreError("practice record inventory is malformed") from exc

    def _procedure_records(self, wing: str | None = None) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                "SELECT p.root_id, p.payload FROM procedure_records p "
                "JOIN drawers d ON d.id=p.drawer_id "
                "WHERE (? IS NULL OR d.wing=?) ORDER BY p.drawer_id",
                (wing, wing),
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"procedure registry scan failed: {exc}") from exc
        return [{**json.loads(row["payload"]), "root_id": int(row["root_id"])} for row in rows]

    def is_registered_procedure(self, drawer_id: int) -> bool:
        """Check durable procedure origin independently of drawer metadata."""
        return self._procedure_record(drawer_id) is not None

    def _register_procedure(
        self, drawer_id: int, *, root_id: int, parent_id: int | None, payload: dict[str, Any]
    ) -> None:
        try:
            with self._write_scope():
                self._conn.execute(
                    "INSERT INTO procedure_records(drawer_id,root_id,parent_id,payload) "
                    "VALUES (?,?,?,?)",
                    (drawer_id, root_id, parent_id, json.dumps(payload, sort_keys=True)),
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"procedure registration failed: {exc}") from exc

    def _procedure_evaluation(self, drawer_id: int) -> dict[str, Any] | None:
        try:
            row = self._conn.execute(
                "SELECT payload FROM procedure_evaluations WHERE drawer_id=?", (drawer_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"procedure evaluation read failed: {exc}") from exc
        if row is None:
            return None
        value = json.loads(row["payload"])
        if not isinstance(value, dict):
            raise MemoryStoreError("invalid procedure evaluation record")
        return value

    def _register_procedure_evaluation(self, drawer_id: int, payload: dict[str, Any]) -> None:
        try:
            with self._write_scope():
                self._conn.execute(
                    "INSERT INTO procedure_evaluations(drawer_id,payload) VALUES (?,?)",
                    (drawer_id, json.dumps(payload, sort_keys=True)),
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"procedure evaluation registration failed: {exc}") from exc

    def _initialize_embedding_metadata_if_safe(self) -> None:
        """Stamp a brand-new/empty index; never guess the identity of legacy vectors."""
        metadata = _metadata(self._conn)
        drawer_count = int(self._conn.execute("SELECT COUNT(*) FROM drawers").fetchone()[0])
        vector_count = int(self._conn.execute("SELECT COUNT(*) FROM vec_drawers").fetchone()[0])
        if drawer_count != 0 or vector_count != 0:
            return

        desired_space = _chunked_space_id(self._embedder)
        desired_dimension = self._embedder.dimension
        actual_dimension = _vector_dimension(self._conn)
        has_filter_columns = _vector_columns(self._conn) >= _VECTOR_FILTER_COLUMNS
        has_chunk_columns = _vector_columns(self._conn) >= {"chunk_id", "drawer_id"}
        requires_rebuild = (
            actual_dimension != desired_dimension or not has_filter_columns or not has_chunk_columns
        )
        if not requires_rebuild and metadata.get(_META_EMBEDDING_SPACE) == desired_space:
            return
        if requires_rebuild:
            self._conn.execute("DROP TABLE vec_drawers")
            _create_vector_table(self._conn, desired_dimension)
        _create_chunk_table(self._conn)
        self._dim = desired_dimension
        self._stamp_embedding_metadata(
            dimension=desired_dimension,
            generation=str(uuid4()),
        )

    def _stamp_embedding_metadata(self, *, dimension: int, generation: str) -> None:
        values = {
            _META_EMBEDDING_SPACE: _chunked_space_id(self._embedder),
            _META_EMBEDDING_DIMENSION: str(dimension),
            _META_EMBEDDING_GENERATION: generation,
            _META_EMBEDDING_VERIFIED_AT: datetime.now(UTC).isoformat(),
        }
        self._conn.executemany(
            """
            INSERT INTO store_metadata(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            values.items(),
        )

    def _migrate(self) -> None:
        """Forward-only schema migrations. Idempotent.

        Upgrades pre-v2 databases in place by adding the prediction-bound
        columns. Old rows keep ``NULL`` for every new field, so existing
        drawers continue to deserialize unchanged.
        """
        existing = {row[1] for row in self._conn.execute("PRAGMA table_info(drawers)").fetchall()}
        column_defs = {
            "claim": "TEXT",
            "predicted_outcome": "TEXT",
            "observed_outcome": "TEXT",
            "delta": "TEXT",
            "supersedes_id": "INTEGER",
            "last_accessed_at": "TEXT",
            "access_count": "INTEGER NOT NULL DEFAULT 0",
            "belief_mass": "REAL NOT NULL DEFAULT 1.0",
            "trust": "TEXT NOT NULL DEFAULT 'untrusted'",
            "valid_until": "TEXT NOT NULL DEFAULT '9999-12-31T23:59:59.999999+00:00'",
            "provenance": "TEXT NOT NULL DEFAULT '{}'",
        }
        for name, decl in column_defs.items():
            if name not in existing:
                # ALTER TABLE identifiers are trusted literals defined above;
                # no user input flows into this statement.
                self._conn.execute(f"ALTER TABLE drawers ADD COLUMN {name} {decl}")
        # Backfill last_accessed_at from created_at for pre-v3 rows. One-shot,
        # idempotent (WHERE last_accessed_at IS NULL).
        self._conn.execute(
            "UPDATE drawers SET last_accessed_at = created_at WHERE last_accessed_at IS NULL"
        )
        self._conn.execute(
            "UPDATE drawers SET provenance = ? WHERE provenance = '{}'",
            (legacy_provenance().to_json(),),
        )

    def _initialize_portable_records(self) -> None:
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS portable_records ("
            "identity TEXT PRIMARY KEY, drawer_id INTEGER NOT NULL UNIQUE "
            "REFERENCES drawers(id), record TEXT)"
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO store_metadata(key, value) VALUES ('portable_store_id', ?)",
            (str(uuid4()),),
        )
        rows = self._conn.execute(
            "SELECT d.* FROM drawers d LEFT JOIN portable_records p ON d.id=p.drawer_id "
            "WHERE p.drawer_id IS NULL"
        ).fetchall()
        self._conn.executemany(
            "INSERT INTO portable_records(identity, drawer_id) VALUES (?, ?)",
            [(str(uuid4()), int(row["id"])) for row in rows],
        )
        for row in rows:
            self._capture_portable_record(int(row["id"]))

    def _capture_portable_record(self, drawer_id: int) -> None:
        from cairntir.portable import _make_source_record

        row = self._conn.execute("SELECT * FROM drawers WHERE id=?", (drawer_id,)).fetchone()
        drawer, provenance = _context_record(row)
        record = _make_source_record(self, drawer, provenance)
        self._conn.execute(
            "UPDATE portable_records SET record=? WHERE drawer_id=?",
            (json.dumps(record, ensure_ascii=False, sort_keys=True), drawer_id),
        )

    def has_export_successor(self, drawer_id: int) -> bool:
        """Conservatively report a successor without exposing its identity."""
        try:
            return (
                self._conn.execute(
                    "SELECT 1 FROM drawers WHERE supersedes_id=? LIMIT 1", (drawer_id,)
                ).fetchone()
                is not None
            )
        except sqlite3.Error as exc:
            raise MemoryStoreError("failed to check export source currentness") from exc

    def portable_store_identity(self) -> str:
        """Read this physical store's existing UUID without changing retrieval state."""
        try:
            row = self._conn.execute(
                "SELECT value FROM store_metadata WHERE key='portable_store_id'"
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError("physical store identity read failed") from exc
        if row is None:
            raise MemoryStoreError("physical store identity is unavailable")
        return str(row[0])

    def reference_drawer(self, drawer_id: int) -> Drawer | None:
        """Read one drawer without recording a retrieval."""
        return self._read_drawer(drawer_id)

    def reference_family(self, drawer_id: int) -> list[tuple[Drawer, WriteProvenance]]:
        """Read a source and every direct successor across wings, without retrieval touches."""
        try:
            rows = self._conn.execute(
                "SELECT * FROM drawers WHERE id=? OR supersedes_id=? ORDER BY id",
                (drawer_id, drawer_id),
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError("reference family read failed") from exc
        return [_context_record(row) for row in rows]

    def portable_identity(self, drawer_id: int) -> str:
        """Return the immutable UUID assigned when this evidence entered its origin store."""
        try:
            row = self._conn.execute(
                "SELECT identity FROM portable_records WHERE drawer_id=?", (drawer_id,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"portable identity read failed: {exc}") from exc
        if row is None:
            raise MemoryStoreError(f"no portable identity for drawer {drawer_id}")
        return str(row[0])

    def portable_source(self, drawer_id: int) -> dict[str, Any]:
        """Read the exact original portable record without touching retrieval state."""
        try:
            row = self._conn.execute(
                "SELECT record FROM portable_records WHERE drawer_id=?", (drawer_id,)
            ).fetchone()
            record = json.loads(row[0]) if row is not None and row[0] is not None else None
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            raise MemoryStoreError(f"portable source read failed: {exc}") from exc
        if not isinstance(record, dict):
            raise MemoryStoreError(f"no portable original for drawer {drawer_id}")
        return record

    def portable_relations(self, drawer_id: int) -> list[dict[str, Any]]:
        """Resolve original typed references to current local drawer ids."""
        result = []
        try:
            for reference in self.portable_source(drawer_id)["references"]:
                target = self._conn.execute(
                    "SELECT drawer_id FROM portable_records WHERE identity=?",
                    (reference["target_identity"],),
                ).fetchone()
                if target is None:
                    raise MemoryStoreError("portable reference has no known target")
                result.append({**reference, "target_drawer_id": int(target[0])})
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"portable relation read failed: {exc}") from exc
        return result

    def _portable_lookup(self, identity: str) -> int | None:
        try:
            row = self._conn.execute(
                "SELECT drawer_id FROM portable_records WHERE identity=?", (identity,)
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"portable identity lookup failed: {exc}") from exc
        return int(row[0]) if row is not None else None

    def _portable_replace(self, drawer_id: int, identity: str, record: dict[str, Any]) -> None:
        try:
            self._conn.execute(
                "UPDATE portable_records SET identity=?, record=? WHERE drawer_id=?",
                (identity, json.dumps(record, ensure_ascii=False, sort_keys=True), drawer_id),
            )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"portable original import failed: {exc}") from exc

    def _portable_supersedes(self, drawer_id: int, target_id: int) -> None:
        try:
            self._conn.execute(
                "UPDATE drawers SET supersedes_id=? WHERE id=?", (target_id, drawer_id)
            )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"portable supersession import failed: {exc}") from exc

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._lifetime.close()

    def checkpoint(self) -> None:
        """Flush this connection's WAL into the main database file."""
        try:
            busy, _log, _checkpointed = self._conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to checkpoint database: {exc}") from exc
        if int(busy) != 0:
            raise MemoryStoreError("database checkpoint is busy; stop other Cairntir clients")

    def __enter__(self) -> DrawerStore:
        """Enter context manager."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close on context exit."""
        self.close()

    @property
    def transaction_active(self) -> bool:
        """Whether a caller still owns an uncommitted outer transaction."""
        try:
            return self._conn.in_transaction
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"cannot inspect transaction state: {exc}") from exc

    @contextmanager
    def transaction(self, *, _reindex_schema7: bool = False) -> Iterator[None]:
        """Run writes atomically, using savepoints when workflows nest."""
        if _reindex_schema7:
            raise EmbeddingSpaceError("schema-7 reindex bypass is reserved for offline reindex")
        with self._transaction():
            yield

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        savepoint: str | None = None
        try:
            if self._transaction_depth == 0:
                self._backup_if_due()
                self._bulk_embedding = None
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    self._require_schema7_write()
                except (EmbeddingSpaceError, MemoryStoreError):
                    self._conn.rollback()
                    raise
            else:
                self._require_schema7_write()
                self._savepoint_counter += 1
                savepoint = f"cairntir_sp_{self._savepoint_counter}"
                self._conn.execute(f"SAVEPOINT {savepoint}")
            self._transaction_depth += 1
        except sqlite3.Error as exc:
            if savepoint is None and self._conn.in_transaction:
                self._conn.rollback()
            raise MemoryStoreError(f"failed to begin transaction: {exc}") from exc

        try:
            yield
        except BaseException:
            self._transaction_depth -= 1
            self._bulk_embedding = None
            try:
                if savepoint is None:
                    self._conn.rollback()
                else:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except sqlite3.Error as rollback_exc:
                raise MemoryStoreError(f"failed to roll back transaction: {rollback_exc}") from (
                    rollback_exc
                )
            raise
        else:
            self._transaction_depth -= 1
            try:
                if savepoint is None:
                    self._bulk_embedding = None
                    self._conn.commit()
                else:
                    self._conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except sqlite3.Error as exc:
                if savepoint is None:
                    self._conn.rollback()
                raise MemoryStoreError(f"failed to commit transaction: {exc}") from exc

    def _require_schema7_write(self) -> None:
        try:
            if int(
                self._conn.execute("PRAGMA user_version").fetchone()[0]
            ) == 7 and _vector_columns(self._conn) >= {"chunk_id", "drawer_id"}:
                raise EmbeddingSpaceError(
                    "schema-7 chunk index requires `cairntir reindex` before writing"
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to inspect schema-7 write boundary: {exc}") from exc

    @contextmanager
    def _write_scope(self) -> Iterator[None]:
        """Join the active unit of work or create a new transaction."""
        if self._transaction_depth:
            self._require_schema7_write()
            yield
            return
        with self.transaction():
            yield

    def workflow_receipt(self, idempotency_key: str) -> WorkflowReceipt | None:
        """Return the durable state for an idempotent workflow invocation."""
        try:
            row = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise WorkflowError(f"failed to read workflow receipt: {exc}") from exc
        return _row_to_workflow_receipt(row) if row is not None else None

    def paladin_human_drawers(self, *, wing: str) -> list[Drawer]:
        """Read the full wing for Q06 replay reconstruction."""
        return self.list_by(wing=wing, limit=None)

    @staticmethod
    def _q06_request(key: str, operation: str, request: dict[str, Any]) -> None:
        fields = {
            "paladin.human.map.v1": {"run_id", "plan_sha256", "map_sha256", "capability_map"},
            "paladin.human.assign.v1": {
                "run_id",
                "attempt_id",
                "plan_sha256",
                "map_sha256",
                "item_id",
                "assignee",
                "prior_assignment_id",
            },
            "paladin.human.submit.v1": {
                "run_id",
                "attempt_id",
                "plan_sha256",
                "map_sha256",
                "item_id",
                "submission_id",
                "evidence_path",
                "evidence_sha256",
                "operator_claim",
            },
        }
        if (
            operation not in fields
            or not isinstance(request, dict)
            or request.keys() != fields[operation]
        ):
            raise WorkflowError("invalid Q06 request binding")
        if any(
            not isinstance(value, str) or not value.strip()
            for name, value in request.items()
            if name not in {"capability_map", "prior_assignment_id"}
        ):
            raise WorkflowError("invalid Q06 request binding")
        if operation == "paladin.human.map.v1":
            if (
                not isinstance(request["capability_map"], dict)
                or request_hash(request["capability_map"]) != request["map_sha256"]
            ):
                raise WorkflowError("invalid Q06 capability map")
            expected = f"paladin.human.map:{request['run_id']}"
        elif operation == "paladin.human.assign.v1":
            prior = request["prior_assignment_id"]
            if type(prior) is not int or prior < 0:
                raise WorkflowError("invalid Q06 assignment predecessor")
            identity = {name: request[name] for name in ("run_id", "attempt_id", "item_id")}
            expected = f"paladin.human.assignment:{request_hash(identity)}:{prior}"
        else:
            try:
                submission_id = str(UUID(request["submission_id"]))
            except ValueError as exc:
                raise WorkflowError("invalid Q06 submission ID") from exc
            expected = f"paladin.human.submission:{submission_id}"
        if key != expected:
            raise WorkflowError("invalid Q06 idempotency key")

    @staticmethod
    def _q06_wing_tag(wing: str) -> str:
        return hashlib.sha256(wing.encode("utf-8")).hexdigest()[:32]

    def _q06_mark(self, key: str, record: dict[str, Any]) -> None:
        now = datetime.now(UTC).isoformat()
        self._conn.execute(
            """
            INSERT INTO workflow_runs(
                idempotency_key, operation, request_hash, state,
                attempt_count, started_at, updated_at, result, error
            ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, NULL)
            """,
            (
                key,
                "paladin.human.owner.v1",
                request_hash(record),
                WorkflowState.COMMITTED.value,
                now,
                now,
                json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            ),
        )

    def _q06_storage_key(self, key: str, wing: str, *, create: bool) -> str | None:
        """Resolve one wing's private storage slot for a public Q06 key.

        Wings own Q06 keys independently. The first wing to use a key stores
        it under the public name, so single-wing receipts stay readable there;
        every other wing gets its own slot. Callers always see the public name,
        so neither path reveals whether another wing used the key. Ownership
        is written in one action-free transaction, leaving nothing that an
        interrupted call could strand.
        """
        marker = f"paladin.human.owner:{self._q06_wing_tag(wing)}:{key}"
        owned = self.workflow_receipt(marker)
        if owned is None and create:
            try:
                with self.transaction():
                    owned = self.workflow_receipt(marker)
                    if owned is None:
                        raw = f"paladin.human.raw:{key}"
                        if self.workflow_receipt(raw) is None and (
                            self.workflow_receipt(key) is None
                        ):
                            storage = key
                            self._q06_mark(raw, {"public_key": key, "wing": wing})
                        else:
                            storage = f"paladin.human.slot:{self._q06_wing_tag(wing)}:{key}"
                        self._q06_mark(
                            marker, {"public_key": key, "wing": wing, "storage_key": storage}
                        )
                        owned = self.workflow_receipt(marker)
            except sqlite3.Error as exc:
                raise WorkflowError(f"failed to resolve Q06 key ownership: {exc}") from exc
        if owned is None:
            return None
        slot = owned.result.get("storage_key") if isinstance(owned.result, dict) else None
        expected = {"public_key": key, "wing": wing, "storage_key": slot}
        if (
            owned.state is not WorkflowState.COMMITTED
            or owned.operation != "paladin.human.owner.v1"
            or not isinstance(slot, str)
            or owned.result != expected
            or owned.request_hash != request_hash(expected)
        ):
            raise WorkflowError("invalid Q06 key ownership")
        return slot

    def _q06_evidence(
        self,
        key: str,
        operation: str,
        request: dict[str, Any],
        record: dict[str, Any],
        wing: str,
        room: str | None = None,
    ) -> None:
        if not isinstance(record, dict) or record.keys() != {"request", "result", "evidence"}:
            raise WorkflowError("invalid Q06 committed receipt")
        result, reference = record["result"], record["evidence"]
        if (
            record["request"] != request
            or not isinstance(result, dict)
            or not isinstance(reference, dict)
        ):
            raise WorkflowError("invalid Q06 committed receipt")
        if reference.keys() != {"drawer_id", "source_identity", "content_sha256"}:
            raise WorkflowError("invalid Q06 evidence reference")
        drawer_id = reference["drawer_id"]
        if type(drawer_id) is not int or drawer_id <= 0:
            raise WorkflowError("invalid Q06 evidence identity")
        drawer = self.get(drawer_id)
        if drawer is None or drawer.wing != wing or (room is not None and drawer.room != room):
            raise WorkflowError("Q06 evidence is unavailable in the bound wing or room")
        body = json.dumps(
            {"operation": operation, "request_sha256": request_hash(request), "result": result},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        metadata = {
            "kind": "paladin.human",
            "operation": operation,
            "key": key,
            "run_id": request["run_id"],
            "attempt_id": request.get("attempt_id"),
            "plan_sha256": request["plan_sha256"],
            "map_sha256": request["map_sha256"],
            "item_id": request.get("item_id"),
        }
        if (
            drawer.content != body
            or drawer.metadata != metadata
            or reference["source_identity"] != self.portable_identity(drawer_id)
            or reference["content_sha256"] != hashlib.sha256(body.encode()).hexdigest()
            or (
                operation != "paladin.human.map.v1"
                and result.get("authority_verified") is not False
            )
        ):
            raise WorkflowError("Q06 evidence differs from its committed receipt")

    def paladin_human_receipt(self, idempotency_key: str, *, wing: str) -> WorkflowReceipt | None:
        """Return only a committed receipt owned by the requested wing."""
        if not idempotency_key.startswith(
            ("paladin.human.map:", "paladin.human.assignment:", "paladin.human.submission:")
        ):
            raise WorkflowError("invalid Q06 idempotency key")
        storage = self._q06_storage_key(idempotency_key, wing, create=False)
        if storage is None:
            return None
        receipt = self.workflow_receipt(storage)
        if receipt is None:
            return None
        if receipt.state is not WorkflowState.COMMITTED:
            raise WorkflowError("Q06 receipt is not committed")
        record = receipt.result
        if not isinstance(record, dict) or not isinstance(record.get("request"), dict):
            raise WorkflowError("invalid Q06 committed receipt")
        request = record["request"]
        self._q06_request(idempotency_key, receipt.operation, request)
        if receipt.request_hash != request_hash(request):
            raise WorkflowError("Q06 request hash differs from committed receipt")
        self._q06_evidence(idempotency_key, receipt.operation, request, record, wing)
        return replace(receipt, idempotency_key=idempotency_key)

    def paladin_human_pending_map(
        self, idempotency_key: str, *, wing: str, request: dict[str, Any]
    ) -> bool:
        """Check exact interrupted map work owned by one wing."""
        self._q06_request(idempotency_key, "paladin.human.map.v1", request)
        storage = self._q06_storage_key(idempotency_key, wing, create=False)
        if storage is None:
            return False
        receipt = self.workflow_receipt(storage)
        if receipt is None or receipt.state is WorkflowState.COMMITTED:
            return False
        if receipt.operation != "paladin.human.map.v1" or receipt.request_hash != request_hash(
            request
        ):
            raise IdempotencyConflictError("Q06 map is already bound to a different request")
        return True

    def paladin_human_execute_once(
        self,
        *,
        wing: str,
        room: str,
        idempotency_key: str,
        operation: str,
        request: dict[str, Any],
        action: Callable[[], dict[str, Any]],
    ) -> WorkflowExecution:
        """Persist one wing's Q06 action receipt under that wing's own key slot."""
        if self.transaction_active:
            raise WorkflowError("Q06 workflow cannot run inside a caller transaction")
        self._q06_request(idempotency_key, operation, request)
        storage = self._q06_storage_key(idempotency_key, wing, create=True)
        if storage is None:  # pragma: no cover - create=True always resolves
            raise WorkflowError("Q06 key ownership was not recorded")

        def checked_action() -> dict[str, Any]:
            record = action()
            self._q06_evidence(idempotency_key, operation, request, record, wing, room)
            return record

        try:
            execution = self.execute_once(
                idempotency_key=storage,
                operation=operation,
                request=request,
                action=checked_action,
            )
        except WorkflowError as exc:
            # Workflow messages name the internal slot; report the public key.
            if storage == idempotency_key or repr(storage) not in str(exc):
                raise
            message = str(exc).replace(repr(storage), repr(idempotency_key))
            raise type(exc)(message) from None
        if self.paladin_human_receipt(idempotency_key, wing=wing) is None:
            raise WorkflowError("Q06 workflow committed without bound evidence")
        return WorkflowExecution(
            receipt=replace(execution.receipt, idempotency_key=idempotency_key),
            replayed=execution.replayed,
        )

    def _managed_records(
        self,
        *,
        wing: str | None,
        key_prefix: str = "",
        include_events: bool = False,
        include_reconciliations: bool = False,
        include_closes: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                "SELECT idempotency_key, operation, request_hash, result FROM workflow_runs "
                "WHERE operation LIKE 'managed.%' AND state = 'committed'"
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"managed registry read failed: {exc}") from exc
        records = []
        for row in rows:
            shared = (
                (include_events and row["operation"] == "managed.event.v1")
                or (include_reconciliations and row["operation"] == "managed.reconcile.v1")
                or (include_closes and row["operation"] == "managed.close.v1")
            )
            if not row["idempotency_key"].startswith(key_prefix + "managed:") and not shared:
                continue
            try:
                record = json.loads(row["result"])
                binding = record["_managed"]
                valid = (
                    binding["operation"] == row["operation"]
                    and request_hash(binding["request"]) == row["request_hash"]
                    and isinstance(binding["evidence_ids"], list)
                    and all(type(key) is int and key > 0 for key in binding["evidence_ids"])
                )
            except (ValueError, TypeError, KeyError) as exc:
                raise MemoryStoreError("invalid committed managed registry record") from exc
            if not valid:
                raise MemoryStoreError("invalid committed managed registry record")
            if wing is None or binding["request"]["wing"] == wing:
                records.append(record)
        return records

    def _managed_event_identity_occupied(
        self, *, wing: str, room: str, session_id: str, sequence: int, event_id: str
    ) -> bool:
        return any(
            record["event_id"] == event_id
            or (
                record["_managed"]["request"]["wing"] == wing
                and record["session_id"] == session_id
                and record["sequence"] == sequence
            )
            for record in self._managed_records(wing=None, include_events=True)
            if record["_managed"]["operation"] == "managed.event.v1"
        )

    def _task_records(self, *, wing: str) -> list[dict[str, Any]]:
        try:
            rows = self._conn.execute(
                "SELECT result FROM workflow_runs "
                "WHERE operation = 'task.checkpoint.v1' AND state = 'committed'"
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"task registry read failed: {exc}") from exc
        records = []
        for row in rows:
            try:
                record = json.loads(row["result"])
                state = record["_task"]
                valid = (
                    record["schema"] == "cairntir.task-checkpoint.v1"
                    and isinstance(record["task_id"], str)
                    and isinstance(state, dict)
                    and all(
                        type(record[name]) is int and record[name] > 0
                        for name in ("revision", "original_drawer_id", "checkpoint_drawer_id")
                    )
                    and record["status"] in {"active", "completed", "cancelled"}
                    and isinstance(state["wing"], str)
                    and isinstance(state["room"], str)
                    and isinstance(state["evidence_ids"], list)
                    and all(type(key) is int and key > 0 for key in state["evidence_ids"])
                    and {"parent_drawer_id", "completed", "outstanding", "next_action"}
                    <= state.keys()
                )
            except (ValueError, TypeError, KeyError) as exc:
                raise MemoryStoreError("invalid committed task registry record") from exc
            if not valid:
                raise MemoryStoreError("invalid committed task registry record")
            if state["wing"] == wing:
                records.append(record)
        return records

    def _question_records(self, *, wing: str) -> tuple[list[dict[str, Any]], set[int]]:
        try:
            rows = self._conn.execute(
                "SELECT operation, request_hash, result FROM workflow_runs "
                "WHERE operation IN ('cairntir.question-open.v1', "
                "'cairntir.question-resolve.v1') AND state = 'committed'"
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"question registry read failed: {exc}") from exc
        records = []
        for row in rows:
            try:
                record = json.loads(row["result"])
                payload = record["_question"].copy()
                payload.pop("resolution_sha256", None)
                valid = (
                    record["schema"] == "cairntir.question-receipt.v1"
                    and record["status"] == "committed"
                    and record["operation"] in {"open", "resolve"}
                    and row["operation"] == f"cairntir.question-{record['operation']}.v1"
                    and payload["schema"] == row["operation"]
                    and request_hash(payload) == row["request_hash"]
                    and isinstance(record["question_id"], str)
                    and type(record["question_drawer_id"]) is int
                    and record["question_drawer_id"] > 0
                    and (
                        record["resolution_drawer_id"] is None
                        if record["operation"] == "open"
                        else type(record["resolution_drawer_id"]) is int
                        and record["resolution_drawer_id"] > 0
                    )
                    and isinstance(payload["wing"], str)
                    and isinstance(payload["evidence"], list)
                    and all(
                        isinstance(ref, dict)
                        and type(ref.get("drawer_id")) is int
                        and ref["drawer_id"] > 0
                        for ref in payload["evidence"]
                    )
                )
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise MemoryStoreError("invalid committed question registry record") from exc
            if not valid:
                raise MemoryStoreError("invalid committed question registry record")
            if payload["wing"] == wing:
                records.append(record)
        return records, set()

    def _task_drawers(self, drawer_ids: Sequence[int]) -> dict[int, tuple[Drawer, WriteProvenance]]:
        records: dict[int, tuple[Drawer, WriteProvenance]] = {}
        try:
            for start in range(0, len(drawer_ids), 400):
                batch = drawer_ids[start : start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"SELECT * FROM drawers WHERE id IN ({placeholders})",  # noqa: S608
                    tuple(batch),
                ).fetchall()
                records.update((int(row["id"]), _context_record(row)) for row in rows)
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"task drawer read failed: {exc}") from exc
        return records

    def execute_once(
        self,
        *,
        idempotency_key: str,
        operation: str,
        request: dict[str, Any],
        action: Callable[[], dict[str, Any]],
        legacy_request: dict[str, Any] | None = None,
    ) -> WorkflowExecution:
        """Execute ``action`` atomically and replay its result on safe retries.

        A ``started`` receipt is committed before the operation begins. The
        operation's writes and its ``committed`` receipt then share one
        transaction. A crash can therefore leave only ``started`` or the
        complete result—never half a multi-drawer workflow.

        ``legacy_request`` is the narrower fingerprint an earlier release
        recorded for this operation. A receipt bound to it still matches,
        because that release kept no record of the fields added since. A
        committed one replays unchanged; an unfinished one is rebound to
        ``request``, so the run that finishes it fixes its identity.
        """
        key = idempotency_key.strip()
        op = operation.strip()
        if not key:
            raise ValueError("idempotency_key must be non-empty")
        if not op:
            raise ValueError("operation must be non-empty")
        try:
            fingerprint = request_hash(request)
            accepted = {fingerprint}
            if legacy_request is not None:
                accepted.add(request_hash(legacy_request))
        except ValueError as exc:
            raise WorkflowError(str(exc)) from exc

        replay: WorkflowReceipt | None = None
        now = datetime.now(UTC).isoformat()
        try:
            with self.transaction():
                existing = self.workflow_receipt(key)
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO workflow_runs(
                            idempotency_key, operation, request_hash, state,
                            attempt_count, started_at, updated_at, result, error
                        ) VALUES (?, ?, ?, ?, 1, ?, ?, NULL, NULL)
                        """,
                        (key, op, fingerprint, WorkflowState.STARTED.value, now, now),
                    )
                else:
                    if existing.operation != op or existing.request_hash not in accepted:
                        raise IdempotencyConflictError(
                            f"idempotency key {key!r} is already bound to a different request"
                        )
                    if existing.state is WorkflowState.COMMITTED:
                        replay = existing
                    else:
                        self._conn.execute(
                            """
                            UPDATE workflow_runs
                            SET state = ?, attempt_count = attempt_count + 1,
                                updated_at = ?, result = NULL, error = NULL, request_hash = ?
                            WHERE idempotency_key = ?
                            """,
                            (WorkflowState.STARTED.value, now, fingerprint, key),
                        )
        except sqlite3.Error as exc:
            raise WorkflowError(f"failed to prepare workflow {key!r}: {exc}") from exc

        if replay is not None:
            return WorkflowExecution(receipt=replay, replayed=True)

        try:
            with self.transaction():
                current = self.workflow_receipt(key)
                if current is not None and current.state is WorkflowState.COMMITTED:
                    return WorkflowExecution(receipt=current, replayed=True)
                result = action()
                if not isinstance(result, dict):
                    raise WorkflowError(  # noqa: TRY301 - validation must roll back action writes
                        f"workflow {key!r} returned a non-object result"
                    )
                try:
                    result_json = json.dumps(
                        result,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                except (TypeError, ValueError) as exc:
                    raise WorkflowError(
                        f"workflow {key!r} returned a non-JSON result: {exc}"
                    ) from exc
                updated_at = datetime.now(UTC).isoformat()
                self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET state = ?, updated_at = ?, result = ?, error = NULL
                    WHERE idempotency_key = ?
                    """,
                    (WorkflowState.COMMITTED.value, updated_at, result_json, key),
                )
        except BaseException as exc:
            try:
                self._mark_workflow_failed(key, str(exc))
            except WorkflowError as mark_exc:
                raise WorkflowError(
                    f"workflow {key!r} failed and its failure state could not be recorded"
                ) from mark_exc
            if isinstance(exc, sqlite3.Error):
                raise WorkflowError(f"workflow {key!r} failed: {exc}") from exc
            raise

        receipt = self.workflow_receipt(key)
        if receipt is None or receipt.state is not WorkflowState.COMMITTED:
            raise WorkflowError(f"workflow {key!r} committed without a durable receipt")
        return WorkflowExecution(receipt=receipt, replayed=False)

    def _mark_workflow_failed(self, idempotency_key: str, error: str) -> None:
        try:
            with self.transaction():
                self._conn.execute(
                    """
                    UPDATE workflow_runs
                    SET state = ?, updated_at = ?, error = ?, result = NULL
                    WHERE idempotency_key = ? AND state != 'committed'
                    """,
                    (
                        WorkflowState.FAILED.value,
                        datetime.now(UTC).isoformat(),
                        error[:4000],
                        idempotency_key,
                    ),
                )
        except sqlite3.Error as exc:
            raise WorkflowError(f"failed to record workflow failure: {exc}") from exc

    def embedding_status(self) -> EmbeddingSpaceStatus:
        """Return the current semantic-index integrity status."""
        try:
            return _embedding_status(self._conn, self._embedder)
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to inspect embedding space: {exc}") from exc

    def _require_embedding_space(self) -> EmbeddingSpaceStatus:
        if self._transaction_depth and self._bulk_embedding is not None:
            key, verified = self._bulk_embedding
            if key == self._bulk_embedding_key():
                return verified
        status = self.embedding_status()
        if not status.verified:
            raise EmbeddingSpaceError(
                f"semantic index is {status.state}: {status.detail}. "
                "Run `cairntir doctor`, then `cairntir reindex`."
            )
        self._dim = status.stored_dimension
        return status

    def _bulk_embedding_key(self) -> tuple[int, int, int, str]:
        return (
            self._conn.total_changes,
            int(self._conn.execute("PRAGMA schema_version").fetchone()[0]),
            int(self._conn.execute("PRAGMA temp.schema_version").fetchone()[0]),
            _chunked_space_id(self._embedder),
        )

    def _cache_verified_append(self, status: EmbeddingSpaceStatus, chunks: int) -> None:
        # BEGIN IMMEDIATE excludes other writers; the key detects intervening
        # local writes/DDL. Triggers make insert side effects unknown.
        if (
            self._transaction_depth
            and self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                "UNION ALL SELECT 1 FROM sqlite_temp_master WHERE type='trigger' LIMIT 1"
            ).fetchone()
            is None
        ):
            self._bulk_embedding = (
                self._bulk_embedding_key(),
                replace(
                    status,
                    drawer_count=status.drawer_count + 1,
                    vector_count=status.vector_count + chunks,
                ),
            )
        else:
            self._bulk_embedding = None

    def reindex_embeddings(
        self,
        *,
        batch_size: int = 64,
        _allow_dimension_change: bool = False,
        progress: _Progress | None = None,
    ) -> EmbeddingReindexResult:
        """Rebuild every vector, then atomically replace and identify the index."""
        return self._reindex_embeddings(
            batch_size=batch_size,
            allow_dimension_change=_allow_dimension_change,
            offline_schema7=False,
            progress=progress,
        )

    def _reindex_embeddings(
        self,
        *,
        batch_size: int,
        allow_dimension_change: bool,
        offline_schema7: bool,
        progress: _Progress | None = None,
    ) -> EmbeddingReindexResult:
        if batch_size <= 0:
            raise ValueError(f"batch_size must be positive, got {batch_size}")
        schema7 = int(self._conn.execute("PRAGMA user_version").fetchone()[0]) == 7
        if schema7 or offline_schema7:
            raise EmbeddingSpaceError("schema-7 store requires offline `cairntir reindex`")
        scope = self._write_scope
        declared_dimension = self._embedder.dimension
        existing_dimension = _vector_dimension(self._conn)
        existing_filters = _vector_columns(self._conn) >= _VECTOR_FILTER_COLUMNS
        existing_chunks = _vector_columns(self._conn) >= {"chunk_id", "drawer_id"}
        requires_schema_rebuild = (
            existing_dimension != declared_dimension or not existing_filters or not existing_chunks
        )
        if requires_schema_rebuild and not allow_dimension_change:
            raise EmbeddingSpaceError(
                "reindex must rebuild the sqlite-vec table for a dimension or "
                "prefilter-schema change; use the offline `cairntir reindex` command"
            )
        if allow_dimension_change:
            _create_chunk_table(self._conn)
        try:
            rows = self._conn.execute(
                "SELECT id, content, wing, room, layer, trust, valid_until, provenance "
                "FROM drawers ORDER BY id"
            ).fetchall()
            self._conn.execute("DROP TABLE IF EXISTS temp.cairntir_reindex_stage")
            self._conn.execute(
                "CREATE TEMP TABLE cairntir_reindex_stage ("
                "chunk_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "drawer_id INTEGER NOT NULL, start_char INTEGER NOT NULL, "
                "end_char INTEGER NOT NULL, embedding BLOB NOT NULL, "
                "wing TEXT NOT NULL, room TEXT NOT NULL, layer TEXT NOT NULL, "
                "trust TEXT NOT NULL, valid_until TEXT NOT NULL)"
            )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to prepare embedding reindex: {exc}") from exc

        try:
            if progress:
                progress("embedding", 0, len(rows))
            for start in range(0, len(rows), batch_size):
                batch = rows[start : start + batch_size]
                staged = []
                for row in batch:
                    self._validate_reindex_provenance(row)
                    for chunk_start, chunk_end, vector in _embedded_chunks(
                        self._embedder, str(row["content"]), declared_dimension
                    ):
                        staged.append(
                            (
                                int(row["id"]),
                                chunk_start,
                                chunk_end,
                                vector,
                                str(row["wing"]),
                                str(row["room"]),
                                str(row["layer"]),
                                str(row["trust"]),
                                str(row["valid_until"]),
                            )
                        )
                with scope():
                    self._conn.executemany(
                        "INSERT INTO cairntir_reindex_stage("
                        "drawer_id, start_char, end_char, embedding, wing, room, layer, "
                        "trust, valid_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        staged,
                    )
                if progress:
                    progress("embedding", start + len(batch), len(rows))

            if progress:
                progress("validation", 0, -1)
            generation = str(uuid4())
            with scope():
                if requires_schema_rebuild:
                    self._conn.execute("DROP TABLE vec_drawers")
                    _create_vector_table(self._conn, declared_dimension)
                else:
                    self._conn.execute("DELETE FROM vec_drawers")
                self._conn.execute("DELETE FROM embedding_chunks")
                self._conn.execute(
                    "INSERT INTO embedding_chunks("
                    "chunk_id, drawer_id, generation, start_char, end_char) "
                    "SELECT chunk_id, drawer_id, ?, start_char, end_char "
                    "FROM cairntir_reindex_stage ORDER BY chunk_id",
                    (generation,),
                )
                self._conn.execute(
                    "INSERT INTO vec_drawers("
                    "chunk_id, embedding, drawer_id, wing, room, layer, trust, valid_until) "
                    "SELECT chunk_id, embedding, drawer_id, wing, room, layer, trust, valid_until "
                    "FROM cairntir_reindex_stage ORDER BY chunk_id"
                )
                self._stamp_embedding_metadata(
                    dimension=declared_dimension,
                    generation=generation,
                )
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._dim = declared_dimension
            status = self.embedding_status()
            self._require_verified_reindex(status)
            result = EmbeddingReindexResult(
                drawer_count=len(rows),
                dimension=declared_dimension,
                space_id=_chunked_space_id(self._embedder),
                generation=generation,
            )
        except sqlite3.Error as exc:
            self._drop_reindex_stage()
            raise MemoryStoreError(f"failed to rebuild embedding index: {exc}") from exc
        except (EmbeddingError, EmbeddingSpaceError, ProvenanceError, ValueError):
            self._drop_reindex_stage()
            raise
        self._drop_reindex_stage()
        return result

    def _drop_reindex_stage(self) -> None:
        try:
            self._conn.execute("DROP TABLE IF EXISTS temp.cairntir_reindex_stage")
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to clean up embedding reindex stage: {exc}") from exc

    @staticmethod
    def _validate_reindex_provenance(row: sqlite3.Row) -> None:
        try:
            provenance = WriteProvenance.from_json(str(row["provenance"]))
        except ValueError as exc:
            raise ProvenanceError(f"drawer {int(row['id'])} has invalid provenance: {exc}") from exc
        if (
            str(row["trust"]) != provenance.trust.value
            or str(row["valid_until"]) != provenance.effective_valid_until
        ):
            raise ProvenanceError(
                f"drawer {int(row['id'])} provenance does not match trust prefilters"
            )

    @staticmethod
    def _require_verified_reindex(status: EmbeddingSpaceStatus) -> None:
        if not status.verified:
            raise EmbeddingSpaceError(f"reindex completed but verification failed: {status.detail}")

    def add(
        self,
        drawer: Drawer,
        *,
        provenance: WriteProvenance | None = None,
        model: str | None = None,
    ) -> Drawer:
        """Insert a drawer and return a copy with its assigned id.

        ``model`` records which model authored this specific drawer. It is a
        per-write argument because no host tells the MCP subprocess what it is
        running; the agent doing the writing is the only party that knows.
        Omitting it leaves the receipt's existing value, normally "unknown".

        Raises:
            ContentIntegrityError: when the content carries the fingerprint
                of a swallowed tool-call envelope. This is the write-time half
                of what ``scripts/check_store_health.py`` rule 3 detects after
                the fact; refusing here is what stops the recurrence instead
                of repairing it months later.
            AnchorError: when ``metadata.anchors`` is present but malformed.
                Every write path is held to the shape ``recall_for_change``
                reads, not only the MCP one.
        """
        _guard_write_integrity(drawer)
        status = self._require_embedding_space()
        if status.stored_dimension is None or status.generation is None:
            raise EmbeddingSpaceError("verified chunk index has incomplete metadata")
        chunks = _embedded_chunks(self._embedder, drawer.content, status.stored_dimension)
        receipt = (provenance or self._write_provenance).for_write(model=model)
        try:
            with self._write_scope():
                cur = self._conn.execute(
                    """
                    INSERT INTO drawers (
                        wing, room, content, layer, metadata, created_at,
                        claim, predicted_outcome, observed_outcome, delta, supersedes_id,
                        last_accessed_at, access_count, belief_mass, trust, valid_until,
                        provenance
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        drawer.wing,
                        drawer.room,
                        drawer.content,
                        drawer.layer.value,
                        json.dumps(drawer.metadata, sort_keys=True),
                        drawer.created_at.isoformat(),
                        drawer.claim,
                        drawer.predicted_outcome,
                        drawer.observed_outcome,
                        drawer.delta,
                        drawer.supersedes_id,
                        drawer.created_at.isoformat(),
                        max(drawer.belief_mass, 0.0),
                        receipt.trust.value,
                        receipt.effective_valid_until,
                        receipt.to_json(),
                    ),
                )
                drawer_id = int(cur.lastrowid or 0)
                for start, end, vector in chunks:
                    chunk_id = int(
                        self._conn.execute(
                            "INSERT INTO embedding_chunks("
                            "drawer_id, generation, start_char, end_char) VALUES (?, ?, ?, ?)",
                            (drawer_id, status.generation, start, end),
                        ).lastrowid
                        or 0
                    )
                    self._conn.execute(
                        "INSERT INTO vec_drawers("
                        "chunk_id, embedding, drawer_id, wing, room, layer, trust, valid_until) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            chunk_id,
                            vector,
                            drawer_id,
                            drawer.wing,
                            drawer.room,
                            drawer.layer.value,
                            receipt.trust.value,
                            receipt.effective_valid_until,
                        ),
                    )
                self._conn.execute(
                    "INSERT INTO portable_records(identity, drawer_id) VALUES (?, ?)",
                    (str(uuid4()), drawer_id),
                )
                self._capture_portable_record(drawer_id)
                self._cache_verified_append(status, len(chunks))
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to add drawer: {exc}") from exc
        return drawer.model_copy(update={"id": drawer_id})

    @contextmanager
    def untracked_reads(self) -> Iterator[None]:
        """Keep a synchronous batch of lookups out of the forgetting curve."""
        previous = self._track_access
        self._track_access = False
        try:
            yield
        finally:
            self._track_access = previous

    def get(self, drawer_id: int) -> Drawer | None:
        """Return a drawer by id, or ``None`` if missing.

        A successful fetch bumps ``access_count`` and refreshes
        ``last_accessed_at``. This is the replay signal the v0.3 forgetting
        curve reads from; drawers that are never retrieved grow stale and
        drift to a cold layer.
        """
        drawer = self._read_drawer(drawer_id)
        if drawer is not None and self._track_access:
            self._touch(drawer_id)
        return drawer

    def _read_drawer(self, drawer_id: int) -> Drawer | None:
        try:
            row = self._conn.execute("SELECT * FROM drawers WHERE id = ?", (drawer_id,)).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to fetch drawer {drawer_id}: {exc}") from exc
        return _row_to_drawer(row) if row is not None else None

    def _iteration_artifact_attach(
        self, iteration_id: int, kind: str, label: str, data: bytes
    ) -> dict[str, Any]:
        from cairntir.iteration_artifacts import _store_operation

        result: dict[str, Any] = _store_operation(self, "attach", iteration_id, kind, label, data)
        return result

    def _iteration_artifact_refs(self, iteration_id: int) -> list[dict[str, Any]]:
        from cairntir.iteration_artifacts import _store_operation

        result: list[dict[str, Any]] = _store_operation(self, "refs", iteration_id)
        return result

    def _iteration_artifact_blob(
        self, iteration_id: int, artifact_id: int
    ) -> tuple[dict[str, Any], bytes | None] | None:
        from cairntir.iteration_artifacts import _store_operation

        result: tuple[dict[str, Any], bytes | None] | None = _store_operation(
            self, "blob", iteration_id, artifact_id
        )
        return result

    def get_provenance(self, drawer_id: int) -> WriteProvenance | None:
        """Return the immutable write receipt for one drawer."""
        try:
            row = self._conn.execute(
                "SELECT provenance FROM drawers WHERE id = ?",
                (drawer_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            message = f"failed to fetch provenance for drawer {drawer_id}: {exc}"
            raise MemoryStoreError(message) from exc
        if row is None:
            return None
        try:
            return WriteProvenance.from_json(str(row["provenance"]))
        except ValueError as exc:
            raise ProvenanceError(f"drawer {drawer_id} has invalid provenance: {exc}") from exc

    def context_candidates(
        self, *, wing: str, limit: int | None = None
    ) -> tuple[list[tuple[Drawer, WriteProvenance]], int]:
        """Read candidates and their receipts without validity filtering or access writes."""
        try:
            total = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM drawers WHERE wing = ?", (wing,)
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                "SELECT * FROM drawers WHERE wing = ? ORDER BY id DESC LIMIT ?",
                (wing, limit if limit is not None else -1),
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"context candidate read failed: {exc}") from exc
        return [_context_record(row) for row in rows], total

    def context_relatives(
        self, *, wing: str, drawer_ids: Sequence[int]
    ) -> list[tuple[Drawer, WriteProvenance]]:
        """Read complete same-wing relationship families independently of relevance."""
        records: dict[int, tuple[Drawer, WriteProvenance]] = {}
        try:
            for start in range(0, len(drawer_ids), 400):
                batch = drawer_ids[start : start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"""
                    WITH RECURSIVE family(id, supersedes_id) AS (
                        SELECT id, supersedes_id FROM drawers
                        WHERE wing = ? AND id IN ({placeholders})
                        UNION
                        SELECT d.id, d.supersedes_id FROM drawers d JOIN family f
                        ON d.supersedes_id = f.id OR d.id = f.supersedes_id
                        WHERE d.wing = ?
                    )
                    SELECT d.* FROM drawers d JOIN family f ON d.id = f.id ORDER BY d.id
                    """,  # noqa: S608 - only placeholder count is interpolated
                    (wing, *batch, wing),
                ).fetchall()
                records.update((int(row["id"]), _context_record(row)) for row in rows)
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"context relationship read failed: {exc}") from exc
        return [records[key] for key in sorted(records)]

    def context_similarities(self, query: str, drawer_ids: Sequence[int]) -> dict[int, float]:
        """Score stored vectors without touching drawers, beliefs, or the semantic index."""
        if not drawer_ids:
            return {}
        status = self._require_embedding_space()
        if len(query) > _chunk_window(self._embedder):
            raise EmbeddingSpaceError("task query exceeds the bounded embedding window")
        from cairntir.memory.embeddings import embed_query_readonly

        vector = embed_query_readonly(self._embedder, query)
        if len(vector) != status.stored_dimension or not all(math.isfinite(x) for x in vector):
            raise EmbeddingSpaceError("task query embedding has invalid dimension or values")
        if not any(vector):
            raise EmbeddingError("task query embedding has zero magnitude")
        scores: dict[int, float] = {}
        try:
            for start in range(0, len(drawer_ids), 400):
                batch = drawer_ids[start : start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    "SELECT drawer_id, vec_distance_cosine(embedding, ?) AS distance "  # noqa: S608
                    f"FROM vec_drawers WHERE drawer_id IN ({placeholders})",
                    (_pack(vector), *batch),
                ).fetchall()
                for row in rows:
                    score = 1.0 - float(row["distance"])
                    if not math.isfinite(score):
                        raise EmbeddingSpaceError("task candidate embedding has invalid values")
                    drawer_id = int(row["drawer_id"])
                    scores[drawer_id] = max(score, scores.get(drawer_id, -math.inf))
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"context vector read failed: {exc}") from exc
        if len(scores) != len(set(drawer_ids)):
            raise EmbeddingSpaceError(
                "task candidates are missing stored vectors; reindex required"
            )
        return scores

    def _touch(self, drawer_id: int, *, now: datetime | None = None) -> None:
        """Bump access_count and stamp last_accessed_at for one drawer."""
        stamp = (now or datetime.now(UTC)).isoformat()
        try:
            with self._write_scope():
                self._conn.execute(
                    "UPDATE drawers SET access_count = access_count + 1,"
                    " last_accessed_at = ? WHERE id = ?",
                    (stamp, drawer_id),
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to touch drawer {drawer_id}: {exc}") from exc

    def update_layer(self, drawer_id: int, layer: Layer) -> None:
        """Move a drawer to a new retrieval layer. Never deletes."""
        try:
            with self._write_scope():
                cur = self._conn.execute(
                    "UPDATE drawers SET layer = ? WHERE id = ?",
                    (layer.value, drawer_id),
                )
                if cur.rowcount == 0:
                    raise MemoryStoreError(f"no drawer with id {drawer_id} to update_layer")
                self._conn.execute(
                    "UPDATE vec_drawers SET layer = ? WHERE drawer_id = ?",
                    (layer.value, drawer_id),
                )
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to update layer for drawer {drawer_id}: {exc}") from exc

    def add_anchors(
        self, drawer_id: int, anchors: Sequence[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Attach structural anchors to an existing drawer. Returns the merged list.

        Anchors point a drawer at a code location so
        :func:`cairntir.memory.anchors.recall_for_change` can surface it when
        that file changes. New drawers can carry anchors at write time; this
        exists for the retroactive case — a corpus written before anchors
        existed cannot otherwise participate at all.

        **Append-only, and content is never touched.** Existing anchors are
        preserved, duplicates are collapsed, and nothing is removed. This is
        the same controlled mutation :meth:`update_layer` already performs:
        retrieval routing changes, the verbatim floor does not.
        """
        drawer = self._read_drawer(drawer_id)
        if drawer is None:
            raise MemoryStoreError(f"no drawer with id {drawer_id} to add_anchors")

        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        existing = drawer.metadata.get("anchors")
        candidates: list[Any] = list(existing) if isinstance(existing, list) else []
        candidates.extend(anchors)
        for entry in candidates:
            if not isinstance(entry, dict):
                raise MemoryStoreError(
                    f"anchor entries must be objects, got {type(entry).__name__}"
                )
            path = entry.get("path")
            if not isinstance(path, str) or not path.strip():
                raise MemoryStoreError("each anchor requires a non-empty string 'path'")
            fingerprint = f"{path}\x00{entry.get('symbol') or ''}"
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            merged.append(entry)

        metadata = {**drawer.metadata, "anchors": merged}
        payload = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        try:
            with self._write_scope():
                cur = self._conn.execute(
                    "UPDATE drawers SET metadata = ? WHERE id = ?",
                    (payload, drawer_id),
                )
                if cur.rowcount == 0:
                    raise MemoryStoreError(f"no drawer with id {drawer_id} to add_anchors")
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to add anchors to drawer {drawer_id}: {exc}") from exc
        return merged

    def repair_anchors(self, drawer_id: int) -> list[dict[str, Any]]:
        """Coerce a drawer's legacy string anchors into object form. Returns the list.

        Agents writing through ``cairntir_remember`` had no way to see the
        anchor contract -- the tool declared ``metadata`` as a bare object --
        so they guessed a list of plain paths, ``["a.rs", "b.toml"]``, where
        the reader requires ``[{"path": "a.rs"}]``. Those rows are invisible
        to :func:`cairntir.memory.anchors.recall_for_change`.

        :meth:`add_anchors` cannot fix them. It validates the *merged* list,
        so it reads the existing bad entries and refuses before it can append
        anything -- the repair tool was blocked by exactly the damage it
        needed to repair. Hence this method.

        Coercion is deliberately limited to the one case that is not a guess:
        a bare string could only ever have meant a path. An object with no
        recoverable ``path``, a number, a nested list -- those are left to a
        human, loudly. Repairing by guessing would be the same class of
        silent drift that caused the defect.

        Idempotent, metadata-only, and duplicate-collapsing on the same
        fingerprint as :meth:`add_anchors`. The verbatim content never moves,
        and nothing is written unless every entry validates first.
        """
        drawer = self._read_drawer(drawer_id)
        if drawer is None:
            raise MemoryStoreError(f"no drawer with id {drawer_id} to repair_anchors")

        raw = drawer.metadata.get("anchors")
        if raw is None:
            raise MemoryStoreError(f"drawer {drawer_id} has no anchors to repair")
        if not isinstance(raw, list):
            raise MemoryStoreError(
                f"drawer {drawer_id} metadata.anchors must be a list, got {type(raw).__name__}"
            )

        repaired: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, entry in enumerate(raw):
            if isinstance(entry, str):
                candidate: dict[str, Any] = {"path": entry}
            elif isinstance(entry, dict):
                candidate = entry
            else:
                raise MemoryStoreError(
                    f"drawer {drawer_id} metadata.anchors[{index}] cannot be repaired: "
                    f"expected an object or a path string, got {type(entry).__name__}"
                )
            path = candidate.get("path")
            if not isinstance(path, str) or not path.strip():
                raise MemoryStoreError(
                    f"drawer {drawer_id} metadata.anchors[{index}] cannot be repaired: "
                    "no non-empty string 'path' to recover"
                )
            fingerprint = f"{path}\x00{candidate.get('symbol') or ''}"
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            repaired.append(candidate)

        if repaired == raw:
            # Already healthy. A no-op must not churn the row or its metadata.
            return repaired

        metadata = {**drawer.metadata, "anchors": repaired}
        payload = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        try:
            with self._write_scope():
                cur = self._conn.execute(
                    "UPDATE drawers SET metadata = ? WHERE id = ?",
                    (payload, drawer_id),
                )
                if cur.rowcount == 0:
                    raise MemoryStoreError(f"no drawer with id {drawer_id} to repair_anchors")
        except sqlite3.Error as exc:
            raise MemoryStoreError(
                f"failed to repair anchors on drawer {drawer_id}: {exc}"
            ) from exc
        return repaired

    def legacy_migration_drawer_ids(self) -> list[int]:
        """Return the ids of drawers still carrying the v6-migration ``untrusted`` stamp.

        Read-only. This is the dry-run surface for :meth:`reattest_legacy_trust`
        -- the same targeting, no writes.
        """
        return [drawer_id for drawer_id, _ in self._legacy_migration_receipts()]

    def _legacy_migration_receipts(self) -> list[tuple[int, WriteProvenance]]:
        try:
            rows = self._conn.execute(
                "SELECT id, provenance FROM drawers WHERE trust = ?",
                (TrustLevel.UNTRUSTED.value,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to read legacy migration receipts: {exc}") from exc
        targets: list[tuple[int, WriteProvenance]] = []
        for row in rows:
            try:
                receipt = WriteProvenance.from_json(str(row["provenance"]))
            except ValueError as exc:
                raise MemoryStoreError(
                    f"drawer {int(row['id'])} has invalid provenance: {exc}"
                ) from exc
            if receipt.host == "legacy" and receipt.capture_path == "pre-v6-migration":
                targets.append((int(row["id"]), receipt))
        return targets

    def reattest_legacy_trust(self) -> list[int]:
        """Re-attest the v6-migration drawers from ``untrusted`` to ``legacy_migrated``.

        The v6 migration (2026-07-29) stamped every pre-provenance row with
        :func:`legacy_provenance`, whose trust is ``UNTRUSTED`` -- a migration
        artifact, not a judgement. It renders a security banner over drawers
        that are simply old, training every agent to ignore the banner. This
        corrects the label on exactly those rows and no others: only receipts
        that are the migration stamp itself move (``UNTRUSTED`` is also the
        default for new writes, so genuinely untrusted drawers are not swept).

        Keeps all three trust copies consistent -- the ``drawers.trust``
        column, the ``provenance`` receipt, and the ``vec_drawers.trust``
        prefilter column. Metadata-only and idempotent; verbatim content never
        moves and no embedding is recomputed. Returns the re-attested ids.
        """
        targets = self._legacy_migration_receipts()
        reattested: list[int] = []
        if not targets:
            return reattested
        try:
            with self.transaction():
                for drawer_id, receipt in targets:
                    updated = receipt.with_trust(TrustLevel.LEGACY_MIGRATED)
                    self._conn.execute(
                        "UPDATE drawers SET trust = ?, provenance = ? WHERE id = ?",
                        (
                            TrustLevel.LEGACY_MIGRATED.value,
                            updated.to_json(),
                            drawer_id,
                        ),
                    )
                    self._conn.execute(
                        "UPDATE vec_drawers SET trust = ? WHERE drawer_id = ?",
                        (TrustLevel.LEGACY_MIGRATED.value, drawer_id),
                    )
                    reattested.append(drawer_id)
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to re-attest legacy trust: {exc}") from exc
        return reattested

    def reinforce(self, drawer_id: int, *, amount: float = 1.0) -> float:
        """Raise a drawer's ``belief_mass`` by ``amount``. Returns the new mass.

        Belief mass is a scalar, neutral at 1.0. Reinforcement is how the
        system records that a retrieval was actually useful in context.
        The retrieval distribution itself is the belief: no training loop,
        no loss function, just replay-weighted mass.
        """
        return self._adjust_mass(drawer_id, amount)

    def weaken(self, drawer_id: int, *, amount: float = 1.0) -> float:
        """Lower a drawer's ``belief_mass`` by ``amount``. Clamped at 0.

        Used when a retrieval was dead weight — irrelevant to the query
        the user actually cared about. Never deletes the drawer; the
        verbatim content is the floor.
        """
        return self._adjust_mass(drawer_id, -amount)

    def _adjust_mass(self, drawer_id: int, delta: float) -> float:
        try:
            with self._write_scope():
                cur = self._conn.execute(
                    "UPDATE drawers SET belief_mass = MAX(0.0, belief_mass + ?) WHERE id = ?",
                    (delta, drawer_id),
                )
                if cur.rowcount == 0:
                    raise MemoryStoreError(f"no drawer with id {drawer_id} to adjust mass")
                row = self._conn.execute(
                    "SELECT belief_mass FROM drawers WHERE id = ?", (drawer_id,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"failed to adjust belief_mass for {drawer_id}: {exc}") from exc
        return float(row["belief_mass"])

    def stale_ids(
        self,
        *,
        older_than: datetime,
        layer: Layer,
        wing: str | None = None,
    ) -> list[int]:
        """Return ids of drawers in ``layer`` untouched since ``older_than``.

        The forgetting curve reads this to decide which drawers to demote.
        Never includes drawers that have been accessed since the cutoff.
        """
        sql = (
            "SELECT id FROM drawers"
            " WHERE layer = ? AND last_accessed_at IS NOT NULL"
            " AND last_accessed_at < ?"
        )
        params: list[Any] = [layer.value, older_than.isoformat()]
        if wing is not None:
            sql += " AND wing = ?"
            params.append(wing)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"stale_ids failed: {exc}") from exc
        return [int(r["id"]) for r in rows]

    def list_by(
        self,
        *,
        wing: str | None = None,
        room: str | None = None,
        layer: Layer | None = None,
        limit: int | None = 100,
        include_expired: bool = False,
    ) -> list[Drawer]:
        """Return drawers filtered by wing/room/layer, most recent first.

        ``limit=None`` returns every match. Several callers used to pass a
        bare ``10_000`` to mean "all", which silently became "the newest ten
        thousand" on a bigger store — an incomplete answer delivered with the
        confidence of a complete one. Completeness is now something a caller
        asks for explicitly.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if not include_expired:
            clauses.append("valid_until > ?")
            params.append(datetime.now(UTC).isoformat())
        if wing is not None:
            clauses.append("wing = ?")
            params.append(wing)
        if room is not None:
            clauses.append("room = ?")
            params.append(room)
        if layer is not None:
            clauses.append("layer = ?")
            params.append(layer.value)
        # clauses are static strings; user values are bound as parameters below.
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM drawers {where} ORDER BY id DESC"  # noqa: S608
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"list_by failed: {exc}") from exc
        return [_row_to_drawer(r) for r in rows]

    def has_content_since(self, *, wing: str, content: str, created_at: datetime) -> bool:
        """True when the wing already contains this exact later content."""
        sql = (
            "SELECT EXISTS(SELECT 1 FROM drawers "
            "WHERE wing = ? AND content = ? AND created_at >= ? AND valid_until > ?) AS present"
        )
        params = (
            wing,
            content,
            created_at.astimezone(UTC).isoformat(),
            datetime.now(UTC).isoformat(),
        )
        try:
            row = self._conn.execute(sql, params).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"has_content_since failed: {exc}") from exc
        return bool(row["present"])

    def wing_exists(self, wing: str, *, include_expired: bool = False) -> bool:
        """True when ``wing`` holds at least one drawer. SQL ``EXISTS``, not a scan.

        The unknown-wing notice only needs a yes/no. ``list_by(limit=1)``
        still materialises a full row — content, metadata, provenance —
        to answer a boolean. Jarvis's P3 on the 1.7.0 review: call sites
        that only check existence should not load objects. Not urgent at
        a few thousand drawers; cheap to make honest now.
        """
        clauses = ["wing = ?"]
        params: list[Any] = [wing]
        if not include_expired:
            clauses.append("valid_until > ?")
            params.append(datetime.now(UTC).isoformat())
        where = " AND ".join(clauses)
        sql = f"SELECT EXISTS(SELECT 1 FROM drawers WHERE {where}) AS present"  # noqa: S608
        try:
            row = self._conn.execute(sql, params).fetchone()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"wing_exists failed: {exc}") from exc
        return bool(row["present"])

    def content_lengths(
        self, *, wing: str | None = None, include_expired: bool = False
    ) -> list[int]:
        """Return every drawer's content length, ascending.

        ``LENGTH(content)`` in SQL rather than ``len(d.content)`` over
        materialised drawers. ``cost.py`` — the module whose entire job is
        honest measurement — was loading up to ten thousand full drawers to
        read their sizes, then reporting percentages over that truncated
        sample as if they described the corpus. On a store past the cap the
        headline "N of M drawers exceed the window" was simply wrong, and
        wrong in the flattering direction.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if not include_expired:
            clauses.append("valid_until > ?")
            params.append(datetime.now(UTC).isoformat())
        if wing is not None:
            clauses.append("wing = ?")
            params.append(wing)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT LENGTH(content) AS n FROM drawers {where} ORDER BY n"  # noqa: S608
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"content_lengths failed: {exc}") from exc
        return [int(row["n"]) for row in rows]

    def wing_counts(self, *, include_expired: bool = False) -> dict[str, int]:
        """Return ``{wing: drawer_count}`` for every wing in the store.

        A ``GROUP BY``, not a scan. The caller that needed this was building
        the same dict in Python from ``list_by(limit=10_000)`` — materialising
        up to ten thousand full drawers, content and all, on an error path
        inside a stdio call, and then summing the *capped* result to report a
        total. Past the cap it under-reported with complete confidence, which
        is the same "confidently wrong about how much is here" failure the
        caller exists to prevent.
        """
        clauses = "" if include_expired else "WHERE valid_until > ?"
        params: list[Any] = [] if include_expired else [datetime.now(UTC).isoformat()]
        sql = f"SELECT wing, COUNT(*) AS n FROM drawers {clauses} GROUP BY wing"  # noqa: S608
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"wing_counts failed: {exc}") from exc
        return {str(row["wing"]): int(row["n"]) for row in rows}

    def search(
        self,
        query: str,
        *,
        wing: str | None = None,
        room: str | None = None,
        layer: Layer | None = None,
        limit: int = 10,
        rerank_by_belief: bool = True,
        trust: TrustLevel | None = None,
        include_expired: bool = False,
    ) -> list[tuple[Drawer, float]]:
        """Semantic-search drawers. Returns ``(drawer, distance)`` pairs, closest first.

        When ``rerank_by_belief`` is ``True`` (the default) the results are
        reordered by :mod:`cairntir.memory.belief`'s effective-distance
        scorer, which folds in each drawer's ``belief_mass`` and a boost
        for any recorded surprise in its ``delta`` field. The raw vector
        distance is still returned in the tuple so callers can inspect
        semantic closeness; only the ordering changes. Set
        ``rerank_by_belief=False`` to get pure vector order.
        """
        status = self._require_embedding_space()
        if limit <= 0 or status.vector_count == 0:
            return []
        if len(query) > _chunk_window(self._embedder):
            raise EmbeddingSpaceError("query exceeds the bounded embedding window")
        if self._track_access:
            vector = _embed_one(self._embedder, query)
        else:
            from cairntir.memory.embeddings import embed_query_readonly

            vector = embed_query_readonly(self._embedder, query)
        if len(vector) != status.stored_dimension:
            raise EmbeddingSpaceError(
                f"embedding dimension mismatch: expected {status.stored_dimension}, "
                f"got {len(vector)}"
            )
        clauses = ["1"]
        filter_params: list[Any] = []
        if not include_expired:
            clauses.append("v.valid_until > ?")
            filter_params.append(datetime.now(UTC).isoformat())
        if trust is not None:
            clauses.append("v.trust = ?")
            filter_params.append(trust.value)
        if wing is not None:
            clauses.append("v.wing = ?")
            filter_params.append(wing)
        if room is not None:
            clauses.append("v.room = ?")
            filter_params.append(room)
        if layer is not None:
            clauses.append("v.layer = ?")
            filter_params.append(layer.value)
        where = " AND ".join(clauses)
        packed = _pack(vector)
        k = min(status.vector_count, _VEC_KNN_LIMIT)
        try:
            rows = self._conn.execute(
                f"""
                SELECT d.*, v.distance AS distance
                FROM vec_drawers v
                JOIN drawers d ON d.id = v.drawer_id
                WHERE v.embedding MATCH ? AND k = ? AND {where}
                ORDER BY v.distance
                """,  # noqa: S608 — clauses are static; values remain bound parameters
                [packed, k, *filter_params],
            ).fetchall()
            results = _nearest_distinct_drawers(rows, limit)
            if len(results) < limit and len(rows) == _VEC_KNN_LIMIT:
                # The engine's limit ended the list early and chunks of the same
                # drawers filled it, so other in-scope drawers may remain unseen.
                rows = self._conn.execute(
                    f"""
                    SELECT d.*, vec_distance_L2(v.embedding, ?) AS distance
                    FROM vec_drawers v
                    JOIN drawers d ON d.id = v.drawer_id
                    WHERE {where}
                    ORDER BY distance
                    """,  # noqa: S608 — clauses are static; values remain bound parameters
                    [packed, *filter_params],
                ).fetchall()
                results = _nearest_distinct_drawers(rows, limit)
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"search failed: {exc}") from exc

        # Touch hits so the forgetting curve treats them as fresh. Done
        # after scoring so the update doesn't perturb the ranking read.
        if self._track_access:
            for drawer, _ in results:
                if drawer.id is not None:
                    self._touch(drawer.id)
        if rerank_by_belief:
            results = rerank_results(results)
        return results


def _nearest_distinct_drawers(rows: list[sqlite3.Row], limit: int) -> list[tuple[Drawer, float]]:
    """Keep each drawer's closest chunk from distance-ordered rows, up to ``limit`` drawers."""
    results: list[tuple[Drawer, float]] = []
    seen: set[int] = set()
    for row in rows:
        drawer_id = int(row["id"])
        if drawer_id in seen:
            continue
        seen.add(drawer_id)
        results.append((_row_to_drawer(row), float(row["distance"])))
        if len(results) >= limit:
            break
    return results


def _copy_locked_database(source: Path, destination: Path) -> None:
    """Snapshot in a separate process, retaining cold-store purity and live WAL readers.

    SQLite's PENDING/RESERVED/SHARED locking bytes occupy 512 bytes at 1 GiB.
    Cold stores are copied under an exclusive lock. Live WAL stores use a
    shared lifecycle pin and SQLite's read-only online backup. POSIX locks
    belong to the process: source handles must remain in this helper only.
    """
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            _snapshot_database_attempt(source, destination, deadline)
        except _SnapshotBusyError:
            time.sleep(0.025)
        else:
            return
    raise MemoryStoreError("task snapshot timed out waiting for the database lock")


class _SnapshotBusyError(MemoryStoreError):
    """A source lock or lifecycle transition permits a bounded retry."""


def _snapshot_database_attempt(source: Path, destination: Path, deadline: float) -> None:
    with source.open("rb" if sys.platform == "win32" else "r+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0x40000000)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 512)
            else:
                import fcntl

                fcntl.lockf(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB, 512, 0x40000000)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                raise
            with ExitStack() as held:
                with _snapshot_shared_lock(handle.fileno(), 0x40000000, 1):
                    held.enter_context(_snapshot_shared_lock(handle.fileno(), 0x40000002, 510))
                handle.seek(18)
                if handle.read(2) != b"\x02\x02" or not all(
                    path.is_file() for path in _sidecar_paths(source)
                ):
                    raise _SnapshotBusyError(
                        "task snapshot is waiting for stable WAL sidecars"
                    ) from exc
                _backup_live_database(source, destination, deadline)
            return
        handle.seek(0)
        with destination.open("xb") as target:
            shutil.copyfileobj(handle, target)
        for suffix in ("-wal", "-journal"):
            sidecar = source.with_name(source.name + suffix)
            if sidecar.exists():
                shutil.copyfile(sidecar, destination.with_name(destination.name + suffix))


@contextmanager
def _snapshot_shared_lock(fd: int, start: int, length: int) -> Iterator[None]:
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class Overlapped(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(Overlapped),
        ]
        kernel.LockFileEx.restype = wintypes.BOOL
        kernel.UnlockFileEx.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(Overlapped),
        ]
        kernel.UnlockFileEx.restype = wintypes.BOOL
        native = msvcrt.get_osfhandle(fd)
        region = Overlapped(Offset=start)
        if not kernel.LockFileEx(native, 1, 0, length, 0, ctypes.byref(region)):
            error = ctypes.WinError(ctypes.get_last_error())
            if error.winerror in {32, 33}:
                raise _SnapshotBusyError("task snapshot source is locked") from error
            raise error
        try:
            yield
        finally:
            if not kernel.UnlockFileEx(native, 0, length, 0, ctypes.byref(region)):
                raise ctypes.WinError(ctypes.get_last_error())
    else:
        import fcntl

        try:
            fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, length, start)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise _SnapshotBusyError("task snapshot source is locked") from exc
            raise
        try:
            yield
        finally:
            fcntl.lockf(fd, fcntl.LOCK_UN, length, start)


def _backup_live_database(source: Path, destination: Path, deadline: float) -> None:
    def progress(_status: int, _remaining: int, _total: int) -> None:
        if _status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
            raise MemoryStoreError("task snapshot backup timed out")

    with closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=0.25)) as origin:
        origin.execute("PRAGMA query_only = ON")
        try:
            origin.execute("BEGIN")
            origin.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            if exc.sqlite_errorcode & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise _SnapshotBusyError("task snapshot source is locked") from exc
            raise
        with closing(sqlite3.connect(destination)) as target:
            origin.backup(target, pages=256, progress=progress, sleep=0.025)


def _context_record(row: sqlite3.Row) -> tuple[Drawer, WriteProvenance]:
    try:
        receipt = WriteProvenance.from_json(str(row["provenance"]))
    except ValueError as exc:
        raise ProvenanceError(f"drawer {row['id']} has invalid provenance") from exc
    return _row_to_drawer(row), receipt


def _row_to_drawer(row: sqlite3.Row) -> Drawer:
    keys = row.keys()

    def _opt(name: str) -> Any:
        return row[name] if name in keys else None

    supersedes = _opt("supersedes_id")
    mass = _opt("belief_mass")
    return Drawer(
        id=int(row["id"]),
        wing=str(row["wing"]),
        room=str(row["room"]),
        content=str(row["content"]),
        layer=Layer(row["layer"]),
        metadata=json.loads(row["metadata"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        claim=_opt("claim"),
        predicted_outcome=_opt("predicted_outcome"),
        observed_outcome=_opt("observed_outcome"),
        delta=_opt("delta"),
        supersedes_id=int(supersedes) if supersedes is not None else None,
        belief_mass=float(mass) if mass is not None else 1.0,
    )


def _row_to_workflow_receipt(row: sqlite3.Row) -> WorkflowReceipt:
    raw_result = row["result"]
    try:
        result = json.loads(str(raw_result)) if raw_result is not None else None
    except json.JSONDecodeError as exc:
        raise WorkflowError(
            f"workflow {str(row['idempotency_key'])!r} has an invalid stored result"
        ) from exc
    if result is not None and not isinstance(result, dict):
        raise WorkflowError(f"workflow {str(row['idempotency_key'])!r} result is not an object")
    try:
        state = WorkflowState(str(row["state"]))
        started_at = datetime.fromisoformat(str(row["started_at"]))
        updated_at = datetime.fromisoformat(str(row["updated_at"]))
    except ValueError as exc:
        raise WorkflowError(
            f"workflow {str(row['idempotency_key'])!r} has invalid lifecycle data"
        ) from exc
    return WorkflowReceipt(
        idempotency_key=str(row["idempotency_key"]),
        operation=str(row["operation"]),
        request_hash=str(row["request_hash"]),
        state=state,
        attempt_count=int(row["attempt_count"]),
        started_at=started_at,
        updated_at=updated_at,
        result=result,
        error=str(row["error"]) if row["error"] is not None else None,
    )
