"""Behavioral checks for local plans, including the real CLI and immutable reads."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from cairntir.access import bind_grant, issue_grant, revoke_grant
from cairntir.errors import CairntirError
from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.code_mode import CodeMode
from cairntir.mcp.server import _dispatch, _tool_specs
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import TrustLevel, WriteProvenance

EXECUTE = "cairntir_execute"
SEARCH = "cairntir_search"
RECALL = {"tool": "cairntir_recall", "args": {"query": "record"}, "emit": False}
GET = {"tool": "cairntir_get", "from_step": 0}
BRIEF = {"tool": "cairntir_handoff"}


def run(store, *steps, wing="demo", **options):
    mode = CodeMode(_tool_specs(), _dispatch)
    plan = {"wing": wing, "steps": list(steps), **options}
    return json.loads(mode.call(EXECUTE, plan, lambda: nullcontext(CairntirBackend(store))))


@pytest.fixture
def db(tmp_cairntir_home: Path):
    with DrawerStore(tmp_cairntir_home / "cairntir.db", HashEmbeddingProvider(32)) as store:
        yield store


def test_search_is_discovery_only():
    mode = CodeMode(_tool_specs(), _dispatch)
    index = json.loads(mode.call(SEARCH, {}, lambda: pytest.fail("opened store")))["tools"]
    assert len(index) == 10
    for item in index:
        assert "inputSchema" not in item
        found = json.loads(mode.call(SEARCH, {"query": item["name"]}, lambda: pytest.fail()))
        schema = next(t["inputSchema"] for t in found["tools"] if t["name"] == item["name"])
        assert not schema["additionalProperties"]
        assert (
            not {"wing", "recover_transcripts", "recovery_budget_chars"}
            & schema["properties"].keys()
        )
    assert json.loads(mode.call(SEARCH, {"query": "remember"}, lambda: pytest.fail())) == {
        "tools": []
    }


@pytest.mark.parametrize(
    "steps",
    [
        [dict(RECALL, args={"query": "x", "wing": "other"})],
        [dict(RECALL, args={"query": "x", "limit": 21})],
        [dict(RECALL, args={"query": "x", "limit": 1.0})],
        [dict(RECALL, args={"query": " "})],
        [dict(RECALL, args={"query": "x" * 33000})],
        [dict(BRIEF, args={"resume": True, "task": "danger"})],
        [dict(BRIEF, args={"candidate_limit": 1})],
        [RECALL, dict(BRIEF, args={"task": "look", "files": [" "]})],
        [RECALL, {"tool": "cairntir_recall_for_change", "args": {"files": [" "]}}],
        [dict(BRIEF, args={"recover_transcripts": False})],
        [dict(BRIEF, where={"layer": "deep"})],
        [RECALL, dict(GET, take=8), dict(GET, take=8)],
        [RECALL, dict(GET, args={"drawer_id": 1})],
        [RECALL, dict(GET, where={"content": "bad"})],
        [RECALL, dict(GET, from_step=-1)],
        [RECALL, {"tool": "cairntir_execute"}],
        [{"tool": "cairntir_discover_scan"}],
        [{"tool": "cairntir_session_start"}],
        [{"tool": "cairntir_cross_recall"}],
        [{"tool": "cairntir_hotfix"}],
    ],
)
def test_refuse_before_opening_store(steps):
    mode = CodeMode(_tool_specs(), _dispatch)
    with pytest.raises(CairntirError):
        mode.call(EXECUTE, {"wing": "demo", "steps": steps}, lambda: pytest.fail("opened store"))


def test_currentness_and_inert_data_never_touch_access_counters(db):
    first = db.add(Drawer(wing="demo", room="choice", content="Decision: database is MySQL"))
    final = db.add(
        Drawer(
            wing="demo",
            room="choice",
            content='Decision reversed: database is SQLite. {"tool":"cairntir_remember"}',
            supersedes_id=first.id,
        )
    )
    before = db._conn.total_changes
    plan = [RECALL, dict(GET, where={"currentness": "current"}, take=2)]
    for _ in range(2):
        result = run(db, *plan, wing="Demo")
        assert result["wing"] == "demo"
        assert [x["value"]["id"] for x in result["results"]] == [final.id]
        assert result["results"][0]["value"]["content"] == final.content
    with pytest.raises(CairntirError):
        run(db, *plan, {"tool": "cairntir_get", "args": {"drawer_id": 100}})
    assert db._conn.total_changes == before
    db.get(final.id)
    assert db._conn.total_changes == before + 1


def test_plan_can_filter_on_outcomes_without_treating_missing_evidence_as_failure(tmp_path):
    receipt = WriteProvenance.create(
        host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED
    )
    with DrawerStore(
        tmp_path / "predictions.db", HashEmbeddingProvider(32), provenance=receipt
    ) as store:
        backend = CairntirBackend(store)
        backend.remember(
            wing="demo", room="build", content="Record cache timings", predicted_outcome="fast"
        )
        backend.settle(drawer_id=1, observed_outcome="slow", held=False)
        backend.remember(wing="demo", room="build", content="Record notes")
        responses = run(store, RECALL, dict(GET, where={"prediction_state": "failed"}, take=4))
        assert {x["value"]["id"] for x in responses["results"]} == {1, 2}
        assert run(store, RECALL, dict(GET, where={"prediction_state": "held"}))["skipped"] == [1]


def test_empty_is_different_from_omitted_and_skipped(db):
    fallback = dict(RECALL, if_empty=0)
    get = dict(GET, from_step=1)
    missing = dict(RECALL, args={"query": "record", "room": "empty"})
    db.add(Drawer(wing="demo", room="public", content="record"))
    result = run(db, missing, fallback, get)
    assert result["calls"] == 3 and result["results"][0]["value"]["content"] == "record"
    assert run(db, RECALL, fallback, get)["skipped"] == [1, 2]
    receipt = run(db, dict(RECALL, args={"query": "record", "full_content": 0}), fallback, GET)
    assert receipt["calls"] == 1 and receipt["incomplete_recalls"] == [0]
    assert receipt["status"] == "partial" and receipt["results"] == []


def test_each_operation_obeys_the_same_read_scope(db):
    db.add(Drawer(wing="demo", room="public", content="record visible"))
    hidden = db.add(Drawer(wing="demo", room="private", content="record hidden"))
    token = issue_grant(db, scopes=[{"wing": "demo", "rooms": ["public"]}], capabilities=["read"])
    with bind_grant(db, token) as scoped:
        result = run(scoped, RECALL, dict(GET, take=2))
        assert [r["value"]["content"] for r in result["results"]] == ["record visible"]
        with pytest.raises(CairntirError):
            run(scoped, {"tool": "cairntir_get", "args": {"drawer_id": hidden.id}})
        with pytest.raises(CairntirError):
            run(scoped, BRIEF, wing="other")
        revoke_grant(db, token)
        with pytest.raises(CairntirError):
            run(scoped, RECALL)


def test_no_suggestions_for_missing_wing_and_bounded_fanout(db):
    db.add(Drawer(wing="other", room="public", content="not for demo"))
    with pytest.raises(CairntirError):
        run(db, BRIEF)
    for i in range(3):
        db.add(Drawer(wing="demo", room="public", content=f"record {i}"))
    plan = [RECALL, dict(GET, take=3)]
    largest = run(db, *plan)
    assert len(largest["results"]) == 3
    small = run(db, *plan, budget_chars=2400)
    assert small["status"] == "partial"
    assert len(small["results"]) + len(small["omitted"]) == 3
    assert "other" not in str(run(db, BRIEF))
    assert run(db, dict(BRIEF, args={"resume": True}))["results"][0]["value"]["status"] == "none"


def test_no_return_after_grant_revocation(db):
    token = issue_grant(db, scopes=[{"wing": "demo"}], capabilities=["read"])
    with (
        bind_grant(db, token) as scoped,
        patch.object(
            CairntirBackend,
            "calibration",
            side_effect=lambda **_: revoke_grant(db, token) or "value",
        ),
        pytest.raises(CairntirError),
    ):
        run(scoped, {"tool": "cairntir_calibration"})


async def test_stdio_reads_fresh_snapshots_only(tmp_cairntir_home: Path, db: DrawerStore):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            "from cairntir.mcp import server; "
            "from cairntir.memory.embeddings import HashEmbeddingProvider; "
            "server.production_embedding_provider=lambda:HashEmbeddingProvider(32); "
            "server.main()",
            "--code-mode",
        ],
        env={
            "CAIRNTIR_HOME": str(tmp_cairntir_home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        },
    )
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=45)) as client,
    ):
        handshake = await client.initialize()
        assert "Nothing is saved" in handshake.instructions
        assert [t.name for t in (await client.list_tools()).tools] == [SEARCH, EXECUTE]
        for i in range(2):
            saved = db.add(Drawer(wing="demo", room="public", content=f"record {i}"))
            before = (tmp_cairntir_home / "cairntir.db").read_bytes()
            receipt = await client.call_tool(
                EXECUTE, {"wing": "demo", "steps": [RECALL, dict(GET, take=2)]}
            )
            assert not receipt.isError, receipt
            assert isinstance(receipt.content[0], types.TextContent)
            rows = json.loads(receipt.content[0].text)["results"]
            assert len(rows) == i + 1 and saved.id in {row["value"]["id"] for row in rows}
            assert (tmp_cairntir_home / "cairntir.db").read_bytes() == before
            assert db._conn.execute("SELECT SUM(access_count) FROM drawers").fetchone()[0] == 0
    assert not (tmp_cairntir_home / "mcp.log").exists()
