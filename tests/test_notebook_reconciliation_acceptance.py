"""Offline comparison against stated inventory cannot prove a NotebookLM delivery."""

from __future__ import annotations

from pathlib import Path

import pytest

from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.study import StudyExportError, export_study_sources, stage_notebook_delivery


def _manifest(store: DrawerStore, home: Path, selection: dict) -> list[dict]:
    output = home / "study"
    export = export_study_sources(
        store, wing="review", notebook_key="lesson", selection=selection, output=output
    )
    staged = stage_notebook_delivery(output, home / "plan")
    assert staged["notebooklm"]["status"] == "UNVERIFIED"
    names = {row["category"]: row["name"] for row in staged["plan"]}
    return [
        {
            "name": names[s["category"]],
            "source_id": s["source_id"],
            "selected": list(reversed(s["selected"])),
        }
        for s in reversed(export["sources"])
    ]


def test_four_sources_must_match_the_current_revision_after_an_item_is_removed(
    tmp_path: Path,
) -> None:
    from cairntir.study import reconcile_notebook

    output = tmp_path / "study"
    with DrawerStore(tmp_path / "local.db", HashEmbeddingProvider(32)) as store:
        selection = {}
        for category in ("patterns", "rules", "walkthroughs", "projects"):
            drawer = store.add(
                Drawer(wing="review", room=category, content=f"Study {category} source.")
            )
            selection[category] = [store.portable_identity(drawer.id)]
        extra = store.add(Drawer(wing="review", room="projects", content="Soon to be removed."))
        selection["projects"].append(store.portable_identity(extra.id))
        first = _manifest(store, tmp_path, selection)
        assert reconcile_notebook(output=output, observed=first)["status"] == "matched"
        selection["projects"].pop()
        current = _manifest(store, tmp_path, selection)
        assert first[0]["name"] != current[0]["name"]
    assert reconcile_notebook(output=output, observed=current)["status"] == "matched"
    for invalid in (
        first,
        current[:-1],
        [*current, current[0]],
        [{**current[0], "selected": first[0]["selected"]}, *current[1:]],
        [{**current[0], "source_id": current[1]["source_id"]}, *current[1:]],
        [{**current[0], "name": first[0]["name"]}, *current[1:]],
    ):
        with pytest.raises(StudyExportError):
            reconcile_notebook(output=output, observed=invalid)
