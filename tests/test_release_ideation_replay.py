"""An intact request hash must not authorize a different committed outline graph."""

from dataclasses import replace

import pytest

from cairntir import ideation_outlines as outlines
from test_release_ideation import case as case
from test_release_ideation import outline_args


@pytest.mark.parametrize("strategy", ["monolithic_v1", "staged_v2"])
def test_replay_rejects_a_swapped_commit_even_when_both_graphs_are_valid(
    case, strategy, monkeypatch
):
    args = outline_args(case, strategy)
    first = outlines.generate_outline_set(case.db, **args)
    other = outline_args(case, strategy)
    other["idempotency_key"] = "other"
    other["requests"][0]["format_id"] = "other-format"
    second = outlines.generate_outline_set(case.db, **other)
    assert first["requests"] != second["requests"]
    assert first["ref"] != second["ref"]
    calls = args["adapter"].calls
    original = case.db.workflow_receipt
    substituted = []

    def crossed_commit(key):
        receipt = original(key)
        if receipt and key.endswith(":commit") and receipt.result == {"ref": first["ref"]}:
            substituted.append(key)
            return replace(receipt, result={"ref": second["ref"]})
        return receipt

    with monkeypatch.context() as patch:
        patch.setattr(case.db, "workflow_receipt", crossed_commit)
        with pytest.raises(outlines.OutlineError) as error:
            outlines.generate_outline_set(case.db, **args)
    assert substituted
    assert error.value.code == "CORRUPT_ARTIFACT"
    restored = outlines.generate_outline_set(case.db, **args)
    assert restored["replayed"] and restored["ref"] == first["ref"]
    assert args["adapter"].calls == calls
