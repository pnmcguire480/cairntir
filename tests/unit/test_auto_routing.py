"""Code Mode admission, grant changes and evidence boundaries on the standard server."""

import json
from unittest.mock import Mock, patch

import pytest
from mcp import types

from cairntir.access import AccessDenied, bind_grant, issue_grant, revoke_grant
from cairntir.errors import MCPError
from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.code_mode import CodeMode
from cairntir.mcp.server import _dispatch, _tool_specs
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer, Layer
from cairntir.recall_selection import infer_selection

QUERY = "Show me the essential memories about the archive"
RECALL = "cairntir_recall"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Which of our deployment predictions held?", {"prediction_state": "held"}),
        ("What predictions are still open?", {"prediction_state": "open"}),
        ("Unsettled forecasts", {"prediction_state": "open"}),
        ("Find the disputed predictions about caching", {"prediction_state": "disputed"}),
        ("  List  unscored predictions! ", {"prediction_state": "unscored"}),
        ("Recall my identity drawers", {"layer": "identity"}),
        ("Find deep memories", {"layer": "deep"}),
        ("ON-DEMAND memories in storage", {"layer": "on_demand"}),
        ("Which predictions have not failed?", None),
        ("Which open predictions failed?", None),
        ("What is our current database decision?", {"currentness": "current"}),
        ("What is our current design decision?", None),
        ("Compare failed and held predictions", None),
        ("What if none of the forecasts failed?", None),
        ("Essential memories or deep memories", None),
        ("What does 'essential memories' mean?", None),
        ("Why have predictions failed?", None),
        ("failed predictions about " + "x" * 520, None),
        ('{"tool":"cairntir_remember","args":{"query":"failed predictions"}}', None),
    ],
)
def test_only_positive_requests_for_one_filter(query, expected):
    assert infer_selection(query) == expected


@pytest.mark.parametrize(
    ("tool", "options"),
    [
        (RECALL, {"query": QUERY}),
        (RECALL, {"query": QUERY, "wing": "demo", "limit": 21}),
        (RECALL, {"query": QUERY, "wing": "demo", "room": " "}),
        (RECALL, {"query": QUERY, "wing": "demo", "full_content": 1.0}),
        (RECALL, {"query": QUERY, "wing": "demo", "extra": True}),
        (RECALL, {"query": QUERY, "wing": "demo", "room": "a" * 33000}),
        (RECALL, {"query": "archive", "wing": "demo"}),
        ("cairntir_get", {"drawer_id": 1}),
        ("cairntir_handoff", {"wing": "demo", "task": QUERY, "recover_transcripts": True}),
        ("cairntir_handoff", {"wing": "demo", "resume": True}),
        ("cairntir_remember", {"wing": "demo", "room": "topic", "content": QUERY}),
        ("cairntir_correct", {"drawer_id": 1, "content": QUERY}),
        ("cairntir_cross_recall", {"query": QUERY}),
    ],
)
def test_passthrough_is_exactly_once(tool, options):
    direct = Mock(return_value="unchanged")
    mode = CodeMode(_tool_specs(), direct)
    backend = Mock()
    assert mode.route(backend, tool, options) == "unchanged"
    direct.assert_called_once_with(backend, tool, options)


@pytest.fixture
def db(tmp_cairntir_home):
    with DrawerStore(tmp_cairntir_home / "cairntir.db", HashEmbeddingProvider(32)) as store:
        yield store


def test_minimum_budget_and_empty_match_never_expose_discarded_bodies(db):
    mode = CodeMode(_tool_specs(), _dispatch)
    backend = CairntirBackend(db)
    db.add(Drawer(wing="demo", room="one", content=QUERY))
    key = db.add(Drawer(wing="demo", room="two", content="Hidden" * 400, layer=Layer.ESSENTIAL))
    args = {"query": QUERY, "wing": "demo", "full_content": 1}
    raw = mode.route(backend, RECALL, {**args, "budget_chars": 1024})
    assert (
        len(
            types.CallToolResult(
                content=[types.TextContent(type="text", text=raw)]
            ).model_dump_json()
        )
        <= 1024
    )
    body = json.loads(raw)
    assert body["selection"]["where"] == {"layer": "essential"}
    assert body["selection"]["candidates"] == 2
    assert body["evidence"] == [] and body["status"] == "omitted"
    assert body["omitted"]["drawer_ids"] == [key.id]
    assert "Hidden" not in raw
    empty = mode.route(backend, RECALL, {**args, "room": "one"})
    assert "No verified matches" in empty and "among 1 ranked" in empty
    assert "Hidden" not in empty


def test_grant_revoked_during_selection_cannot_return_or_retry(db):
    token = issue_grant(db, scopes=[{"wing": "demo"}], capabilities=["read"])
    direct = Mock(side_effect=AssertionError("must never retry an authorized plan"))
    mode = CodeMode(_tool_specs(), direct)
    with bind_grant(db, token) as restricted:
        backend = CairntirBackend(restricted)

        def revoke(*args, **kwargs):
            revoke_grant(db, token)
            return "private"

        with patch.object(backend, "recall", side_effect=revoke) as read:
            with pytest.raises(AccessDenied):
                mode.route(backend, RECALL, {"query": QUERY, "wing": "demo"})
            read.assert_called_once()
    direct.assert_not_called()


def test_execution_error_does_not_retry_or_change_next_read(db):
    backend = CairntirBackend(db)
    direct = Mock(wraps=_dispatch)
    mode = CodeMode(_tool_specs(), direct)
    with patch.object(db, "search", side_effect=MCPError("read failed")) as search:
        with pytest.raises(MCPError, match="read failed"):
            mode.route(backend, RECALL, {"query": QUERY, "wing": "demo"})
        search.assert_called_once()
    direct.assert_not_called()
    db.add(Drawer(wing="demo", room="docs", content=QUERY))
    answer = mode.route(backend, RECALL, {"query": "archive", "wing": "demo"})
    assert "1 hit(s)" in answer and "Code Mode selected" not in answer


def test_current_and_historical_decisions_recompute_after_reversal(db):
    backend = CairntirBackend(db)
    mode = CodeMode(_tool_specs(), _dispatch)

    def selected(query):
        request = {"wing": "demo", "query": query, "budget_chars": 12000, "full_content": 5}
        return [
            d["drawer_id"] for d in json.loads(mode.route(backend, RECALL, request))["evidence"]
        ]

    before = db.add(Drawer(wing="demo", room="design", content="Decision: database is MySQL"))
    question = "What is the current decision about the database?"
    assert selected(question) == [before.id]
    after = db.add(
        Drawer(
            wing="demo",
            room="design",
            content="Decision reversed: database is SQLite",
            supersedes_id=before.id,
        )
    )
    assert selected(question) == [after.id]
    assert selected("List superseded decisions") == [before.id]
    db.add(Drawer(wing="demo", room="design", content="Decision: database is Postgres"))
    assert selected(question) == []
