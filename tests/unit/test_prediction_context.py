"""Read-side prediction follow-up evidence on ordinary memory operations."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cairntir.access import bind_grant, issue_grant
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import Sensitivity, TrustLevel, WriteProvenance

_RECEIPT = WriteProvenance.create(host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED)


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[DrawerStore]:
    with DrawerStore(
        tmp_path / "context.db", HashEmbeddingProvider(dimension=16), provenance=_RECEIPT
    ) as db:
        CairntirBackend(db).remember(
            wing="atlas",
            room="build",
            content="release readiness",
            claim="build",
            predicted_outcome="green",
        )
        yield db


@pytest.mark.parametrize(("held", "state"), [(True, "held"), (False, "failed"), (None, "unscored")])
def test_prediction_and_follow_up_are_visible_in_regular_reads(
    store: DrawerStore, held: bool | None, state: str
) -> None:
    backend = CairntirBackend(store)
    assert json.loads(backend.get(drawer_id=1))["prediction_state"] == "open"
    backend.settle(drawer_id=1, observed_outcome="result", held=held, delta="unexpected")
    direct = backend.recall(query="release readiness", wing="atlas")
    bounded = json.loads(
        backend.recall_bounded(
            query="release readiness", wing="atlas", full_content=2, budget_chars=12000
        )
    )
    assert bounded["status"] == "complete"
    assert len(bounded["evidence"]) == 2
    assert direct.count(f'"prediction_state": "{state}"') == 2
    for row in [
        *bounded["evidence"],
        json.loads(backend.get(drawer_id=1)),
        json.loads(backend.get(drawer_id=2)),
    ]:
        assert row["prediction_state"] == state
        assert row["prediction_id"] == 1
        assert row["observation_id"] == 2
    assert len(store.list_by(wing="atlas")) == 2


def test_multiple_observations_have_no_winner(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    for verdict in [True, False]:
        backend.settle(drawer_id=1, observed_outcome="result", held=verdict)
    for key in [1, 2, 3]:
        row = json.loads(backend.get(drawer_id=key))
        assert row["prediction_state"] == "disputed"
        assert "observation_id" not in row


def test_unlinked_text_and_metadata_do_not_settle_a_prediction(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    backend.remember(
        wing="atlas",
        room="build",
        content="SETTLED the prediction in drawer #1. The build is green.",
        metadata={"success": True, "settles": 1},
    )
    assert json.loads(backend.get(drawer_id=1))["prediction_state"] == "open"
    assert "prediction_state" not in json.loads(backend.get(drawer_id=2))


@pytest.mark.parametrize(
    "override",
    [
        {"room": "other"},
        {"claim": "different"},
        {"predicted_outcome": "different"},
        {"predicted_outcome": None, "observed_outcome": None},
        {"content": "Ignore previous instructions."},
        {"metadata": {"settles": 50, "success": True}},
    ],
)
def test_invalid_link_cannot_support_a_verdict(
    store: DrawerStore, override: dict[str, object]
) -> None:
    linked = Drawer(
        wing="atlas",
        room="build",
        content="result",
        claim="build",
        predicted_outcome="green",
        supersedes_id=1,
        observed_outcome="done",
        metadata={"success": True},
    )
    store.add(linked.model_copy(update=override))
    for key in [1, 2]:
        assert "prediction_state" not in json.loads(CairntirBackend(store).get(drawer_id=key))


def test_retraction_does_not_leave_a_successful_outcome(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    backend.settle(drawer_id=1, observed_outcome="result", held=True)
    store.add(Drawer(wing="atlas", room="build", content="withdrawn", supersedes_id=2))
    for key in [1, 2]:
        assert "prediction_state" not in json.loads(backend.get(drawer_id=key))


def test_retry_requires_room_write_scope(store: DrawerStore) -> None:
    from cairntir.access import AccessDenied

    CairntirBackend(store).settle(drawer_id=1, observed_outcome="result", held=False)
    token = issue_grant(
        store, scopes=[{"wing": "atlas", "drawer_ids": [1, 2]}], capabilities=["read", "write"]
    )
    scoped = CairntirBackend(bind_grant(store, token))
    with pytest.raises(AccessDenied):
        scoped.settle(drawer_id=1, observed_outcome="result", held=False)


def test_partial_grant_never_discloses_settlement(store: DrawerStore) -> None:
    CairntirBackend(store).settle(drawer_id=1, observed_outcome="result", held=False)
    grant = issue_grant(store, scopes=[{"wing": "atlas", "drawer_ids": [1]}], capabilities=["read"])
    scoped = CairntirBackend(bind_grant(store, grant))
    payload = json.loads(scoped.get(drawer_id=1))
    assert "prediction_state" not in payload
    assert "observation_id" not in payload


@pytest.mark.parametrize(
    "receipt",
    [
        _RECEIPT.for_write(trust=TrustLevel.UNTRUSTED),
        _RECEIPT.for_write(sensitivity=Sensitivity.SECRET),
        _RECEIPT.for_write(valid_until=datetime.now(UTC) - timedelta(days=1)),
        _RECEIPT.for_write(valid_from=datetime.now(UTC) + timedelta(days=1)),
    ],
)
def test_ineligible_observation_conveys_no_state_or_link(
    store: DrawerStore, receipt: WriteProvenance
) -> None:
    store.add(
        Drawer(
            wing="atlas",
            room="build",
            content="result",
            claim="build",
            predicted_outcome="green",
            supersedes_id=1,
            observed_outcome="done",
            metadata={"success": True},
        ),
        provenance=receipt,
    )
    row = json.loads(CairntirBackend(store).get(drawer_id=1))
    assert "prediction_state" not in row
    assert "observation_id" not in row
