"""A memory supplied through the standard backend cannot reassign a learner's results."""

from __future__ import annotations

import hashlib
import json

import pytest

import test_code_study_returns as support
from cairntir.code_study import record_response
from cairntir.codeglass import retention_report
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.store import DrawerStore

lesson_inputs = support.lesson_inputs


def _canonical(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@pytest.mark.parametrize("change", ["learner", "rehashed-learner", "assessment", "replay"])
def test_copied_return_cannot_authorize_a_review_or_steal_a_replay(
    lesson_inputs: tuple[DrawerStore, dict], change: str
) -> None:
    store, inputs = lesson_inputs
    response = support._answer(inputs)
    scores = [0.0, 0.5]
    first = record_response(store, **response, scores=scores)
    other = {**response, "learner": "synthetic-other"}
    row = store.get(first["drawer_id"])
    metadata = {**row.metadata, "learner": other["learner"]}
    content = row.content
    if change == "rehashed-learner":
        body = {**json.loads(row.content), "learner": other["learner"]}
        content = _canonical(body)
        metadata["answer_sha256"] = hashlib.sha256(content.encode()).hexdigest()
        metadata["response_sha256"] = hashlib.sha256(
            _canonical({**body, "scores": scores}).encode()
        ).hexdigest()
    elif change == "assessment":
        # A genuine ungraded second learner has no right to the first learner's grade.
        ungraded = record_response(store, **other)
        original = store.get(ungraded["drawer_id"])
        content = original.content
        metadata = {
            **original.metadata,
            "assessment_id": first["assessment_id"],
            "evidence_ids": [*original.metadata["evidence_ids"], first["assessment_id"]],
        }
    elif change == "replay":
        metadata = {**row.metadata, "assessment_id": 9999}
    CairntirBackend(store).remember(
        wing=row.wing, room=row.room, content=content, metadata=metadata
    )
    before = store.wing_counts()
    key = first["walkthrough_id"]
    if change == "replay":
        try:
            replay = record_response(store, **response, scores=scores)
        except ValueError as exc:
            assert str(exc).strip()
        else:
            assert replay["drawer_id"] == first["drawer_id"]
            assert replay["assessment_id"] == first["assessment_id"]
    else:
        with pytest.raises(ValueError):
            record_response(store, **other, phase="delayed", scores=[0.0, 0.0])
    assert store.wing_counts() == before
    original_report = retention_report(store, walkthrough_id=key)
    assert original_report.immediate_drawer_id == first["assessment_id"]
    assert original_report.delayed_drawer_id is None
