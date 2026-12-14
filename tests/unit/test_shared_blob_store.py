"""Model files kept in the cache-wide Hugging Face blob store keep their identity.

Newer ``huggingface_hub`` releases store a large file once per cache, at
``<cache>/blobs/<2 hex>/<64 hex>``, and link each repository's blob to it.
A fresh install then failed with "embedding asset escapes its model directory"
(issue 186). Only that exact location is accepted.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from cairntir.errors import EmbeddingError
from cairntir.memory.artifacts import _file_entry, _is_shared_blob

HASH = "ab" + "c1" * 31
DATA = b"synthetic onnx bytes"


def _snapshot(cache: Path, repository: str = "models--synthetic--model") -> Path:
    snapshot = cache / repository / "snapshots" / "rev"
    (snapshot / "onnx").mkdir(parents=True)
    (cache / repository / "blobs").mkdir()
    return snapshot


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def _shared_layout(cache: Path, stored_at: Path) -> Path:
    """Build snapshot file -> repository blob -> ``stored_at`` and return the snapshot."""
    snapshot = _snapshot(cache)
    stored_at.parent.mkdir(parents=True, exist_ok=True)
    stored_at.write_bytes(DATA)
    blob = cache / "models--synthetic--model" / "blobs" / "etag"
    _link(blob, stored_at)
    _link(snapshot / "onnx" / "model.onnx", blob)
    return snapshot


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        (f"blobs/ab/{HASH}", True),
        (f"blobs/cd/{HASH}", False),
        (f"blobs/{HASH}", False),
        (f"blobs/ab/{HASH}.refs", False),
        (f"blobs/ab/{HASH[:-1]}", False),
        (f"blobs/ab/{HASH.upper()}", False),
        (f"blobs/ab/extra/{HASH}", False),
        (f"models--other--repository/blobs/{HASH}", False),
        (f"other/ab/{HASH}", False),
    ],
)
def test_only_the_shared_store_shape_is_recognised(
    tmp_path: Path, relative: str, expected: bool
) -> None:
    cache = tmp_path.resolve()
    assert _is_shared_blob(cache / relative, cache) is expected


def test_shared_store_outside_the_cache_is_not_recognised(tmp_path: Path) -> None:
    cache = (tmp_path / "cache").resolve()
    elsewhere = (tmp_path / "elsewhere").resolve()
    assert _is_shared_blob(elsewhere / "blobs" / "ab" / HASH, cache) is False


def test_asset_in_the_shared_store_has_the_plain_file_identity(tmp_path: Path) -> None:
    cache = (tmp_path / "linked").resolve()
    snapshot = _shared_layout(cache, cache / "blobs" / "ab" / HASH)

    plain_cache = (tmp_path / "plain").resolve()
    plain = _snapshot(plain_cache)
    (plain / "onnx" / "model.onnx").write_bytes(DATA)

    entry = _file_entry(snapshot, "onnx/model.onnx", cache)

    assert entry == _file_entry(plain, "onnx/model.onnx", plain_cache)
    assert entry["sha256"] == hashlib.sha256(DATA).hexdigest()


def test_shared_store_is_refused_without_the_cache(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    snapshot = _shared_layout(cache, cache / "blobs" / "ab" / HASH)

    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(snapshot, "onnx/model.onnx")


def test_cache_level_file_of_another_shape_is_refused(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    snapshot = _shared_layout(cache, cache / "blobs" / "unrelated")

    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(snapshot, "onnx/model.onnx", cache)


@pytest.mark.parametrize("stored", [HASH, f"ab/{HASH}"])
def test_another_repository_blob_is_still_refused(tmp_path: Path, stored: str) -> None:
    cache = tmp_path.resolve()
    snapshot = _shared_layout(cache, cache / "models--other--repository" / "blobs" / stored)

    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(snapshot, "onnx/model.onnx", cache)


def test_store_that_is_a_link_to_another_directory_is_refused(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    other = cache / "models--other--repository" / "blobs"
    snapshot = _shared_layout(cache, other / "ab" / HASH)
    _link(cache / "blobs", other)

    assert _is_shared_blob(other / "ab" / HASH, cache) is False
    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(snapshot, "onnx/model.onnx", cache)


def test_model_directory_that_is_not_a_hub_snapshot_cannot_use_the_store(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    stored = cache / "blobs" / "ab" / HASH
    stored.parent.mkdir(parents=True)
    stored.write_bytes(DATA)
    root = cache / "plain-model"
    (root / "onnx").mkdir(parents=True)
    _link(root / "onnx" / "model.onnx", stored)

    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(root, "onnx/model.onnx", cache)


def test_pinned_artifacts_accept_and_reverify_the_shared_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole path a fresh install takes: resolve, hash, then verify before load."""
    import sys
    import types

    from cairntir.memory.artifacts import _REQUIRED, PinnedArtifacts

    def build(cache: Path, *, shared: bool) -> Path:
        if shared:
            snapshot = _shared_layout(cache, cache / "blobs" / "ab" / HASH)
        else:
            snapshot = _snapshot(cache)
            (snapshot / "onnx" / "model.onnx").write_bytes(DATA)
        for name in _REQUIRED:
            (snapshot / name).write_bytes(name.encode())
        return snapshot

    class _TextEmbedding:
        @staticmethod
        def list_supported_models() -> list[dict[str, object]]:
            return [{"model": "synthetic/model", "dim": 8, "model_file": "onnx/model.onnx"}]

    fastembed = types.ModuleType("fastembed")
    fastembed.TextEmbedding = _TextEmbedding  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", fastembed)

    def pinned(cache: Path, snapshot: Path) -> PinnedArtifacts:
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(cache))
        monkeypatch.setattr(
            "cairntir.memory.embeddings._cached_fastembed_model", lambda *_: snapshot
        )
        return PinnedArtifacts("synthetic/model")

    linked_cache = (tmp_path / "linked").resolve()
    plain_cache = (tmp_path / "plain").resolve()
    linked = pinned(linked_cache, build(linked_cache, shared=True))
    plain = pinned(plain_cache, build(plain_cache, shared=False))

    assert linked.identity == plain.identity
    linked.verify()
