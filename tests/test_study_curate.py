"""Checked one-drawer study edits, including concurrent publication and export authority."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import pytest
from tests.unit import test_study_delivery as delivery
from typer.testing import CliRunner

from cairntir import cli, study
from cairntir.access import AccessDenied, bind_grant, issue_grant
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import Sensitivity, WriteProvenance

case = delivery.case


def _edit(case, **overrides):
    args = {
        "action": "add",
        "category": "patterns",
        "drawer_id": case.drawers["patterns"].id,
        "wing": delivery.WING,
        "notebook_key": delivery.KEY,
        "output": case.output,
        "store": case.owner,
    }
    return study.curate_study_source(**{**args, **overrides})


def _pointer(case):
    return json.loads((case.output / "CURRENT.json").read_bytes())["generation"]


def test_cli_one_drawer_to_staged_notebook_then_remove_last(case, monkeypatch, tmp_path):
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path))
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)
    monkeypatch.setattr(cli, "_open_store", lambda *, read_only: nullcontext(case.owner))
    runner = CliRunner()
    source = case.drawers["projects"]
    identity = case.selection["projects"][0]
    common = [
        str(source.id),
        "--wing",
        delivery.WING,
        "--notebook-key",
        delivery.KEY,
        "--category",
        "projects",
        "--output",
        str(case.output),
        "--source-identity",
        identity,
        "--source-sha256",
        hashlib.sha256(source.content.encode()).hexdigest(),
    ]
    first = runner.invoke(cli.app, ["study-curate", "add", *common])
    assert first.exit_code == 0, first.output
    receipt = json.loads(first.stdout)
    assert receipt["schema"] == "cairntir.study-export-receipt.v1"
    assert receipt["generation"] == _pointer(case)
    assert [r["selected"] for r in receipt["sources"]] == [[], [], [], [identity]]
    stale = runner.invoke(cli.app, ["study-curate", "remove", *common])
    assert stale.exit_code == 1 and "--expected-generation" in stale.stderr
    assert not stale.stdout and _pointer(case) == receipt["generation"]
    stage = ["study-sync", "--output", str(case.output), "--destination", str(case.dest)]
    staged = runner.invoke(cli.app, stage)
    assert staged.exit_code == 0, staged.output
    body = json.loads(staged.stdout)
    assert body["generation"] == receipt["generation"]
    assert body["notebooklm"]["status"] == "UNVERIFIED"
    assert source.content in Path(body["plan"][-1]["path"]).read_text(encoding="utf-8")
    removed = runner.invoke(
        cli.app,
        ["study-curate", "remove", *common, "--expected-generation", receipt["generation"]],
    )
    assert removed.exit_code == 0, removed.output
    assert _pointer(case) != receipt["generation"]
    assert not any(r["selected"] for r in json.loads(removed.stdout)["sources"])


def test_edit_preserves_unrelated_sources_and_refuses_conflicts(case):
    first = _edit(case)
    v1 = first["generation"]
    assert _edit(case, expected_generation=v1)["status"] == "UNCHANGED"
    second = _edit(
        case, category="rules", drawer_id=case.drawers["rules"].id, expected_generation=v1
    )
    v2 = second["generation"]
    assert v1 != v2
    assert second["changes"]["patterns"] == "unchanged"
    assert second["sources"][0]["selected"] == first["sources"][0]["selected"]
    assert (
        Path(second["sources"][0]["path"]).read_bytes()
        == Path(first["sources"][0]["path"]).read_bytes()
    )
    for invalid in (
        {"expected_generation": v1},
        {"source_identity": str(uuid4())},
        {"action": "remove", "source_sha256": "0" * 64},
        {"category": "rules"},
        {"action": "remove", "category": "rules"},
        {"wing": "other"},
        {"notebook_key": "elsewhere"},
        {"category": "misc"},
        {"action": "replace"},
        {"drawer_id": 2**63},
    ):
        with pytest.raises(study.StudyExportError):
            _edit(case, **{"expected_generation": v2, **invalid})
        assert _pointer(case) == v2
    delivery.supersede(case, "rules", case.selection)
    with pytest.raises(study.StudyExportError, match="not current"):
        _edit(case, action="remove", expected_generation=v2)
    assert _pointer(case) == v2


def test_remove_multiple_superseded_selections_is_atomic_and_category_bound(
    case, monkeypatch, tmp_path
):
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path))
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)
    monkeypatch.setattr(cli, "_open_store", lambda *, read_only: nullcontext(case.owner))
    runner = CliRunner()
    original, peer, current = [
        case.drawers["patterns"],
        delivery.put(case.owner, "second old entry"),
        delivery.put(case.owner, "still valid"),
    ]
    identities = [case.owner.portable_identity(row.id) for row in (original, peer, current)]
    case.selection["patterns"] = identities
    version = delivery.export(case)["generation"]
    for row in (original, peer):
        delivery.put(case.owner, "superseded " + row.content, supersedes=row.id)
    common = [
        str(original.id),
        "--category",
        "patterns",
        "--wing",
        delivery.WING,
        "--notebook-key",
        delivery.KEY,
        "--output",
        str(case.output),
        "--expected-generation",
        version,
    ]
    for action, extras in (
        ("add", [identities[1]]),
        ("remove", []),
        ("remove", ["*"]),
        ("remove", [str(uuid4())]),
        ("remove", [identities[0]]),
        ("remove", [identities[1], identities[1]]),
        ("remove", [identities[1], identities[2]]),
        ("remove", [identities[1], case.selection["rules"][0]]),
    ):
        extra = [part for value in extras for part in ("--also-remove", value)]
        invalid = runner.invoke(cli.app, ["study-curate", action, *common, *extra])
        assert invalid.exit_code == 1 and not invalid.stdout, invalid.output
        assert _pointer(case) == version
    response = runner.invoke(
        cli.app, ["study-curate", "remove", *common, "--also-remove", identities[1]]
    )
    assert response.exit_code == 0, response.output
    receipt = json.loads(response.stdout)
    assert receipt["generation"] == _pointer(case) != version
    assert receipt["sources"][0]["selected"] == [identities[2]]
    assert receipt["sources"][1]["selected"] == case.selection["rules"]


def test_scoped_edit_requires_export_authority_and_never_adds_foreign_or_secret_data(case):
    wrong_wing = case.owner.add(Drawer(wing="foreign", room="patterns", content="foreign"))
    secret = case.owner.add(
        Drawer(wing=delivery.WING, room="patterns", content="confidential"),
        provenance=WriteProvenance.create(
            host="example", capture_path="test", sensitivity=Sensitivity.SECRET
        ),
    )
    for args in (
        {"drawer_id": wrong_wing.id},
        {"drawer_id": secret.id},
        {"expected_generation": "x"},
    ):
        with pytest.raises(study.StudyExportError):
            _edit(case, **args)
        assert not (case.output / "CURRENT.json").exists()
    grant = issue_grant(
        case.owner, scopes=[{"wing": delivery.WING, "rooms": ["patterns"]}], capabilities=["export"]
    )
    scoped = bind_grant(case.owner, grant)
    with pytest.raises(AccessDenied):
        scoped.get(case.drawers["patterns"].id)
    version = _edit(case, store=scoped)["generation"]
    with pytest.raises(AccessDenied):
        _edit(case, store=scoped, drawer_id=case.drawers["rules"].id, expected_generation=version)
    next_version = _edit(case, drawer_id=case.drawers["rules"].id, expected_generation=version)
    with pytest.raises(study.StudyExportError):
        _edit(case, store=scoped, action="remove", expected_generation=next_version["generation"])
    assert _pointer(case) == next_version["generation"]


@pytest.mark.parametrize("existing", [False, True])
def test_an_intervening_full_export_wins_even_before_first_curated_write(
    case, monkeypatch, existing
):
    generation = _edit(case)["generation"] if existing else None
    original = study.os.open
    winner = []

    def intervening_export(path, *args, **kwargs):
        if path == case.output / ".study.lock" and not winner:
            winner.append(None)
            winner[0] = delivery.export(case)["generation"]
        return original(path, *args, **kwargs)

    monkeypatch.setattr(study.os, "open", intervening_export)
    with pytest.raises(study.StudyExportError, match="generation changed"):
        _edit(
            case,
            drawer_id=case.drawers["rules"].id,
            category="rules",
            expected_generation=generation,
        )
    assert winner == [_pointer(case)]
    sources = study.read_study_sources(case.output)["manifest"]["sources"]
    assert {row["category"]: row["selected"] for row in sources} == case.selection
