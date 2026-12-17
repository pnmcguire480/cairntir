"""A new experiment extends the history. A withdrawal invalidates its observation."""

from pathlib import Path

from cairntir.calibration import calibration_report
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.production.adapters import (
    ManualProposer,
    NullRunner,
    StoreBackedBeliefs,
    StoreBackedMemory,
)
from cairntir.reason import ReasonLoop


def _loop(store: DrawerStore, runner: NullRunner) -> ReasonLoop:
    return ReasonLoop(
        proposer=ManualProposer(claim="The build is fast", predicted_outcome="Under 60 seconds"),
        runner=runner,
        beliefs=StoreBackedBeliefs(store),
        memory=StoreBackedMemory(store),
    )


def test_decision_replay_preserves_both_scored_experiments(tmp_path: Path) -> None:
    with DrawerStore(tmp_path / "replay.db", HashEmbeddingProvider(dimension=16)) as store:
        runner = NullRunner(observed="74 seconds", success=False)
        loop = _loop(store, runner)
        first = loop.step(question="Is it fast?", wing="demo", room="build")
        assert calibration_report(store, wing="demo").failed == 1

        runner.set_verdict(observed="42 seconds", success=True)
        loop.step(
            question="Is it fast with caching?",
            wing="demo",
            room="build",
            supersedes_id=first.observation_id,
        )
        report = calibration_report(store, wing="demo")
        assert (report.predictions, report.resolved, report.unresolved) == (2, 2, 0)
        assert (report.confirmed, report.failed) == (1, 1)
        assert report.success_rate == 0.5
        assert report.outcomes_by_room == {"build": 2}


def test_withdrawn_observation_is_no_longer_scored(tmp_path: Path) -> None:
    with DrawerStore(tmp_path / "withdrawn.db", HashEmbeddingProvider(dimension=16)) as store:
        loop = _loop(store, NullRunner(observed="42 seconds", success=True))
        first = loop.step(question="Is it fast?", wing="demo", room="build")
        assert calibration_report(store, wing="demo").confirmed == 1

        store.add(
            Drawer(
                wing="demo",
                room="build",
                content="Measurement withdrawn. The timer started late.",
                supersedes_id=first.observation_id,
            )
        )
        report = calibration_report(store, wing="demo")
        assert (report.predictions, report.resolved, report.unresolved) == (1, 0, 1)
        assert (report.confirmed, report.failed) == (0, 0)
        assert report.success_rate is None
        assert report.outcomes_by_room == {}
