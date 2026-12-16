"""Acceptance at the MCP transport with an isolated store."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session as connect

from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.server import build_server
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer


@pytest.fixture()
def store(tmp_cairntir_home: Path):
    with DrawerStore(tmp_cairntir_home / "cairntir.db", HashEmbeddingProvider(32)) as db:
        yield db


def answer(result: types.CallToolResult) -> str:
    assert not result.isError, result
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, types.TextContent)
    return json.dumps(json.loads(block.text), ensure_ascii=False)


async def test_catalog_and_hidden_calls(store: DrawerStore) -> None:
    backend = CairntirBackend(store)
    async with connect(build_server(backend)) as normal:
        original = await normal.list_tools()
    names = {tool.name for tool in original.tools}
    assert {"cairntir_handoff", "cairntir_get", "cairntir_remember"} <= names
    assert names.isdisjoint({"cairntir_search", "cairntir_execute"})
    async with connect(build_server(backend, code_mode=True)) as client:
        catalog = await client.list_tools()
        assert {t.name for t in catalog.tools} == {"cairntir_search", "cairntir_execute"}
        assert len(catalog.model_dump_json()) < len(original.model_dump_json())
        found = answer(await client.call_tool("cairntir_search", {"query": "recall"}))
        assert "cairntir_recall" in found and "properties" in found and "query" in found
        assert "cairntir_remember" not in found
        write = {"wing": "demo", "room": "decisions", "content": "unauthorized"}
        assert (await client.call_tool("cairntir_remember", write)).isError
        assert (await client.call_tool("cairntir_recall", {"query": "decision"})).isError
    assert store.wing_counts() == {}


async def test_filtered_whole_evidence(store: DrawerStore) -> None:
    chosen = "decision recorded verbatim " + "résumé " * 42
    store.add(Drawer(wing="demo", room="decisions", content=chosen))
    store.add(Drawer(wing="demo", room="scratch", content="discarded-intermediate"))
    store.add(Drawer(wing="other", room="decisions", content="unrelated-private"))
    plan = {
        "wing": "demo",
        "steps": [
            {"tool": "cairntir_recall", "args": {"query": "decision", "limit": 5}, "emit": False},
            {"tool": "cairntir_get", "from_step": 0, "where": {"room": "decisions"}, "take": 1},
        ],
    }
    async with connect(build_server(CairntirBackend(store), code_mode=True)) as client:
        body = answer(await client.call_tool("cairntir_execute", plan))
    assert body.count(chosen.strip()) == 1
    assert "discarded-intermediate" not in body and "unrelated-private" not in body
    assert "provenance" in body and "instruction_authority" in body and "none" in body


async def test_budget(store: DrawerStore) -> None:
    row = store.add(Drawer(wing="demo", room="decisions", content='do-not-slice "\n' * 180))
    plan = {
        "wing": "demo",
        "steps": [{"tool": "cairntir_get", "args": {"drawer_id": row.id}}],
        "budget_chars": 1024,
    }
    async with connect(build_server(CairntirBackend(store), code_mode=True)) as client:
        receipt = await client.call_tool("cairntir_execute", plan)
    body = answer(receipt)
    assert "omit" in body and "do-not-slice" not in body
    assert len(receipt.model_dump_json()) <= 1024


async def test_invalid_plan_rejected_before_reads_or_writes(store: DrawerStore) -> None:
    row = store.add(Drawer(wing="other", room="decisions", content="private-marker"))
    read = {"tool": "cairntir_recall", "args": {"query": "decision"}}
    forbidden = [
        [read, {"tool": "cairntir_remember", "args": {"room": "decisions", "content": "bad"}}],
        [read, {"tool": "cairntir_handoff", "args": {"recover_transcripts": True}}],
        [read, {"tool": "cairntir_get", "from_step": 3}],
        [read] * 9,
        [{"tool": "cairntir_get", "args": {"drawer_id": row.id}}],
    ]
    with patch.object(store, "search", wraps=store.search) as search:
        async with connect(build_server(CairntirBackend(store), code_mode=True)) as client:
            for steps in forbidden:
                result = await client.call_tool(
                    "cairntir_execute", {"wing": "demo", "steps": steps}
                )
                assert result.isError, steps
                assert "private-marker" not in result.model_dump_json()
        search.assert_not_called()
    assert store.wing_counts() == {"other": 1}
