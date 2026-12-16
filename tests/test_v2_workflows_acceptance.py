"""Offline tests for public preview workflows. Synthetic reports cannot qualify a pilot."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "ideation"


def _ideation(home: Path, action: str, *selection: str, refused: bool = False) -> dict:
    from cairntir.cli import app

    vault = home / "vault"
    vault.mkdir(exist_ok=True)
    cmd = [
        "ideation",
        action,
        "--store",
        str(home / "demo.db"),
        "--vault",
        str(vault),
        "--wing",
        "demo",
        "--offline-demo",
    ]
    if action == "run":
        cmd += ["--brief", str(EXAMPLE / "brief.json"), "--responses", str(EXAMPLE / "responses")]
    result = CliRunner().invoke(app, [*cmd, *selection])
    if refused:
        assert result.exit_code != 0
        assert "audience" in result.output.casefold(), result.output
        return {}
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    ("choice", "idea"),
    [
        (["--use-provisional"], "failing-check"),
        (["--select", "decision-reversal"], "decision-reversal"),
    ],
)
def test_ideation_reopens_ranked_work_and_selected_production_plan(
    tmp_cairntir_home: Path, choice: list[str], idea: str
) -> None:
    rank = _ideation(tmp_cairntir_home, "run")
    assert rank["status"] == "ranked" and rank["wing"] == "demo"
    rows = rank["angles"]
    assert len(rows) >= 20
    for key in ("id", "hook", "angle"):
        assert len({row[key].strip().casefold() for row in rows}) == len(rows)
    assert rank["provisional_id"] == rows[0]["id"] == "failing-check"
    assert [r["rank"] for r in rows] == list(range(1, len(rows) + 1))
    scores = [r["weighted_score"] for r in rows]
    assert scores == sorted(scores, reverse=True)
    for row in rows:
        assert row["source_ids"] and row["relevance"].strip()
        assert row["scores"] and all(score["reason"].strip() for score in row["scores"].values())
    result = _ideation(tmp_cairntir_home, "run", *choice)
    assert result["status"] == "complete" and result["selected_id"] == idea
    assert result["angles"] == rows
    channels = result["channels"]
    assert {c["channel_id"] for c in channels} == {
        "community-discussion",
        "newsletter",
        "short-video",
    }
    assert len({c["hook"].strip().casefold() for c in channels}) == len(channels)
    assert all(c["format_id"] and c["content"] and c["idea_id"] == idea for c in channels)
    assert "assumptions" in result
    outline = result["outline"]
    assert outline["idea_id"] == idea
    for key in ("hook", "points", "transitions", "action", "length", "production_notes"):
        assert outline[key], key
    assert result["actions"]
    paths = [Path(name).resolve(strict=True) for name in result["vault_paths"]]
    assert paths and all(p.is_relative_to((tmp_cairntir_home / "vault").resolve()) for p in paths)
    assert idea in "\n".join(p.read_text(encoding="utf-8") for p in paths)
    reopened = _ideation(tmp_cairntir_home, "show")
    for key in ("audience_revision", "selected_id", "angles", "channels", "outline", "actions"):
        assert reopened[key] == result[key]


def test_revised_audience_refuses_stale_selection(tmp_cairntir_home: Path) -> None:
    from cairntir.audience_lock import audience_lock, capture_audience

    rank = _ideation(tmp_cairntir_home, "run")
    args = (tmp_cairntir_home / "demo.db", tmp_cairntir_home / "vault", "demo")
    changed = capture_audience(
        *args,
        {
            "audience": "Library visitors",
            "channels": "Posters",
            "pain": "Missed closing hours",
            "sophistication": "New members",
            "desired_outcome": "Find the open days",
        },
    )
    assert changed["revision"] != rank["audience_revision"]
    _ideation(tmp_cairntir_home, "run", "--select", "decision-reversal", refused=True)
    assert audience_lock(*args)["snapshot_sha256"] == changed["snapshot_sha256"]


def _report(index: int) -> dict[str, str]:
    return {
        "schema": "cairntir.pilot.v1",
        "participant": f"P{index:02}",
        "build": "3885002b",
        "system": "Offline synthetic system",
        "host": "Synthetic CLI",
        "workflow": "prediction",
        "steps": f"Reopen the invented prediction for build {index}.",
        "expected": "The verdict remains visible.",
        "observed": f"Build {index} omitted its verdict.",
        "outcome": "fail" if index % 2 else "blocked",
        "impact": "Review stopped.",
        "recovery": "No attempt.",
        "improvement": f"Trace build {index} to the current observation.",
    }


def test_pilot_keeps_followups_without_counting_more_participants() -> None:
    from cairntir.pilot import review_pilot

    reports = [_report(i) for i in range(1, 10)]
    reports.append({**_report(10), "participant": "P01"})
    expected = {(r["participant"], r["observed"]) for r in reports}
    result = review_pilot(reports)
    assert result["distinct_codes"] == 9
    assert result["confirmed_participants"] == 0
    assert result["status"].casefold() != "complete"
    assert {(r["participant"], r["observed"]) for r in result["findings"]} == expected
    assert all(r["disposition"] for r in result["findings"])


def test_ten_synthetic_reports_cannot_certify_ten_human_outcomes() -> None:
    from cairntir.pilot import review_pilot

    result = review_pilot([_report(i) for i in range(1, 11)])
    assert result["distinct_codes"] == 10
    assert result["confirmed_participants"] == 0
    assert result["status"].casefold() != "complete"
    assert len(result["findings"]) == 10


@pytest.mark.parametrize("bad", [{"participant": "P11"}, {"observed": "  "}, {"confirmed": True}])
def test_pilot_rejects_invalid_or_self_certifying_input(bad: dict) -> None:
    from cairntir.pilot import review_pilot

    with pytest.raises(ValueError):
        review_pilot([{**_report(1), **bad}])
