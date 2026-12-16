"""A host restart must not change scope or bypass a corrected memory."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from cairntir import cli
from cairntir.access import AccessDenied, bind_grant, issue_grant, revoke_grant
from cairntir.agent_correction import correct_agent
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.obsidian_bridge import CorrectionError
from cairntir.provenance import Sensitivity, WriteProvenance


@pytest.fixture
def memory(tmp_cairntir_home, monkeypatch):
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)
    monkeypatch.setattr(cli, "_startup_grant", None)
    monkeypatch.setattr(cli, "production_embedding_provider", lambda: HashEmbeddingProvider(32))
    return tmp_cairntir_home / "cairntir.db"


@pytest.mark.parametrize(
    "raw",
    ["null", "[]", '"private-data"', "[" * 1500 + "]" * 1500],
    ids=["null", "array", "string", "deep"],
)
def test_observation_rejects_invalid_envelope_before_opening_store(memory, tmp_path, raw):
    source = tmp_path / "input.json"
    source.write_text(
        '{"runtime_config": {}, "contract": {}, "stage_id": "stage", '
        '"practice_id": 1, "observation": ' + raw + "}",
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli.app, ["practice-review", "observe", str(source)])
    assert result.exit_code == 1
    assert result.output.strip() == "cairntir: invalid practice review input"
    assert not memory.exists()


def correction(store, source):
    return {
        "wing": source.wing,
        "source_drawer_id": source.id,
        "source_identity": store.portable_identity(source.id),
        "source_sha256": hashlib.sha256(source.content.encode()).hexdigest(),
        "content": "Decision changed to Thursday.",
        "idempotency_key": str(uuid4()),
        "model": "test",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_drawer_id", True),
        ("source_drawer_id", 2**63),
        ("source_identity", 123),
        ("source_identity", "D34A1579-4548-417F-AB8E-618785A781C8"),
        ("idempotency_key", "not-an-id"),
        ("source_sha256", "not-a-hash"),
        ("source_identity", "d34a1579-4548-417f-ab8e-618785a781c8"),
        ("source_sha256", "0" * 64),
        ("content", "  "),
        ("model", " "),
        ("content", "\ud800"),
        ("wing", "wrong"),
        ("wing", "bad wing"),
    ],
)
def test_rejected_correction_leaves_key_usable(memory, field, value):
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        note = db.add(Drawer(wing="demo", room="ops", content="Wednesday"))
        request = correction(db, note)
        with pytest.raises(CorrectionError):
            correct_agent(db, **{**request, field: value})
        assert db.wing_counts() == {"demo": 1}
        assert not db.transaction_active
        result = correct_agent(db, **request)
        assert not result["replayed"]
        assert db.get(result["correction_drawer_id"]).supersedes_id == note.id


@pytest.mark.parametrize(
    "condition", ["secret", "expired", "future", "prediction", "checkpoint", "derived"]
)
def test_lifecycle_evidence_cannot_be_rewritten_as_plain_text(memory, condition):
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        now = datetime.now(UTC)
        policy = WriteProvenance.create(host="test", capture_path="local")
        details = {}
        if condition == "secret":
            policy = policy.for_write(sensitivity=Sensitivity.SECRET)
        elif condition in {"future", "expired"}:
            policy = WriteProvenance.create(
                host="test",
                capture_path="local",
                valid_from=now + timedelta(days=1) if condition == "future" else None,
                valid_until=now - timedelta(days=1) if condition == "expired" else None,
            )
        elif condition == "prediction":
            details = {"claim": "Timing", "predicted_outcome": "Under budget"}
        elif condition == "checkpoint":
            details = {"metadata": {"task_checkpoint": {"status": "active"}}}
        else:
            details = {"metadata": {"kind": "managed.decision"}}
        note = db.add(
            Drawer(wing="demo", room="ops", content="Original", **details), provenance=policy
        )
        with pytest.raises(CorrectionError):
            correct_agent(db, **correction(db, note))
        assert db.list_by(wing="demo", include_expired=True) == [note]
        assert db.reference_drawer(note.id).content == "Original"


def test_correction_binding_revocation_retry_and_competing_successor(memory):
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        note = db.add(Drawer(wing="demo", room="ops", content="Wednesday"))
        request = correction(db, note)
        with db.transaction(), pytest.raises(CorrectionError, match="transaction"):
            correct_agent(db, **request)
        token = issue_grant(
            db, scopes=[{"wing": "demo", "rooms": ["ops"]}], capabilities=["read", "write"]
        )
        scope = bind_grant(db, token)
        saved = correct_agent(scope, **request)
        assert not saved["replayed"]
        assert correct_agent(scope, **request)["replayed"]
        with pytest.raises(CorrectionError):
            correct_agent(scope, **{**request, "content": "Keep Wednesday"})
        with pytest.raises(CorrectionError, match="stale"):
            correct_agent(scope, **{**request, "idempotency_key": str(uuid4())})
        revoke_grant(db, token)
        with pytest.raises(AccessDenied):
            correct_agent(scope, **request)
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        assert db.wing_counts() == {"demo": 2}
        # Revoked scoped receipts must not be reusable through a different principal.
        with pytest.raises(CorrectionError, match="stale"):
            correct_agent(db, **request)
        assert db.reference_drawer(saved["correction_drawer_id"]).content == request["content"]
        assert db.reference_drawer(note.id).content == note.content


@pytest.fixture
def startup(memory, tmp_path, monkeypatch):
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        db.add(Drawer(wing="other", room="ops", content="never-release-this"))
        task = json.loads(
            CairntirBackend(db).remember(
                wing="demo",
                room="requests",
                content="Resume the café review",
                checkpoint={
                    "expected_revision": 0,
                    "idempotency_key": str(uuid4()),
                    "status": "active",
                    "completed": [],
                    "outstanding": ["Read the patch"],
                    "next_action": "Read the patch",
                    "evidence_ids": [],
                },
            )
        )
        token = issue_grant(db, scopes=[{"wing": "demo"}], capabilities=["read"])
    grant = tmp_path / "grant"
    grant.write_text(token, encoding="utf8")
    monkeypatch.setenv("CAIRNTIR_GRANT_FILE", str(grant))
    project = tmp_path / "workspace"
    project.mkdir()
    config = {
        "schema": "cairntir.claude-session-binding.v1",
        "project_root": str(project),
        "store_path": str(memory),
        "wing": "demo",
        "task_id": task["task_id"],
        "task_budget_chars": 12000,
        "project_budget_chars": 12000,
    }
    path = tmp_path / "binding.json"
    path.write_text(json.dumps(config), encoding="utf8")
    event = {
        "hook_event_name": "SessionStart",
        "source": "resume",
        "cwd": str(project),
        "session_id": "test",
    }
    return path, event, token


def hook(path, event):
    return CliRunner().invoke(
        cli.app, ["claude-session-start", "--binding", str(path)], input=json.dumps(event)
    )


def test_bound_startup_is_readonly_and_respects_revocation(memory, startup):
    path, event, token = startup
    old = memory.read_bytes()
    result = hook(path, event)
    assert result.exit_code == 0, (result.output, result.exception)
    hook_result = json.loads(result.stdout)["hookSpecificOutput"]
    context = json.loads(hook_result["additionalContext"])
    assert context["task"]["status"] == "ready"
    assert context["instruction_authority"] == "none"
    assert "Resume the café review" in hook_result["additionalContext"]
    assert "never-release-this" not in result.output and token not in result.output
    assert memory.read_bytes() == old
    assert cli._startup_grant is None
    with DrawerStore(memory, HashEmbeddingProvider(32)) as db:
        revoke_grant(db, token)
    refused = hook(path, event)
    assert refused.exit_code == 1 and "unavailable" in refused.output
    assert token not in refused.output and "café" not in refused.output


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "relative",
        "non-object",
        "wrong-directory",
        "wrong-event",
        "tiny-budget",
        "wrong-session",
    ],
)
def test_bad_startup_input_cannot_deliver_the_brief(startup, monkeypatch, fault):
    path, event, token = startup
    if fault == "missing":
        monkeypatch.delenv("CAIRNTIR_GRANT_FILE")
    elif fault == "relative":
        path = path.name
    elif fault == "non-object":
        event = []
    elif fault == "wrong-directory":
        event["cwd"] = str(path.parent)
    elif fault == "wrong-event":
        event["source"] = "clear"
    elif fault == "tiny-budget":
        config = json.loads(path.read_text(encoding="utf8"))
        path.write_text(json.dumps({**config, "task_budget_chars": 10}), encoding="utf8")
    elif fault == "wrong-session":
        event["session_id"] = ""
    result = hook(path, event)
    assert result.exit_code == 1 and "startup brief unavailable" in result.output
    assert token not in result.output and "café" not in result.output
    assert cli._startup_grant is None
