"""Retry behavior of append-only prediction observations."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore


@pytest.fixture()
def backend(tmp_path: Path) -> Iterator[CairntirBackend]:
    with DrawerStore(tmp_path / "mcp.db", HashEmbeddingProvider(dimension=32)) as store:
        yield CairntirBackend(store)


@pytest.mark.parametrize("held", [True, False, None])
def test_settle_retry_reuses_observation(backend: CairntirBackend, held: bool | None) -> None:
    backend.remember(wing="harbor", room="pier", content="Forecast", predicted_outcome="early")
    for model in ("first", "retry"):
        reply = backend.settle(
            drawer_id=1, observed_outcome="11:45", delta="detour", held=held, model=model
        )
        assert "#2" in reply
    assert "already" in reply.lower()
    assert backend._store.wing_counts() == {"harbor": 2}
    count = 0 if held is None else 1
    assert f"resolved observations: {count}" in backend.calibration(wing="harbor")


def test_distinct_observations_are_never_replaced_by_a_retry(backend: CairntirBackend) -> None:
    backend.remember(wing="harbor", room="pier", content="Forecast", predicted_outcome="early")
    backend.settle(drawer_id=1, observed_outcome="11:45", held=True)
    backend.settle(drawer_id=1, observed_outcome="12:15", held=False)
    for outcome, verdict, number in (("11:45", True, 2), ("12:15", False, 3)):
        reply = backend.settle(drawer_id=1, observed_outcome=outcome, held=verdict)
        assert f"already recorded as drawer #{number}" in reply
        assert "The prediction" not in reply
    assert "resolved observations: 0" in backend.calibration(wing="harbor")
    assert backend._store.wing_counts() == {"harbor": 3}
    assert [d.observed_outcome for d in backend._store.list_by(wing="harbor")] == [
        "12:15",
        "11:45",
        None,
    ]
