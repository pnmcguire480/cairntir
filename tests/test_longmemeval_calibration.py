"""C50 calibration separation, safe continuation and audited results."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scripts import longmemeval_bench as bench

from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.provenance import TrustLevel, WriteProvenance


def dataset(root: Path) -> Path:
    path = root / "data.json"
    sessions = [[{"role": "user", "content": "session" + str(i)}] for i in range(15)]
    rows = [
        {
            "question_id": key,
            "question_type": "single-session-user",
            "question": "session2",
            "answer_session_ids": ["s2"] if key == "first" else [],
            "haystack_session_ids": [f"s{i}" for i in range(15)],
            "haystack_sessions": sessions,
        }
        for key in ("first", "second_abs")
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


def test_profile_uses_only_unique_scored_settlements(tmp_path: Path) -> None:
    source, prior = tmp_path / "source.db", tmp_path / "prior.json"
    with DrawerStore(
        source,
        HashEmbeddingProvider(),
        provenance=WriteProvenance.create(
            host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED
        ),
    ) as store:
        backend = CairntirBackend(store)
        for n in range(4):
            backend.remember(
                wing="project", room="notes", content=f"private-{n}", predicted_outcome="private"
            )
            key = 1 + 2 * n
            backend.settle(drawer_id=key, observed_outcome="private", held=n != 1)
            if n != 1:
                store.reinforce(key)
            else:
                store.weaken(key)
        backend.settle(drawer_id=5, observed_outcome="private", held=False)
        backend.settle(drawer_id=7, observed_outcome="private", held=False)
    before = bench.sha256_file(source)
    assert (
        bench.main(
            ["--store", str(source), "--wing", "project", "--export-calibration", str(prior)]
        )
        == 0
    )
    assert bench.sha256_file(source) == before
    profile = json.loads(prior.read_text(encoding="utf-8"))
    assert profile["held"] == profile["failed"] == 1
    assert profile["distribution"] == [[0.0, 1], [2.0, 1]]
    assert "private" not in json.dumps(profile)
    data = dataset(tmp_path)
    out = tmp_path / "out"
    args = [
        "--dataset",
        str(data),
        "--home",
        str(tmp_path / "home"),
        "--out",
        str(out),
        "--embedder",
        "hash",
    ]
    assert bench.main([*args, "--calibration", str(prior)]) == 0
    observed = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert observed["calibration_sha256"] == bench.sha256_file(prior)
    assert observed["search"]["limit"] == 10
    assert bench.main(["--verify", str(out), "--dataset", str(data)]) == 0
    with pytest.raises(ValueError, match="configuration"):
        bench.main(args)


def test_reranking_cannot_depend_on_answer_ids_or_labels(tmp_path: Path) -> None:
    question = json.loads(dataset(tmp_path).read_text(encoding="utf-8"))[0]
    embedder = HashEmbeddingProvider()
    scratch = tmp_path / "scratch"
    distribution = [[0.0, 1], [2.0, 1]]
    ranked = bench.run_question(question, embedder, scratch, distribution=distribution)
    question["answer_session_ids"] = ["s9"]
    question["answer"] = "session9"
    altered = bench.run_question(question, embedder, scratch, distribution=distribution)
    assert ranked["ranked"] == altered["ranked"]
    assert ranked["ranked"] != bench.run_question(question, embedder, scratch)["ranked"]
    assert ranked["search_seconds"] >= 0


def test_malformed_input_and_scratch_are_not_silently_reused(tmp_path: Path) -> None:
    question = json.loads(dataset(tmp_path).read_text(encoding="utf-8"))[0]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    marker = scratch / "keep.txt"
    marker.write_text("unrelated", encoding="utf-8")
    bench.run_question(question, HashEmbeddingProvider(), scratch)
    assert marker.read_text(encoding="utf-8") == "unrelated"
    broken = tmp_path / "broken.json"
    broken.write_text("[" + json.dumps(question) + ",", encoding="utf-8")
    with pytest.raises(ValueError):
        list(bench._questions(broken, None))
