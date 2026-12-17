"""Regression cases for the Hub 1.33 two-hop model cache layout (#186)."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cairntir.errors import EmbeddingError
from cairntir.memory.artifacts import _REQUIRED, PinnedArtifacts, _file_entry

XET = "ba" + "1f" * 31
MARKER = ".huggingface-shared-blobs"
NAME = "onnx/model.onnx"
DATA = b"synthetic model"


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(os.path.relpath(target, link.parent), target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("This Windows account cannot create symbolic links")
        raise


def _layout(cache: Path) -> tuple[Path, Path, Path]:
    repo = cache / "models--synthetic--example"
    snapshot = repo / "snapshots" / "rev"
    blob = repo / "blobs" / ("8d" * 32)
    target = cache / "blobs" / XET[:2] / XET
    (snapshot / "onnx").mkdir(parents=True)
    blob.parent.mkdir()
    target.parent.mkdir(parents=True)
    (cache / "blobs" / MARKER).write_bytes(b"1\n")
    target.write_bytes(DATA)
    for name in _REQUIRED:
        (snapshot / name).write_bytes(name.encode())
    return snapshot, blob, target


def test_hub_model_identity_and_reverification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path.resolve()
    snapshot, blob, target = _layout(cache)
    model = {"model": "synthetic/example", "model_file": NAME, "dim": 8}
    registry = SimpleNamespace(list_supported_models=lambda: [model])
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=registry))
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(cache))
    monkeypatch.setattr("cairntir.memory.embeddings._cached_fastembed_model", lambda *_: snapshot)
    asset = snapshot / NAME
    asset.write_bytes(DATA)
    plain = PinnedArtifacts("synthetic/example")
    asset.unlink()
    _link(asset, blob)
    _link(blob, target)
    linked = PinnedArtifacts("synthetic/example")
    assert linked.identity == plain.identity
    linked.verify()
    target.write_bytes(b"changed")
    with pytest.raises(EmbeddingError, match="pinned embedding asset changed"):
        linked.verify()


@pytest.mark.parametrize(
    "location",
    [
        f"blobs/ba/{XET}",
        f"blobs/0a/{XET}",
        f"blobs/ba/{XET[:-1]}",
        f"blobs/ba/{XET.upper()}",
        f"blobs/ba/{XET}.refs",
        f"blobs/ba/extra/{XET}",
        f"models--another--model/blobs/ba/{XET}",
        f"elsewhere/blobs/ba/{XET}",
    ],
)
def test_only_canonical_shared_payloads(tmp_path: Path, location: str) -> None:
    from cairntir.memory.artifacts import _is_shared_blob

    cache = tmp_path.resolve()
    _, _, target = _layout(cache)
    assert _is_shared_blob(cache / location, cache) is (location == f"blobs/ba/{XET}")
    assert not _is_shared_blob(target, cache / "different")
    marker = cache / "blobs" / MARKER
    marker.write_bytes(b"2\n")
    assert not _is_shared_blob(target, cache)
    marker.unlink()
    assert not _is_shared_blob(target, cache)


@pytest.mark.parametrize(
    "case", ["sibling", "redirect", "outside", "nested", "unmarked", "marker-link"]
)
def test_denied_shared_locations(tmp_path: Path, case: str) -> None:
    cache = (tmp_path / "cache").resolve()
    snapshot, blob, target = _layout(cache / "nested" if case == "nested" else cache)
    marker = cache / "blobs" / MARKER
    if case in {"sibling", "outside"}:
        base = cache / "models--other" if case == "sibling" else cache.parent
        target = base / "blobs" / "ba" / XET
        target.parent.mkdir(parents=True)
        target.write_bytes(DATA)
    elif case == "redirect":
        store = cache / "blobs"
        moved = store.rename(cache / "other")
        _link(store, moved)
    elif case == "unmarked":
        marker.unlink()
    elif case == "marker-link":
        other = marker.rename(cache / "other")
        _link(marker, other)
    _link(snapshot / NAME, blob)
    _link(blob, target)
    with pytest.raises(EmbeddingError, match="escapes its model directory"):
        _file_entry(snapshot, NAME, cache)


def test_plain_and_repo_files_do_not_require_a_shared_store(tmp_path: Path) -> None:
    cache = tmp_path.resolve()
    snapshot, blob, _ = _layout(cache)
    (cache / "blobs" / MARKER).unlink()
    asset = snapshot / NAME
    asset.write_bytes(DATA)
    plain = _file_entry(snapshot, NAME, cache)
    assert plain["sha256"] == hashlib.sha256(DATA).hexdigest()
    asset.rename(blob)
    _link(asset, blob)
    assert _file_entry(snapshot, NAME, cache) == plain
