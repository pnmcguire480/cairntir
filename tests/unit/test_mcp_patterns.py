"""Feedback from ordinary scored MCP settlements, independent of Reason episodes."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest

from cairntir.access import bind_grant, issue_grant
from cairntir.errors import MemoryStoreError
from cairntir.learning import (
    SettlementPattern,
    list_discoveries,
    propose_multi_episode_discoveries,
    settlement_pattern,
    transition_discovery,
)
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import Sensitivity, TrustLevel, WriteProvenance

_CLAIM = "Cache latency < 20 ms"
_RECEIPT = WriteProvenance.create(host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[DrawerStore]:
    with DrawerStore(
        tmp_path / "patterns.db", HashEmbeddingProvider(16), provenance=_RECEIPT
    ) as db:
        yield db


def _episode(
    store: DrawerStore,
    held: bool | None = True,
    *,
    wing: str = "demo",
    room: str = "checks",
    claim: str = _CLAIM,
) -> int:
    backend = CairntirBackend(store)
    backend.remember(
        wing=wing, room=room, content="Check warm cache", claim=claim, predicted_outcome="fast"
    )
    prediction = store.list_by(wing=wing, room=room, limit=1)[0]
    assert prediction.id is not None
    backend.settle(drawer_id=prediction.id, observed_outcome="timed", held=held, delta="new route")
    (obs,) = [
        d.id
        for d in store.list_by(wing=wing, room=room, limit=None)
        if d.supersedes_id == prediction.id
    ]
    assert obs is not None
    return obs


def _read(store: DrawerStore, observation: int) -> SettlementPattern | None:
    return settlement_pattern(
        store, wing="demo", room="checks", claim=_CLAIM, observation_id=observation
    )


def test_settlement_reports_the_pattern_and_keeps_committed_evidence_on_failure(
    store: DrawerStore,
) -> None:
    other = _episode(store, False)
    _episode(store)
    backend = CairntirBackend(store)

    def settle() -> str:
        backend.remember(
            wing="demo", room="checks", content="Retry", claim=_CLAIM, predicted_outcome="fast"
        )
        key = store.list_by(wing="demo", room="checks", limit=1)[0].id
        assert key is not None
        return backend.settle(drawer_id=key, observed_outcome="fast", held=True)

    reply = settle()
    assert "2 held and 1 failed" in reply and f"conflicting evidence including #{other}" in reply
    with patch("cairntir.mcp.backend.settlement_pattern", side_effect=MemoryStoreError("private")):
        warning = settle()
    assert "Settled drawer" in warning and "Pattern check unavailable" in warning
    assert "private" not in warning
    assert store.wing_counts() == {"demo": 8}
    assert store.list_by(wing="demo", room="checks", limit=1)[0].observed_outcome == "fast"


def test_live_tally_has_no_write_and_retains_counterexamples(store: DrawerStore) -> None:
    ids = [_episode(store), _episode(store)]
    assert _read(store, ids[-1]) is None
    ids.append(_episode(store, claim="CACHE   latency < 20 ms"))
    assert _read(store, ids[-1]) == SettlementPattern("held", 3, 0, tuple(ids), ())
    ids.append(_episode(store, False))
    assert _read(store, ids[-1]) == SettlementPattern("mixed", 3, 1, tuple(ids), (ids[3],))
    ids.append(_episode(store))
    before = store._conn.total_changes
    assert _read(store, ids[-1]) == SettlementPattern("held", 4, 1, tuple(ids), (ids[3],))
    assert store._conn.total_changes == before
    assert list_discoveries(store, wing="demo") == []
    assert propose_multi_episode_discoveries(store, wing="demo") == []
    candidates = propose_multi_episode_discoveries(store, wing="demo", include_settlements=True)
    assert len(candidates) == 1 and candidates[0].counterexample_ids == (ids[3],)


def test_stale_candidate_is_historical_until_scan_replaces_it(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    for _ in range(3):
        _episode(store)
    backend.discover_scan(wing="demo")
    (original,) = list_discoveries(store, wing="demo", active_only=True)
    assert original.title in backend.handoff(wing="demo")
    _episode(store, room="other")
    _episode(store, wing="other")
    _episode(store, None)
    assert list_discoveries(store, active_only=True) == [original]

    counterexample = _episode(store, False)
    assert "No new" in backend.discover_scan(wing="demo")
    before = store._conn.total_changes
    assert list_discoveries(store, wing="demo", active_only=True) == []
    assert list_discoveries(store, wing="demo") == [original]
    assert store._conn.total_changes == before
    assert original.title not in backend.handoff(wing="demo")
    _episode(store)
    assert list_discoveries(store, active_only=True) == []
    backend.discover_scan(wing="demo")
    (refreshed,) = list_discoveries(store, active_only=True)
    assert refreshed.supersedes_id == original.drawer_id
    assert refreshed.counterexample_ids == (counterexample,)
    assert refreshed.confidence == 0.8


@pytest.mark.parametrize("room", ["checks", "corrections"])
def test_retractions_remove_automatic_candidate_from_active_reads(
    store: DrawerStore, room: str
) -> None:
    ids = [_episode(store) for _ in range(3)]
    CairntirBackend(store).discover_scan(wing="demo")
    (candidate,) = list_discoveries(store, active_only=True)
    store.add(Drawer(wing="demo", room=room, content="Withdrawn", supersedes_id=ids[0]))
    assert _read(store, ids[-1]) is None
    assert list_discoveries(store, active_only=True) == []
    assert list_discoveries(store) == [candidate]


def test_automatic_candidate_requires_complete_evidence_visibility(store: DrawerStore) -> None:
    for _ in range(3):
        _episode(store)
    CairntirBackend(store).discover_scan(wing="demo")
    (candidate,) = list_discoveries(store, active_only=True)
    full = issue_grant(store, scopes=[{"wing": "demo"}], capabilities=["read"])
    partial = issue_grant(
        store, scopes=[{"wing": "demo", "rooms": ["checks", "discoveries"]}], capabilities=["read"]
    )
    assert list_discoveries(bind_grant(store, full), active_only=True) == [candidate]
    view = bind_grant(store, partial)
    assert list_discoveries(view) == [candidate]
    assert list_discoveries(view, active_only=True) == []


@pytest.mark.parametrize("terminal", ["expired", "rejected"])
def test_explicit_scan_and_terminal_decision(store: DrawerStore, terminal: str) -> None:
    ids = [_episode(store, False) for _ in range(3)]
    assert _read(store, ids[-1]) == SettlementPattern("failed", 0, 3, tuple(ids), ())
    backend = CairntirBackend(store)
    assert "held 0 time(s) and failed 3" in backend.discover_scan(wing="demo")
    assert "No new" in backend.discover_scan(wing="demo")
    (candidate,) = list_discoveries(store, wing="demo")
    assert candidate.state == "candidate" and candidate.evidence_ids == tuple(ids)
    transition_discovery(
        store, drawer_id=candidate.drawer_id, state=terminal, note="not applicable"
    )
    latest = _episode(store, False)
    assert _read(store, latest) is None
    assert "No new" in backend.discover_scan(wing="demo")
    assert [d.state for d in list_discoveries(store, wing="demo")] == [terminal]


def test_ambiguous_unscored_and_out_of_scope_evidence(store: DrawerStore) -> None:
    contested = _episode(store)
    prediction = store.reference_drawer(contested).supersedes_id
    CairntirBackend(store).settle(
        drawer_id=prediction, observed_outcome="disputed", delta="unknown"
    )
    _episode(store, room="other")
    _episode(store, wing="other")
    _episode(store, claim="Cache latency > 20 ms")
    unscored = _episode(store, None)
    _episode(store)
    assert _read(store, _episode(store)) is None
    third = _episode(store)
    assert _read(store, third).held == 3
    assert _read(store, unscored) is None
    token = issue_grant(store, scopes=[{"wing": "demo"}], capabilities=["read"])
    scoped = cast(DrawerStore, bind_grant(store, token))
    assert _read(scoped, third) is None


@pytest.mark.parametrize(
    "receipt",
    [
        replace(_RECEIPT, trust=TrustLevel.UNTRUSTED),
        replace(_RECEIPT, capture_path="import"),
        replace(_RECEIPT, sensitivity=Sensitivity.SECRET),
        replace(_RECEIPT, valid_until=datetime.now(UTC) - timedelta(days=1)),
        replace(_RECEIPT, valid_from=datetime.now(UTC) + timedelta(days=1)),
    ],
)
def test_prediction_provenance_is_required(store: DrawerStore, receipt: WriteProvenance) -> None:
    prediction = store.add(
        Drawer(
            wing="demo", room="checks", content="restricted", claim=_CLAIM, predicted_outcome="fast"
        ),
        provenance=receipt,
    )
    # Legacy stores can already contain an observation of now-withheld evidence.
    store.add(
        Drawer(
            wing="demo",
            room="checks",
            content="timed",
            claim=_CLAIM,
            predicted_outcome="fast",
            observed_outcome="timed",
            supersedes_id=prediction.id,
            metadata={"settles": prediction.id, "success": True},
        )
    )
    _episode(store)
    assert _read(store, _episode(store)) is None
    assert propose_multi_episode_discoveries(store, wing="demo", include_settlements=True) == []
