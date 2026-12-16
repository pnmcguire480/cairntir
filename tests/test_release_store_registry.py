"""Damaged committed records must not look like missing tasks or resolved questions."""

from __future__ import annotations

import json
import sqlite3
import sys
from uuid import uuid4

import pytest

from cairntir.errors import MemoryStoreError
from cairntir.managed import ManagedRuntime, ManagedRuntimeError
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.procedures import ProcedureBook, ProcedureError, ProcedureSpec
from cairntir.questions import QuestionError, list_questions, open_question
from cairntir.tasks import TaskBook


@pytest.fixture
def store(tmp_path):
    with DrawerStore(tmp_path / "release.db", HashEmbeddingProvider(dimension=32)) as database:
        yield database


def _capture(store, tmp_path):
    runtime = ManagedRuntime(
        store,
        config={
            "schema": "cairntir.managed-config.v1",
            "wing": "release",
            "room": "requests",
            "project_root": str(tmp_path),
            "brief_budget_chars": 8192,
            "profiles": {
                "check": {
                    "argv": [sys.executable, "--version"],
                    "cwd": str(tmp_path),
                    "timeout_seconds": 5,
                    "output_limit_bytes": 512,
                }
            },
        },
    )
    session = str(uuid4())
    runtime.start(session)
    runtime.capture(
        {
            "schema": "cairntir.managed-event.v1",
            "event_id": str(uuid4()),
            "session_id": session,
            "sequence": 1,
            "task_id": None,
            "expected_revision": 0,
            "content": "Keep this request active.",
        }
    )
    assert runtime.brief()["status"] == "ready"
    return runtime


def _question(store):
    opened = open_question(
        store,
        {
            "schema": "cairntir.question-open.v1",
            "request_id": str(uuid4()),
            "wing": "release",
            "room": "requests",
            "owner": None,
            "content": "Which sources need review?",
            "evidence": [],
        },
        wing="release",
    )
    assert list_questions(store, wing="elsewhere")["questions"] == []
    return opened["question_drawer_id"]


@pytest.mark.parametrize("registry", ["task", "managed", "question"])
@pytest.mark.parametrize("damage", ["malformed", "rebound"])
def test_damaged_receipts_cannot_report_a_clean_register(store, tmp_path, registry, damage):
    runtime = None
    if registry == "question":
        _question(store)
        operation = "cairntir.question-open.v1"
    else:
        runtime = _capture(store, tmp_path)
        operation = "managed.event.v1" if registry == "managed" else "task.checkpoint.v1"
    (raw,) = store._conn.execute(
        "SELECT result FROM workflow_runs WHERE operation=? AND state='committed'", (operation,)
    ).fetchone()
    record = json.loads(raw)
    if registry == "question":
        record["_question"]["content"] = "Rebound question."
    elif registry == "managed":
        record["_managed"]["request"]["room"] = "elsewhere"
    else:
        record["_task"]["evidence_ids"] = [True]
    with store.transaction():
        store._conn.execute(
            "UPDATE workflow_runs SET result=? WHERE operation=?",
            ("{" if damage == "malformed" else json.dumps(record), operation),
        )
    before = store._conn.total_changes
    reason = f"invalid committed {registry} registry record"
    if registry == "question":
        with pytest.raises(QuestionError, match=reason):
            list_questions(store, wing="release")
    elif registry == "managed":
        assert runtime is not None
        with pytest.raises(ManagedRuntimeError, match=reason):
            runtime.brief()
    else:
        with pytest.raises(MemoryStoreError, match=reason):
            TaskBook(store).resume("release")
    assert store._conn.total_changes == before
    assert not store.transaction_active
    with store.transaction():
        store._conn.execute("UPDATE workflow_runs SET result=? WHERE operation=?", (raw, operation))
    if registry == "question":
        assert list_questions(store, wing="release")["questions"][0]["status"] == "open"
    else:
        assert runtime is not None
        assert runtime.brief()["status"] == "ready"


def test_denied_registry_reads_surface_failure_and_recover_without_replay(store, tmp_path):
    runtime = _capture(store, tmp_path)
    question_id = _question(store)
    before = store._conn.total_changes

    def deny(op, table, field, *_):
        if op == sqlite3.SQLITE_READ and table == "workflow_runs" and field == "request_hash":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(deny)
    with pytest.raises(QuestionError, match="question registry read failed"):
        list_questions(store, wing="release")
    with pytest.raises(ManagedRuntimeError, match="managed registry read failed"):
        runtime.brief()
    store._conn.set_authorizer(None)
    assert store._conn.total_changes == before
    assert runtime.brief()["status"] == "ready"
    assert list_questions(store, wing="release")["questions"][0]["drawer_id"] == question_id


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_partial_practice_history_cannot_be_presented_as_an_empty_result(store, damage):
    item = store.add(Drawer(wing="release", room="practice-reviews", content="Original review."))
    book = ProcedureBook(store, {})
    assert book.list(wing="release") == []
    with store.transaction():
        if damage == "missing":
            store._conn.execute("DELETE FROM portable_records WHERE drawer_id=?", (item.id,))
        else:
            store._conn.execute(
                "UPDATE portable_records SET record='{' WHERE drawer_id=?", (item.id,)
            )
    before = store._conn.total_changes
    assert book.list(wing="unrelated") == []
    with pytest.raises(ProcedureError, match="history inventory is incomplete"):
        book.list(wing="release")
    assert store._conn.total_changes == before
    assert store.reference_drawer(item.id).content == item.content


def test_failed_procedure_registration_cannot_leave_a_drawer_without_origin(store):
    evidence = store.add(Drawer(wing="release", room="records", content="Recovery log."))
    book = ProcedureBook(store, {})
    spec = ProcedureSpec(
        title="Inspect restore",
        prerequisites=("Copy the backup.",),
        applicability="Restore rehearsal",
        steps=("Verify integrity.",),
        expected_outcome="Verified",
        rollback=("Discard the copy.",),
        evidence_ids=(evidence.id,),
    )
    store._conn.execute(
        "CREATE TEMP TRIGGER reject_candidate BEFORE INSERT ON procedure_records "
        "BEGIN SELECT RAISE(ABORT, 'registration blocked'); END"
    )
    with pytest.raises(MemoryStoreError, match="procedure registration failed"):
        book.propose(wing="release", spec=spec)
    assert not store.list_by(room="discoveries")
    assert store.embedding_status().verified
    assert store.embedding_status().drawer_count == 1
    store._conn.execute("DROP TRIGGER reject_candidate")
    proposal = book.propose(wing="release", spec=spec)
    store._conn.set_authorizer(
        lambda op, table, *_: (
            sqlite3.SQLITE_DENY
            if op == sqlite3.SQLITE_READ and table == "procedure_records"
            else sqlite3.SQLITE_OK
        )
    )
    with pytest.raises(MemoryStoreError, match="procedure registry scan failed"):
        book.list(wing="release", active_only=False)
    store._conn.set_authorizer(None)
    assert book.list(wing="release", active_only=False) == [proposal]
