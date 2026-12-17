"""Only an explicit, complete correction chain can change the order of recall."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from cairntir.access import bind_grant, issue_grant
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import TrustLevel, WriteProvenance
from cairntir.recall_selection import prefer_latest_corrections


def test_editor_recall_and_incomplete_visibility(tmp_path: Path) -> None:
    receipt = WriteProvenance.create(
        host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED
    )
    with DrawerStore(
        tmp_path / "pilot.db", HashEmbeddingProvider(dimension=16), provenance=receipt
    ) as store:
        backend = CairntirBackend(store)
        backend.remember(wing="novel", room="cast", content="Tessa leads the crew.")
        for key, name in enumerate(("Ava", "Inez"), start=1):
            current = store.get(key)
            assert current is not None
            backend.correct(
                wing="novel",
                source_drawer_id=key,
                source_identity=store.portable_identity(key),
                source_sha256=hashlib.sha256(current.content.encode()).hexdigest(),
                content=f"{name} leads the crew.",
                idempotency_key=str(uuid4()),
            )
        old, middle, newest = reversed(store.list_by(wing="novel"))
        ordered = [(old, 0.1), (middle, 0.2), (newest, 0.3)]
        hits = ordered.copy()
        prefer_latest_corrections(store, "previous and current names", hits, {})
        assert hits == ordered
        prefer_latest_corrections(store, "current name", hits, {})
        assert hits[0] == (newest, 0.3)
        evidence = json.loads(
            backend.recall_bounded(
                query="current name", wing="novel", budget_chars=16000, full_content=1
            )
        )["evidence"]
        assert evidence[0]["content"] == newest.content
        assert evidence[0]["correction_state"] == "latest"
        assert json.loads(backend.get(drawer_id=1))["correction_state"] == "superseded"
        assert json.loads(backend.get(drawer_id=1))["content"] == old.content
        # Partial access never suggests the visible revision is the latest.
        grant = issue_grant(
            store, scopes=[{"wing": "novel", "drawer_ids": [1, 2]}], capabilities=["read"]
        )
        scoped = CairntirBackend(bind_grant(store, grant))
        assert "correction_state" not in json.loads(scoped.get(drawer_id=2))
        # A competing branch makes the whole correction chain uncertain.
        store.add(Drawer(wing="novel", room="cast", content="Conflicting record", supersedes_id=1))
        assert "correction_state" not in json.loads(backend.get(drawer_id=3))
        prefer_latest_corrections(store, "current name", ordered, {})
        assert ordered[0] == (old, 0.1)
