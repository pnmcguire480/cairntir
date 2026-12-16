"""Portable backup recovery must preserve relationships even after local IDs change."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from cairntir.errors import MemoryStoreError, PortableFormatError
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.portable import (
    decode_drawer,
    encode_drawer,
    export_bundle,
    import_bundle,
    import_drawers,
    write_jsonl,
)
from cairntir.provenance import TrustLevel, WriteProvenance


def _open(path):
    return DrawerStore(path, HashEmbeddingProvider(dimension=32))


def _note(text, supersedes=None):
    return Drawer(wing="release", room="notes", content=text, supersedes_id=supersedes)


def _increment(path, record):
    payload = {"format_version": 2, "records": [record]}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    payload["bundle_hash"] = "sha256:" + hashlib.sha256(raw).hexdigest()
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_incremental_restore_resolves_previously_imported_uuid_never_colliding_local_id(tmp_path):
    base = tmp_path / "base.json"
    delta = tmp_path / "delta.json"
    with _open(tmp_path / "source.db") as source:
        parent = source.add(_note("The first decision."))
        child = source.add(
            _note("The second decision.", parent.id),
            provenance=WriteProvenance.create(
                host="origin", capture_path="manual", trust=TrustLevel.AGENT_GENERATED
            ),
        )
        export_bundle(source, base, drawer_ids=[parent.id])
        export_bundle(source, delta, drawer_ids=[child.id])
        original = source.portable_source(child.id)
        parent_uuid = source.portable_identity(parent.id)
    exported = json.loads(delta.read_text(encoding="utf-8"))
    assert len(exported["records"]) == 2 and original in exported["records"]
    _increment(delta, original)
    path = tmp_path / "restored.db"
    with _open(path) as destination:
        local = destination.add(_note("Local evidence in a different namespace."))
        assert local.id == parent.id
        with pytest.raises(PortableFormatError, match="reference target is missing"):
            import_bundle(destination, delta)
        assert not destination.has_export_successor(local.id)
        assert len(destination.list_by()) == 1
        base_id = import_bundle(destination, base)["identity_map"][parent_uuid]
        assert base_id != parent.id
    with _open(path) as destination:
        result = import_bundle(destination, delta)
        child_id = result["identity_map"][original["identity"]]
        assert destination.reference_drawer(child_id).supersedes_id == base_id
        assert not destination.has_export_successor(local.id)
        assert destination.has_export_successor(base_id)
        assert destination.get_provenance(child_id).trust == TrustLevel.UNTRUSTED
        assert destination.portable_source(child_id) == original
        assert import_bundle(destination, delta) == result
        assert len(destination.list_by()) == 3


@pytest.mark.parametrize("damage", ["array", "not-finite"])
def test_noncanonical_record_cannot_start_an_import_transaction(tmp_path, damage):
    path = tmp_path / "bundle.json"
    with _open(tmp_path / "source.db") as source:
        source.add(_note("Keep this original intact."))
        export_bundle(source, path)
    record = json.loads(path.read_text(encoding="utf-8"))["records"][0]
    if damage == "not-finite":
        record["drawer"]["metadata"]["cost"] = float("nan")
        message = "invalid portable JSON"
    else:
        record = []
        message = "record must be an object"
    _increment(path, record)
    with _open(tmp_path / "destination.db") as destination:
        before = destination._conn.total_changes
        with pytest.raises(PortableFormatError, match=message):
            import_bundle(destination, path)
        assert destination._conn.total_changes == before
        assert destination.list_by() == []


@pytest.mark.parametrize("damage", ["missing-field", "invalid-date", "missing-provenance"])
def test_signed_v1_tail_damage_refuses_whole_file_including_valid_prefix(tmp_path, damage):
    key = b"local-test-only"
    first = encode_drawer(_note("Prefix"), signing_key=key)
    second = encode_drawer(_note("Tail"), signing_key=key)
    if damage == "missing-field":
        del second["drawer"]["content"]
        message = "required field"
    elif damage == "invalid-date":
        second["drawer"]["created_at"] = "not a date"
        message = "invalid shape"
    else:
        del second["provenance"]
        message = "missing provenance"
    path = tmp_path / "backup.jsonl"
    path.write_text(json.dumps(first) + "\n  \n" + json.dumps(second), encoding="utf-8")
    with pytest.raises(PortableFormatError, match=message):
        import_drawers(path, verify_key=key)
    assert decode_drawer(first, verify_key=key).content == "Prefix"


def test_v1_array_cannot_be_mistaken_for_one_envelope():
    with pytest.raises(PortableFormatError, match="not a JSON object"):
        decode_drawer([encode_drawer(_note("array entry"))])


def test_atomic_export_reports_cleanup_failure_and_preserves_last_backup(tmp_path, monkeypatch):
    path = tmp_path / "backup.jsonl"
    write_jsonl([encode_drawer(_note("Last verified original."))], path)
    before = path.read_bytes()
    unlink = Path.unlink

    def held(candidate, *args, **kwargs):
        if candidate.parent == tmp_path and candidate.suffix == ".tmp":
            raise PermissionError("staging still open")
        return unlink(candidate, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", held)
        with pytest.raises(PortableFormatError, match=r"temporary export.*staging still open"):
            write_jsonl([{"unsupported": object()}], path)
    assert path.read_bytes() == before
    assert import_drawers(path)[0].content == "Last verified original."


def test_unavailable_portable_namespace_never_silently_rebinds_an_existing_record(tmp_path):
    with _open(tmp_path / "store.db") as store:
        item = store.add(_note("Bind the original."))
        source = store.portable_source(item.id)
        with pytest.raises(MemoryStoreError, match="no portable identity"):
            store.portable_identity(item.id + 1)
        with store.transaction():
            store._conn.execute("DELETE FROM store_metadata WHERE key='portable_store_id'")
        before = store._conn.total_changes
        with pytest.raises(MemoryStoreError, match="physical store identity is unavailable"):
            store.portable_store_identity()
        assert store.portable_source(item.id) == source
        assert store._conn.total_changes == before


@pytest.mark.parametrize(
    ("read", "reason"),
    [
        (lambda s: s.portable_store_identity(), "physical store identity read failed"),
        (lambda s: s.has_export_successor(1), "check export source currentness"),
        (lambda s: s.reference_family(1), "reference family read failed"),
    ],
)
def test_interrupted_source_checks_do_not_report_a_missing_successor(tmp_path, read, reason):
    with _open(tmp_path / "store.db") as store:
        first = store.add(_note("Earlier."))
        second = store.add(_note("Later.", first.id))
        store._conn.set_authorizer(
            lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_READ else sqlite3.SQLITE_OK
        )
        with pytest.raises(MemoryStoreError, match=reason):
            read(store)
        store._conn.set_authorizer(None)
        assert store.has_export_successor(first.id)
        assert [drawer.id for drawer, _ in store.reference_family(first.id)] == [
            first.id,
            second.id,
        ]
