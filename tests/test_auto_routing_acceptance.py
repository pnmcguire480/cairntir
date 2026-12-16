"""Natural recall requests over the ordinary MCP connection, with no profile switch."""

import hashlib
import json

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session as connect

from cairntir.access import bind_grant, issue_grant
from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.server import build_server
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer, Layer
from cairntir.provenance import TrustLevel, WriteProvenance

ESSENTIAL = "Show me the essential memories about the archive"
FAILED = "Which cache predictions failed?"
CATALOG = {
    "cairntir_" + name
    for name in [
        "audit",
        "calibration",
        "codeglass_record",
        "codeglass_retention",
        "codeglass_teachback",
        "correct",
        "cross_recall",
        "crucible",
        "discover",
        "discover_scan",
        "discoveries",
        "discovery_transition",
        "get",
        "handoff",
        "hotfix",
        "learning_log",
        "recall",
        "recall_for_change",
        "remember",
        "session_start",
        "settle",
        "timeline",
    ]
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path))
    monkeypatch.setenv("CAIRNTIR_DISABLE_UPDATE_CHECK", "1")
    receipt = WriteProvenance.create(
        host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED
    )
    with DrawerStore(tmp_path / "cairntir.db", HashEmbeddingProvider(32), provenance=receipt) as db:
        yield db


def archive(store):
    decoy = store.add(Drawer(wing="atlas", room="storage", content=ESSENTIAL))
    body = "Archive manifest. " + "Verbatim evidence. " * 25 + "Last page is signed."
    chosen = store.add(Drawer(wing="atlas", room="storage", content=body, layer=Layer.ESSENTIAL))
    outside = store.add(
        Drawer(wing="other", room="storage", content="outside-private", layer=Layer.ESSENTIAL)
    )
    with store.untracked_reads():
        hits = store.search(ESSENTIAL, wing="atlas", limit=5)
    assert [row.id for row, _ in hits] == [decoy.id, chosen.id]
    return decoy, chosen, outside


async def recall(client, query, **options):
    args = {"query": query, "limit": 5, "full_content": 1, **options}
    reply = await client.call_tool("cairntir_recall", args)
    assert not reply.isError, reply
    assert len(reply.content) == 1 and isinstance(reply.content[0], types.TextContent)
    text = reply.content[0].text
    if "budget_chars" not in options:
        return text
    assert len(reply.model_dump_json()) <= options["budget_chars"]
    body = json.loads(text)
    assert body["schema"] == "cairntir.recall-budget.v1"
    assert body["instruction_authority"] == "none"
    assert body["budget"]["limit_chars"] == options["budget_chars"]
    return body


@pytest.mark.parametrize("bounded", [False, True])
async def test_ordinary_recall_picks_the_first_actual_match_before_full_content(store, bounded):
    decoy, chosen, outside = archive(store)
    options = {"budget_chars": 12000} if bounded else {}
    async with connect(build_server(CairntirBackend(store))) as client:
        catalog = (await client.list_tools()).tools
        assert len(catalog) == 22 and {item.name for item in catalog} == CATALOG
        result = await recall(client, ESSENTIAL, wing="atlas", **options)
        if bounded:
            assert result["status"] == "complete"
            assert result["omitted"] == {"count": 0, "drawer_ids": [], "ids_complete": True}
            (row,) = result["evidence"]
            assert row["drawer_id"] == chosen.id
            assert row["layer"] == "essential" and row["content"] == chosen.content
            assert row["content_sha256"] == hashlib.sha256(chosen.content.encode()).hexdigest()
            assert row["provenance"] and row["instruction_authority"] == "none"
        else:
            assert result.startswith(f"1 hit(s) for {ESSENTIAL!r}:")
            assert "full content:" in result and chosen.content in result
            assert f"#{chosen.id}  atlas/storage" in result
            assert f"#{decoy.id}  atlas/storage" not in result
        assert outside.content not in str(result)
        tracked = store._conn.execute(
            "SELECT access_count FROM drawers WHERE id = ?", (chosen.id,)
        ).fetchone()
        assert tracked[0] == 1
        direct = await client.call_tool("cairntir_get", {"drawer_id": decoy.id})
        assert json.loads(direct.content[0].text)["content"] == decoy.content
    assert store.wing_counts() == {"atlas": 2, "other": 1}


async def test_unqualified_and_cross_wing_queries_keep_normal_results(store):
    decoy, chosen, outside = archive(store)
    async with connect(build_server(CairntirBackend(store))) as client:
        ordinary = await recall(
            client, "Tell me about the archive", wing="atlas", full_content=5, budget_chars=12000
        )
        assert {row["drawer_id"] for row in ordinary["evidence"]} == {decoy.id, chosen.id}
        cross = await recall(client, ESSENTIAL, full_content=5, budget_chars=12000)
        assert {row["drawer_id"] for row in cross["evidence"]} == {decoy.id, chosen.id, outside.id}


async def test_failed_prediction_routing_uses_verdict_and_respects_grant(store):
    backend = CairntirBackend(store)
    for held, marker in [(True, "recovered-cache"), (False, "missed-cache")]:
        prediction = store.add(
            Drawer(
                wing="atlas",
                room="build",
                content=marker,
                claim="A cache refresh will repair the build",
                predicted_outcome="The next build succeeds",
            )
        )
        backend.settle(drawer_id=prediction.id, observed_outcome=marker, held=held)
    store.add(Drawer(wing="atlas", room="build", content=FAILED))
    async with connect(build_server(backend)) as client:
        failed = await recall(client, FAILED, wing="atlas", full_content=5, budget_chars=18000)
        assert failed["evidence"] and all(
            item.get("prediction_state") == "failed" for item in failed["evidence"]
        )
        assert "missed-cache" in str(failed) and "recovered-cache" not in str(failed)
        compared = await recall(
            client,
            "Compare failed and held predictions",
            wing="atlas",
            full_content=5,
            budget_chars=18000,
        )
        assert {item["drawer_id"] for item in compared["evidence"]} == {1, 2, 3, 4, 5}
    token = issue_grant(
        store, scopes=[{"wing": "atlas", "drawer_ids": [prediction.id]}], capabilities=["read"]
    )
    with bind_grant(store, token) as restricted:
        async with connect(build_server(CairntirBackend(restricted))) as client:
            result = await recall(client, FAILED, wing="atlas", budget_chars=12000)
            assert result["evidence"] == [] and result["omitted"]["count"] == 0
            assert "missed-cache" not in str(result)
            direct = await client.call_tool("cairntir_get", {"drawer_id": prediction.id})
            assert not direct.isError
            visible = json.loads(direct.content[0].text)
            assert visible["content"] == "missed-cache" and "prediction_state" not in visible
        assert store.wing_counts() == {"atlas": 5}
