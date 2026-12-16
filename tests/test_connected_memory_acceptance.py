"""Acceptance for remembering, scoring, reviewing, and withdrawing learned patterns."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.provenance import TrustLevel, WriteProvenance


@pytest.fixture()
def store(tmp_cairntir_home: Path) -> Iterator[DrawerStore]:
    provenance = WriteProvenance.create(
        host="codex", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED
    )
    with DrawerStore(
        tmp_cairntir_home / "cairntir.db", HashEmbeddingProvider(32), provenance=provenance
    ) as db:
        yield db


def predict(backend: CairntirBackend, run: int) -> int:
    receipt = backend.remember(
        wing="demo",
        room="delivery",
        content=f"Check the cache in run {run}.",
        claim="Restoring the cache reduces build duration.",
        predicted_outcome=f"Run {run} will finish in under 60 seconds.",
    )
    match = re.search(r"Stored drawer #(\d+)", receipt)
    assert match
    return int(match[1])


def reports_three_held(receipt: str) -> bool:
    report = receipt.partition("\n")[2].casefold()
    return "3" in report and ("held" in report or "confirmed" in report)


def test_three_agreeing_outcomes_surface_without_writing_a_rule(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    for run in range(1, 4):
        result = backend.settle(
            drawer_id=predict(backend, run),
            observed_outcome=f"Build took {run + 30} seconds.",
            held=True,
        )
        assert reports_three_held(result) == (run == 3), result
    assert store.wing_counts() == {"demo": 6}


def test_prediction_reopens_with_verdict_and_original_text(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    first = predict(backend, 1)
    backend.settle(drawer_id=first, observed_outcome="Finished in 37 seconds.", held=True)
    predict(backend, 2)
    view = json.loads(CairntirBackend(store).get(drawer_id=first))
    assert view["content"] == "Check the cache in run 1."
    assert view["prediction_state"] == "held"


def test_surprise_without_verdict_cannot_complete_the_pattern(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    for run in (1, 2):
        backend.settle(
            drawer_id=predict(backend, run), observed_outcome=f"{run + 33} seconds.", held=True
        )
    result = backend.settle(
        drawer_id=predict(backend, 3),
        observed_outcome="The timer failed.",
        delta="Unexpected restart.",
    )
    assert "not scored" in result
    assert not reports_three_held(result)
    assert store.wing_counts() == {"demo": 6}


def test_rejected_discovery_leaves_handoff_but_keeps_its_history(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    backend.remember(wing="demo", room="delivery", content="Original build measurements.")
    title = "Restore the package cache first"
    backend.discover(
        wing="demo",
        title=title,
        summary="Reusing the package cache cut build time.",
        novelty="user",
        evidence_ids=[1],
        state="candidate",
    )
    backend.transition_discovery(drawer_id=2, state="corroborated", note="Repeated locally.")
    backend.transition_discovery(drawer_id=3, state="promoted", note="The user approved this.")
    assert title in backend.handoff(wing="demo")
    backend.transition_discovery(
        drawer_id=4, state="rejected", note="The user withdrew approval after a stale build."
    )
    brief = CairntirBackend(store).handoff(wing="demo")
    assert "Original build measurements." in brief
    assert title not in brief
    assert title in json.loads(backend.get(drawer_id=4))["content"]
    assert "[rejected]" in backend.discoveries(wing="demo")
