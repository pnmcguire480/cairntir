"""Wrongly typed correction requests must not mutate source evidence."""

import hashlib
from uuid import uuid4

import pytest

from cairntir.agent_correction import correct_agent
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.obsidian_bridge import CorrectionError


def test_nontext_correction_is_rejected_without_writes(tmp_path):
    with DrawerStore(tmp_path / "memory.db", HashEmbeddingProvider(dimension=32)) as store:
        source = store.add(Drawer(wing="release", room="notes", content="Keep this unchanged."))
        assert source.id is not None
        identity = store.portable_identity(source.id)
        before = store._conn.total_changes
        with pytest.raises(CorrectionError, match="content"):
            correct_agent(
                store,
                wing=source.wing,
                source_drawer_id=source.id,
                source_identity=identity,
                source_sha256=hashlib.sha256(source.content.encode()).hexdigest(),
                content=42,
                idempotency_key=str(uuid4()),
            )
        assert store._conn.total_changes == before
        assert not store.transaction_active
