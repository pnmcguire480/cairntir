"""Completeness checks for large wings."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from cairntir.calibration import calibration_report
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.consolidate import detect_contradictions
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer, Layer


def test_audit_discloses_omitted_essentials_only_after_the_display_limit(tmp_path: Path) -> None:
    with DrawerStore(tmp_path / "audit.db", HashEmbeddingProvider(dimension=8)) as store:
        backend = CairntirBackend(store)
        with store.transaction():
            for i in range(100):
                store.add(
                    Drawer(
                        wing="example", room="test", content=f"essential-{i}", layer=Layer.ESSENTIAL
                    )
                )
            store.add(
                Drawer(wing="other", room="test", content="other-wing", layer=Layer.ESSENTIAL)
            )
        full = backend.audit(wing="example")
        assert "essential drawers=100" in full
        assert "essential-0" in full
        assert "older essentials omitted" not in full

        store.add(
            Drawer(wing="example", room="test", content="essential-100", layer=Layer.ESSENTIAL)
        )
        partial = backend.audit(wing="example")
        assert "showing newest 100 essential drawers, older essentials omitted" in partial
        assert partial.count("essential-") == 100
        assert "essential-100" in partial
        assert "essential-0" not in partial
        assert "other-wing" not in partial


def test_calibration_uses_one_complete_scan_for_counts_and_contradictions(tmp_path: Path) -> None:
    with DrawerStore(tmp_path / "calibration.db", HashEmbeddingProvider(dimension=8)) as store:
        with store.transaction():
            outcomes = {0: "pass", 2500: "fail"}
            for i in range(2501):
                store.add(
                    Drawer(
                        wing="example",
                        room="test",
                        content=f"entry-{i}",
                        claim="build" if i in outcomes else None,
                        predicted_outcome=outcomes.get(i),
                    )
                )
        assert detect_contradictions(store, wing="example") == []
        with patch.object(store, "list_by", wraps=store.list_by) as scan:
            report = calibration_report(store, wing="example")
        assert report.predictions == 2
        assert report.contradictions == 1
        scan.assert_called_once_with(wing="example", limit=None)
