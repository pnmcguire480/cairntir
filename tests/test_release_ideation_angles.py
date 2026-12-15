"""Check angle receipt binding and retry after an interrupted vault sync."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from acceptance.ideation_angles_unit.test_i02 import FixtureAdapter, _request
from acceptance.ideation_angles_unit.test_i02 import prepared as prepared
from cairntir import ideation_angles as angles
from cairntir.errors import ProjectionError


@pytest.mark.parametrize("fail_at", [1, 2], ids=["snapshot", "current"])
def test_interrupted_angle_export_keeps_original_error_and_allows_projection_only_retry(
    prepared, monkeypatch, fail_at
):
    adapter = FixtureAdapter()
    args = _request(prepared, adapter)
    original = angles.os.fsync
    syncs = []

    def interrupted(fd):
        syncs.append(fd)
        if len(syncs) == fail_at:
            raise OSError("interrupted synthetic angle export")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(angles.os, "fsync", interrupted)
        failed = angles.generate_angle_set(**args)

    assert failed["projection_status"] == ("missing" if fail_at == 1 else "pending")
    assert "interrupted synthetic angle export" in failed["projection_error"]
    assert not list(prepared["vault"].rglob(".angles-*"))
    assert not list(prepared["vault"].rglob(".ideation-*"))
    assert not Path(failed["current_note_path"]).exists()
    assert Path(failed["snapshot_path"]).exists() == (fail_at == 2)
    recovered = angles.project_angle_set(prepared["store"], prepared["vault"], prepared["wing"])
    assert recovered["projection_status"] == "ready"
    assert recovered["revision"] == failed["revision"]
    assert recovered["candidates"] == failed["candidates"]
    assert angles.generate_angle_set(**args)["replayed"]
    assert adapter.calls == 1


def test_angle_replay_rejects_a_valid_snapshot_from_another_request(prepared):
    adapter = FixtureAdapter()
    args = _request(prepared, adapter)
    first = angles.generate_angle_set(**args)
    second = angles.generate_angle_set(
        **{
            **args,
            "idempotency_key": "other",
            "brief": "Compare the catalog with an earlier shelf count.",
        }
    )
    assert first["revision"] != second["revision"]
    with closing(sqlite3.connect(prepared["store"])) as db, db:
        db.execute(
            """UPDATE cairntir_angle_sets
               SET (core_json,core_sha256)=(
                   SELECT core_json,core_sha256 FROM cairntir_angle_sets
                   WHERE wing=? AND revision=?
               )
               WHERE wing=? AND revision=?""",
            (args["wing"], second["revision"], args["wing"], first["revision"]),
        )
    with pytest.raises(ProjectionError, match="binding mismatch"):
        angles.generate_angle_set(**args)
    assert adapter.calls == 2
    assert angles.get_angle_set(prepared["store"], prepared["vault"], prepared["wing"]) == second
