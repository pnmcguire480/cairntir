"""Behavioral checks for the host-authored ideation route."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from cairntir.ideation_workflow import app

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "ideation"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "vault").mkdir()
    shutil.copytree(_EXAMPLE, tmp_path / "drafts")
    return tmp_path


def _invoke(project: Path, command: str, *args: str, error: str | None = None) -> dict[str, Any]:
    flags = [
        "--offline-demo",
        "--wing",
        "apricot",
        "--store",
        str(project / "ideas.db"),
        "--vault",
        str(project / "vault"),
    ]
    if command == "run":
        flags += [
            "--brief",
            str(project / "drafts" / "brief.json"),
            "--responses",
            str(project / "drafts" / "responses"),
        ]
    result = CliRunner().invoke(app, [command, *flags, *args])
    if error is not None:
        assert result.exit_code == 1 and error in result.output, (result.output, result.exception)
        return {}
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


def test_direct_unattended_run_and_optional_steering(project: Path) -> None:
    result = _invoke(project, "run", "--use-provisional")
    assert result["selected_id"] == result["provisional_id"]
    assert result["attribution"] == "host_response_unverified"
    provenance = result["generation_provenance"]
    assert provenance["channels"]["kind"] == "host_response_unverified"
    assert provenance["outline"][0]["adapter"]["transport"] == "injected_fixture"
    assert not result["human_confirmation"]
    assert _invoke(project, "run", "--use-provisional") == result

    revised = _invoke(project, "run", "--select", "decision-reversal")
    assert revised["angles"] == result["angles"]
    assert revised["outline_ref"] != result["outline_ref"]
    assert revised["selection_history"][-1]["candidate_id"] == "decision-reversal"
    assert revised["selection_mode"] == "caller_steering"
    assert all(action["idea_id"] == revised["selected_id"] for action in revised["actions"])
    assert revised["actions"][1]["depends_on"] == [revised["actions"][0]["ref"]]
    assert revised["outline"]["length"]["estimate"] == 30
    assert len(revised["outline"]["transitions"]) == len(revised["outline"]["points"]) + 1

    # Reopening never needs the response files, and preserves surrounding user notes.
    (project / "drafts").rename(project / "archived")
    outline = next(Path(p) for p in revised["vault_paths"] if Path(p).stem == "decision-reversal")
    with outline.open("a", encoding="utf-8") as handle:
        handle.write("\nA private production note\n")
    assert _invoke(project, "show") == revised
    assert "private production note" in outline.read_text(encoding="utf-8")
    action = next(Path(p) for p in revised["vault_paths"] if Path(p).stem == "record")
    action.write_text("Changed by hand", encoding="utf-8")
    _invoke(project, "show", error="evidence has changed")
    assert action.read_text(encoding="utf-8") == "Changed by hand"


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (["--select", "missing"], "ranked set"),
        (["--select", "baseline-run"], "exactly one channels response"),
        (["--select", "baseline-run", "--use-provisional"], "Choose either"),
    ],
)
def test_invalid_or_unwritten_selections_keep_only_the_ranking(
    project: Path, arguments: list[str], error: str
) -> None:
    ranked = _invoke(project, "run")
    _invoke(project, "run", *arguments, error=error)
    assert _invoke(project, "show") == ranked
    assert not list((project / "vault").rglob("actions"))


@pytest.mark.parametrize(
    ("defect", "error"),
    [
        ("limit", "exceeds its limit"),
        ("hook", "distinct"),
        ("angle", "selected angle"),
        ("source", "unknown or duplicate source"),
        ("origin", "audience brief"),
        ("crossed", "selected channel hook"),
        ("bridge", "outside its bounds"),
    ],
)
def test_host_files_cannot_bypass_existing_constraints(
    project: Path, defect: str, error: str
) -> None:
    ranked = _invoke(project, "run")
    stage = "outlines" if defect in {"crossed", "bridge"} else "channels"
    path = project / "drafts" / "responses" / f"{stage}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    item = data["responses"][0]
    if defect == "limit":
        item["response"]["adaptations"][2]["content"]["screen_text"] = "é" * 61
    elif defect == "hook":
        channels = item["response"]["adaptations"]
        channels[1]["hook"] = channels[0]["hook"].upper()
    elif defect == "source":
        item["response"]["adaptations"][0]["source_ids"] = ["irrelevant"]
    elif defect == "angle":
        item["angle"] = data["responses"][1]["angle"]
    elif defect == "origin":
        data["brief_sha256"] = "0" * 64
    elif defect == "crossed":
        item["hook"] = data["responses"][1]["hook"]
    else:
        item["response"]["outline"]["bridges"].pop()
    path.write_text(json.dumps(data), encoding="utf-8")
    _invoke(project, "run", "--use-provisional", error=error)
    assert _invoke(project, "show") == ranked
