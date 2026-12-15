"""Synthetic review ledger exercises only. No participant, URL, or report is evidence."""

from __future__ import annotations

import hashlib
import json

import pytest

from cairntir.pilot import review_pilot


def _synthetic(code: int, outcome: str = "fail") -> dict[str, str]:
    return {
        "schema": "cairntir.pilot.v1",
        "participant": f"P{code:02}",
        "build": "test-only",
        "system": "synthetic",
        "host": "synthetic",
        "workflow": "reversal",
        "steps": "Open the synthetic château record.",
        "expected": "Correction is visible.",
        "observed": f"Simulated outcome {outcome} in test case {code}.",
        "outcome": outcome,
        "impact": "No real user.",
        "recovery": "Test reset.",
        "improvement": "Make the reversal date clearer.",
    }


def _review(report: dict[str, str]) -> dict[str, str]:
    code = int(report["participant"][1:])
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {
        "report_sha256": hashlib.sha256(canonical.encode()).hexdigest(),
        "github": f"synthetic-reader-{code}",
        "signup": f"https://github.com/pnmcguire480/cairntir/issues/198#issuecomment-999999999999999999{code}",
        "reviewer": "synthetic-reviewer",
        "disposition": "pass" if report["outcome"] == "pass" else "deferred",
        "evidence": f"Synthetic review case {code}",
    }


def test_only_distinct_attestations_and_all_dispositions_enable_audit() -> None:
    reports = [_synthetic(i, "pass" if i == 1 else "fail") for i in range(1, 11)]
    followup = _synthetic(3, "blocked")
    # Same JSON in a different key order is a replay. A second observation is separate.
    batch = [*reports, dict(reversed(list(reports[0].items()))), followup]
    reviews = [_review(r) for r in reports]
    first = review_pilot(batch, reviews=reviews)
    assert first["confirmed_participants"] == 10
    assert first["pending"] == 1
    assert first["status"] == "pending"
    assert len(first["findings"]) == 11
    assert first["verification"] == "reviewer_attested"
    extra = {**_review(followup), "disposition": "regression", "evidence": "Synthetic followup"}
    final = review_pilot(batch, reviews=[extra, *reversed(reviews)])
    assert final["status"] == "ready_for_audit"
    assert final["pending"] == 0
    assert final["confirmed_participants"] == 10
    reviewed = {r["report_sha256"]: r for r in final["findings"]}
    assert reviewed[extra["report_sha256"]]["disposition"] == "regression"
    assert reviewed[extra["report_sha256"]]["evidence"] == extra["evidence"]
    assert all("github" not in r and "signup" not in r for r in reviewed.values())
    assert review_pilot(batch)["confirmed_participants"] == 0


def test_review_binding_does_not_follow_edits_or_accept_multiple_dispositions() -> None:
    original = _synthetic(1)
    review = _review(original)
    with pytest.raises(ValueError):
        review_pilot([{**original, "impact": "Changed after review"}], reviews=[review])
    with pytest.raises(ValueError):
        review_pilot([original], reviews=[review, {**review, "disposition": "duplicate"}])


@pytest.mark.parametrize("field", ["github", "signup"])
def test_slot_and_identity_cannot_be_reused_independently(field: str) -> None:
    first, second, followup = _synthetic(1), _synthetic(2), _synthetic(1, "blocked")
    a, b = _review(first), _review(second)
    with pytest.raises(ValueError):
        review_pilot(
            [first, second],
            reviews=[a, {**b, field: a[field].upper() if field == "github" else a[field]}],
        )
    with pytest.raises(ValueError):
        review_pilot([first, followup], reviews=[a, {**_review(followup), field: b[field]}])


@pytest.mark.parametrize(
    "bad",
    [
        {"reviewer": " @SYNTHETIC-READER-1 "},
        {"github": "not a login"},
        {"signup": "https://example.invalid/#issuecomment-99"},
        {"evidence": " "},
        {"disposition": "pass"},
        {"disposition": "resolved"},
        {"report_sha256": "0" * 64},
        {"status": "complete"},
    ],
)
def test_invalid_review_never_counts(bad: dict[str, str]) -> None:
    report = _synthetic(1)
    with pytest.raises(ValueError):
        review_pilot([report], reviews=[{**_review(report), **bad}])


def test_passing_report_cannot_be_disposed_as_failure() -> None:
    report = _synthetic(1, "pass")
    with pytest.raises(ValueError):
        review_pilot([report], reviews=[{**_review(report), "disposition": "regression"}])
