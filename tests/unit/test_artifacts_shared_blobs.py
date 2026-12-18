"""Embedding assets may live in a Hugging Face cache-level shared blob store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from cairntir.errors import EmbeddingError
from cairntir.memory.artifacts import _file_entry


def _snapshot(cache: Path) -> Path:
    repo = cache / "models--org--model"
    snap = repo / "snapshots" / "abc"
    (snap / "onnx").mkdir(parents=True)
    (repo / "blobs").mkdir()
    return snap


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_shared_blob_store_with_marker_is_accepted(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    snap = _snapshot(cache)
    shared = cache / "blobs" / "ba"
    shared.mkdir(parents=True)
    (cache / "blobs" / ".huggingface-shared-blobs").write_text("1\n")
    (shared / "payload").write_bytes(b"weights")
    (snap / "onnx" / "model.onnx").symlink_to(shared / "payload")
    entry = _file_entry(snap, "onnx/model.onnx")
    assert entry["sha256"] == hashlib.sha256(b"weights").hexdigest()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_shared_blob_store_without_marker_is_refused(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    snap = _snapshot(cache)
    shared = cache / "blobs" / "ba"
    shared.mkdir(parents=True)
    (shared / "payload").write_bytes(b"weights")
    (snap / "onnx" / "model.onnx").symlink_to(shared / "payload")
    with pytest.raises(EmbeddingError, match="escapes"):
        _file_entry(snap, "onnx/model.onnx")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlink_outside_cache_is_still_refused(tmp_path: Path) -> None:
    cache = (tmp_path / "cache").resolve()
    cache.mkdir()
    snap = _snapshot(cache)
    (cache / "blobs").mkdir(exist_ok=True)
    (cache / "blobs" / ".huggingface-shared-blobs").write_text("1\n")
    outside = tmp_path / "outside"
    outside.write_bytes(b"x")
    (snap / "onnx" / "model.onnx").symlink_to(outside)
    with pytest.raises(EmbeddingError, match="escapes"):
        _file_entry(snap, "onnx/model.onnx")
