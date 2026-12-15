"""Local return-path tests with synthetic answers and a test double for speech only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from cairntir import code_study
from cairntir.code_study import build_study, record_response
from cairntir.codeglass import retention_report
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.study import export_study_sources


def _speech_fixture(folder: Path, script: str) -> None:
    # The separate acceptance test exercises actual speech synthesis.
    (folder / "overview.txt").write_text(script, encoding="utf-8", newline="")
    (folder / "overview.wav").write_bytes(b"synthetic speech fixture")


@pytest.fixture()
def lesson_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[DrawerStore, dict]]:
    monkeypatch.setattr(code_study, "_speech", _speech_fixture)
    client = tmp_path / "client" / "billing.py"
    library = tmp_path / "pricing" / "rates.py"
    client.parent.mkdir()
    library.parent.mkdir()
    client.write_text("from pricing.rates import quote\ntotal = quote(7)\n", encoding="utf-8")
    library.write_text("def quote(units):\n    return units * 3\n", encoding="utf-8")
    with DrawerStore(tmp_path / "test.db", HashEmbeddingProvider(32)) as store:
        source = store.add(
            Drawer(
                wing="billing",
                room="projects",
                content="billing.py calls pricing.rates.quote for seven units.",
            )
        )
        export_study_sources(
            store,
            wing="billing",
            notebook_key="demo",
            selection={
                "patterns": [],
                "rules": [],
                "walkthroughs": [],
                "projects": [store.portable_identity(source.id)],
            },
            output=tmp_path / "sources",
        )
        yield (
            store,
            {
                "sources": tmp_path / "sources",
                "caller": client,
                "callee": library,
                "symbol": "quote",
                "output": tmp_path / "lesson",
            },
        )


def _answer(inputs: dict) -> dict:
    receipt = build_study(**inputs)
    return {
        "output": inputs["output"],
        "lesson_sha256": receipt["lesson_sha256"],
        "learner": "synthetic-a",
        "prediction": "It returns 10.",
        "teach_back": "The client passes 7. I thought pricing added a flat 3.",
        "error": "Confused unit price and flat fee.",
    }


def test_superseded_project_blocks_even_an_exact_retry(
    lesson_inputs: tuple[DrawerStore, dict],
) -> None:
    store, inputs = lesson_inputs
    response = _answer(inputs)
    record_response(store, **response)
    project = store.list_by(wing="billing", room="projects")[0]
    store.add(
        Drawer(
            wing="billing",
            room="projects",
            content="The fee is now per invoice.",
            supersedes_id=project.id,
        )
    )
    count = store.wing_counts()
    with pytest.raises(ValueError):
        record_response(store, **response)
    with pytest.raises(ValueError):
        record_response(store, **response, scores=[0.0, 0.5])
    assert store.wing_counts() == count


@pytest.mark.parametrize("file", ["caller", "callee", "overview.wav", "overview.txt", "quiz.json"])
def test_changed_sources_and_resealed_files_do_not_accept_old_answers(
    lesson_inputs: tuple[DrawerStore, dict], file: str
) -> None:
    store, inputs = lesson_inputs
    response = _answer(inputs)
    folder = inputs["output"]
    if file in {"caller", "callee"}:
        original = inputs[file]
        original.write_bytes(original.read_bytes() + b"# changed\n")
    else:
        target = folder / file
        target.write_bytes(target.read_bytes() + b"\n")
        receipt = folder / "receipt.json"
        hashes = json.loads(receipt.read_bytes())
        hashes[file] = hashlib.sha256(target.read_bytes()).hexdigest()
        receipt.write_bytes(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(ValueError):
        record_response(store, **response)
    assert store.wing_counts() == {"billing": 1}


@pytest.mark.parametrize(
    ("caller", "callee"),
    [
        ("fee = quote(7)", "quote = str"),
        ("fee = quote(7)", "from elsewhere import replacement as quote"),
        ("try:\n    pass\nexcept Exception as quote:\n    fee = quote(7)", ""),
        ("match value:\n    case {'fee': quote}:\n        fee = quote(7)", ""),
    ],
)
def test_shadowed_binding_does_not_produce_a_misleading_lesson(
    lesson_inputs: tuple[DrawerStore, dict], caller: str, callee: str
) -> None:
    _store, inputs = lesson_inputs
    inputs["caller"].write_text(f"from pricing.rates import quote\n{caller}\n", encoding="utf-8")
    lib = inputs["callee"]
    lib.write_text(lib.read_text(encoding="utf-8") + callee + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        build_study(**inputs)
    assert not inputs["output"].exists()


def test_retention_uses_one_learners_actual_pair_and_deduplicates_replays(
    lesson_inputs: tuple[DrawerStore, dict],
) -> None:
    store, inputs = lesson_inputs
    response = _answer(inputs)
    saved = record_response(store, **response)
    key = saved["walkthrough_id"]
    assert retention_report(store, walkthrough_id=key).immediate_drawer_id is None
    with pytest.raises(ValueError):
        record_response(store, **response, phase="delayed", scores=[0, 1])
    immediate = record_response(store, **response, scores=[0, 0.5])
    assert immediate["walkthrough_id"] == key
    assert immediate["prior_occurrences"] == 0
    other = {**response, "learner": "synthetic-b"}
    with pytest.raises(ValueError):
        record_response(store, **other, phase="delayed", scores=[1, 1])
    separate = record_response(store, **other, scores=[1, 1])
    assert separate["walkthrough_id"] != key
    assert separate["prior_occurrences"] == 0
    delayed = {
        **response,
        "phase": "delayed",
        "scores": [1, 0.5],
        "prediction": "The charge is 21.",
    }
    later = record_response(store, **delayed)
    assert later["prior_occurrences"] == 1
    report = retention_report(store, walkthrough_id=key)
    assert (report.immediate_drawer_id, report.delayed_drawer_id) == (
        immediate["assessment_id"],
        later["assessment_id"],
    )
    assert (report.immediate_score, report.delayed_score, report.retention_delta) == (
        0.25,
        0.75,
        0.5,
    )
    assert response["error"] in report.misunderstood_concepts
    assert response["prediction"] in store.get(report.immediate_drawer_id).content
    assert delayed["prediction"] in store.get(report.delayed_drawer_id).content
    count = store.wing_counts()
    replay = record_response(store, **delayed)
    assert replay["status"] == "replayed"
    assert replay["drawer_id"] == later["drawer_id"]
    assert replay["assessment_id"] == report.delayed_drawer_id
    with pytest.raises(ValueError):
        record_response(store, **response, scores=[1, 1])
    assert store.wing_counts() == count


def test_rebinding_in_a_single_import_is_refused(lesson_inputs: tuple[DrawerStore, dict]) -> None:
    _store, inputs = lesson_inputs
    inputs["caller"].write_text(
        "from pricing.rates import quote, substitute as quote\nfee = quote(7)\n", encoding="utf-8"
    )
    library = inputs["callee"]
    library.write_text(
        library.read_text(encoding="utf-8") + "def substitute(units):\n    return units * 4\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        build_study(**inputs)
    assert not inputs["output"].exists()
