"""Learning should be available in normal workflows without reviving stale advice."""

import json

import pytest

from cairntir.access import bind_grant, issue_grant
from cairntir.errors import MCPError
from cairntir.handoff import compose
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import Sensitivity, TrustLevel, WriteProvenance

RECEIPT = WriteProvenance.create(host="test", capture_path="mcp", trust=TrustLevel.AGENT_GENERATED)


@pytest.fixture
def db(tmp_path):
    with DrawerStore(tmp_path / "demo.db", HashEmbeddingProvider(16), provenance=RECEIPT) as store:
        yield store


def test_next_prediction_gets_the_score_without_a_scan_or_a_write(db):
    b = CairntirBackend(db)
    for i in range(4):
        b.remember(
            wing="demo",
            room="cache",
            content=f"run {i}",
            claim="cache is fast",
            predicted_outcome="under 60s",
        )
        if i < 3:
            b.settle(drawer_id=i * 2 + 1, observed_outcome="timed", held=i < 2)
    row = json.loads(b.get(drawer_id=7))
    assert row["prediction_state"] == "open"
    assert row["prior_outcomes"] == {"held": 2, "failed": 1, "recent_observation_ids": [2, 4, 6]}
    assert "prior_outcomes" in b.recall(wing="demo", query="run 3")
    assert "prior_outcomes" in b.handoff(wing="demo")
    assert db.wing_counts() == {"demo": 7}
    db.add(Drawer(wing="demo", room="correction", content="timer was wrong", supersedes_id=6))
    assert "prior_outcomes" not in json.loads(b.get(drawer_id=7))


def test_settle_scan_brief_withdraw(db):
    b = CairntirBackend(db)
    for i in range(3):
        b.remember(
            wing="demo",
            room="cache",
            content=f"run {i}",
            claim="cache is fast",
            predicted_outcome="under 60s",
        )
        b.settle(drawer_id=i * 2 + 1, observed_outcome="35s", held=True)
    assert db.wing_counts() == {"demo": 6}
    assert "Repeated claim held" in b.discover_scan(wing="demo")
    assert "No new" in b.discover_scan(wing="demo")
    assert b.handoff(wing="demo").count("Repeated claim held") == 1
    assert "Repeated claim held" in b.session_start(wing="demo")
    assert "Repeated claim held" not in b.session_start(wing="demo", budget_chars=12)
    tiny = compose(db, wing="demo", budget_chars=12)
    assert tiny.used_chars <= 12
    assert 7 in [row.drawer_id for s in tiny.sections for row in s.omitted]
    b.transition_discovery(drawer_id=7, state="rejected", note="Biased sample")
    assert "Repeated claim held" not in b.handoff(wing="demo")
    assert "Repeated claim held" not in b.session_start(wing="demo", query="Repeated claim held")
    context = json.loads(b.handoff(wing="demo", task="Repeated claim held"))
    assert not any("Repeated claim held" in row["content"] for row in context["evidence"])
    assert "Repeated claim held" in json.loads(b.get(drawer_id=7))["content"]
    assert db.wing_counts() == {"demo": 8}


def test_cannot_republish_a_partially_visible_discovery(db):
    b = CairntirBackend(db)
    b.remember(wing="demo", room="build", content="Build durations")
    b.discover(
        wing="demo",
        title="Withdrawn advice",
        summary="Details",
        novelty="user",
        evidence_ids=[1],
        state="candidate",
    )
    b.transition_discovery(drawer_id=2, state="rejected", note="Retracted")
    grant = issue_grant(db, scopes=[{"wing": "demo", "drawer_ids": [1, 2]}], capabilities=["read"])
    limited = CairntirBackend(bind_grant(db, grant))
    brief = limited.handoff(wing="demo")
    assert "Build durations" in brief
    assert "Withdrawn advice" not in brief
    assert "Withdrawn advice" not in limited.handoff(wing="demo", task="advice")


def test_correction_of_a_source_withholds_its_lesson_even_when_correction_is_private(db):
    b = CairntirBackend(db)
    b.remember(wing="demo", room="build", content="Initial timing observation")
    b.discover(
        wing="demo",
        title="Prefer the fast path",
        summary="The trial finished early",
        novelty="user",
        evidence_ids=[1],
        state="candidate",
    )
    token = issue_grant(
        db,
        scopes=[{"wing": "demo", "rooms": ["build", "discoveries"]}],
        capabilities=["read"],
    )
    reader = CairntirBackend(bind_grant(db, token))
    assert "Prefer the fast path" in reader.handoff(wing="demo")
    db.add(Drawer(wing="demo", room="private", content="Private timer error", supersedes_id=1))
    assert "Prefer the fast path" not in b.handoff(wing="demo")
    rendered = reader.handoff(wing="demo")
    assert "Prefer the fast path" not in rendered
    assert "Private timer error" not in rendered
    assert "Prefer the fast path" in json.loads(b.get(drawer_id=2))["content"]


def test_comparison_requires_both_stages_and_no_unreviewed_followup(db):
    b = CairntirBackend(db)
    db.add(Drawer(wing="demo", room="quiz", content="First score 100%"))
    db.add(Drawer(wing="demo", room="quiz", content="Later score 80%", supersedes_id=1))
    b.discover(
        wing="demo",
        title="Retention fell by twenty points",
        summary="Compare the two reviewed answers",
        novelty="user",
        evidence_ids=[1, 2],
        state="candidate",
    )
    token = issue_grant(
        db,
        scopes=[{"wing": "demo", "rooms": ["quiz", "discoveries"]}],
        capabilities=["read"],
    )
    reader = CairntirBackend(bind_grant(db, token))
    for backend in (b, reader):
        assert "Retention fell" in backend.handoff(wing="demo")
        assert "Retention fell" in backend.session_start(wing="demo")
    db.add(Drawer(wing="demo", room="private", content="Regraded score", supersedes_id=2))
    for backend in (b, reader):
        assert "Retention fell" not in backend.handoff(wing="demo")
        assert "Retention fell" not in backend.session_start(wing="demo")
    assert "Regraded score" not in reader.handoff(wing="demo")


def test_malformed_discovery_does_not_disable_ordinary_brief(db):
    b = CairntirBackend(db)
    b.remember(wing="demo", room="build", content="Independent fact")
    b.remember(
        wing="demo",
        room="discoveries",
        content="Malformed entry",
        metadata={"kind": "cairntir.discovery"},
    )
    for view in (b.handoff(wing="demo"), b.session_start(wing="demo", query="entry")):
        assert "Malformed entry" not in view
        assert "Discoveries withheld" in view
    assert "Independent fact" in b.handoff(wing="demo")


def test_settlement_does_not_republish_a_secret(db):
    db.add(
        Drawer(
            wing="demo",
            room="build",
            content="source",
            claim="sensitive marker",
            predicted_outcome="green",
        ),
        provenance=RECEIPT.for_write(sensitivity=Sensitivity.SECRET),
    )
    b = CairntirBackend(db)
    with pytest.raises(MCPError, match="withheld"):
        b.settle(drawer_id=1, observed_outcome="complete", held=True)
    assert db.wing_counts() == {"demo": 1}
    assert "sensitive marker" not in b.handoff(wing="demo")
