"""Replayed failure codes and evidence must belong to the original request."""

from dataclasses import replace

import pytest

from cairntir import ideation_outlines as outlines
from test_release_ideation import assert_failed_attempt, outline_args
from test_release_ideation import case as case


@pytest.mark.parametrize("strategy", ["monolithic_v1", "staged_v2"])
def test_wrong_failure_receipt_cannot_reclassify_the_original_outcome(case, strategy, monkeypatch):
    original = outline_args(case, strategy)
    original["adapter"].changes[0] = b"{}"
    malformed = assert_failed_attempt(case, original, "INVALID_RESPONSE", 1)

    other = outline_args(case, strategy)
    other["idempotency_key"] = "network-interruption"
    other["requests"][0]["format_id"] = "other-format"
    other["adapter"].changes[0] = ConnectionResetError("unrelated exchange")
    with pytest.raises(outlines.OutlineError) as interrupted:
        outlines.generate_outline_set(case.db, **other)
    assert interrupted.value.code == "PROVIDER_UNAVAILABLE"
    unavailable = interrupted.value.attempt_ref
    assert unavailable and unavailable != malformed

    read = case.db.workflow_receipt
    substituted = []

    def crossed_failure(key):
        record = read(key)
        if record and key.endswith(":failure") and record.result == {"ref": malformed}:
            substituted.append(key)
            return replace(record, result={"ref": unavailable})
        return record

    with monkeypatch.context() as patch:
        patch.setattr(case.db, "workflow_receipt", crossed_failure)
        with pytest.raises(outlines.OutlineError) as error:
            outlines.generate_outline_set(case.db, **original)
    assert substituted
    assert error.value.code == "CORRUPT_ARTIFACT"
    assert error.value.attempt_ref != unavailable
    with pytest.raises(outlines.OutlineError) as restored:
        outlines.generate_outline_set(case.db, **original)
    assert restored.value.code == "INVALID_RESPONSE"
    assert restored.value.attempt_ref == malformed
    assert original["adapter"].calls == other["adapter"].calls == 1
