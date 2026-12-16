"""Personal NotebookLM reconciliation with synthetic snapshots and a simulated browser."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import pytest
from tests.unit import test_study_delivery as delivery

from cairntir import personal_sync
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.study import StudyExportError

case = delivery.case


class Browser:
    """Check the write-ahead record independently at the instant of each mutation."""

    def __init__(self, case):
        self.notebook_id = str(uuid4())
        self.output = case.output
        self.rows = {}
        self.events = []
        self.version = delivery.export(case)["generation"]
        self.source_path = case.owner._path
        self.open_store = lambda: nullcontext(case.owner)

    @property
    def ledger(self):
        return self.output.with_name(f".{self.output.name}.personal-{self.notebook_id}.json")

    def sync(self, **kwargs):
        options = {
            "notebook_id": self.notebook_id,
            "expected_generation": self.version,
            "browser": self,
            "open_store": self.open_store,
        }
        return personal_sync.sync_personal(self.output, **{**options, **kwargs})

    def inventory(self):
        return [
            {"id": row[0], "title": name, "revision": hashlib.sha256(row[1]).hexdigest()}
            for name, row in self.rows.items()
        ]

    def upload(self, name, data, token):
        receipt = json.loads(self.ledger.read_bytes())
        assert receipt["notebook_id"] == self.notebook_id
        assert receipt["sources"][name] == {
            "state": "uploading",
            "revision": hashlib.sha256(data).hexdigest(),
            "generation": self.version,
            "id": token,
        }
        assert name not in self.rows, "attempted duplicate upload"
        self.rows[name] = (token, data)
        self.events.append(("add", name))
        return token

    def remove(self, source_id, name):
        record = json.loads(self.ledger.read_bytes())["sources"][name]
        assert record["state"] == "retiring"
        assert record["id"] == source_id == self.rows[name][0]
        assert len(self.rows) > 4, "removed a source before all replacements were ready"
        del self.rows[name]
        self.events.append(("remove", name))


@pytest.fixture
def browser(case):
    return Browser(case)


def test_exact_source_bytes_idempotent_rerun_then_checked_replacements(case, browser):
    check = browser.sync(verify_only=True)
    assert check["status"] == "changes_needed" and check["missing"] == 4
    assert check["receipt"] is None and not browser.events and not browser.ledger.exists()
    first = browser.sync()
    assert first["status"] == "matched" and first["basis"] == "personal_browser_inventory"
    assert first["created"] == 4 and first["kept"] == first["retired"] == 0
    assert Path(first["receipt"]) == browser.ledger
    receipt = browser.ledger.read_bytes()
    assert b"MARKER-" not in receipt
    expected = delivery.current_bytes(case)
    for name, (_, body) in browser.rows.items():
        assert body == expected[name.split("-")[0]]
    before = browser.rows.copy()
    browser.events.clear()
    assert browser.sync()["kept"] == 4
    assert not browser.events and browser.ledger.read_bytes() == receipt

    delivery.supersede(case, "rules", case.selection)
    case.selection["projects"].clear()
    browser.version = delivery.export(case)["generation"]
    with pytest.raises(StudyExportError, match="generation"):
        browser.sync(expected_generation=first["generation"])
    preview = browser.sync(verify_only=True)
    assert preview["missing"] == preview["obsolete"] == preview["kept"] == 2
    assert not browser.events
    changed = browser.sync()
    assert changed["created"] == changed["kept"] == changed["retired"] == 2
    assert [e[0] for e in browser.events] == ["add", "add", "remove", "remove"]
    assert len(browser.rows) == 4
    for title, values in browser.rows.items():
        assert values[1] == delivery.current_bytes(case)[title.split("-")[0]]
        if title in before:
            assert before[title] == values


def test_retry_after_interrupted_upload_preserves_acknowledged_ids(browser, monkeypatch):
    original = browser.upload

    def fail_second(name, data, token):
        identity = original(name, data, token)
        if len(browser.events) == 2:
            raise StudyExportError("incomplete browser operation")
        return identity

    with monkeypatch.context() as patch:
        patch.setattr(browser, "upload", fail_second)
        with pytest.raises(StudyExportError, match="incomplete browser"):
            browser.sync()
    assert len(browser.rows) == 2
    confirmed = browser.rows.copy()
    assert browser.sync()["created"] == 2
    assert len(browser.events) == 4 and confirmed.items() <= browser.rows.items()


def test_lost_upload_ack_requires_same_token_and_digest_without_repost(browser, monkeypatch):
    original = browser.upload

    def lose_ack(name, data, token):
        original(name, data, token)
        return ""

    with monkeypatch.context() as patch:
        patch.setattr(browser, "upload", lose_ack)
        with pytest.raises(StudyExportError, match="unique upload ID"):
            browser.sync()
    name, (token, body) = browser.rows.popitem()
    before = browser.ledger.read_bytes()
    with pytest.raises(StudyExportError, match="pending"):
        browser.sync()
    browser.rows[name] = (uuid4().hex, body)
    with pytest.raises(StudyExportError, match="identity"):
        browser.sync()
    browser.rows[name] = (token, body + b"replacement")
    with pytest.raises(StudyExportError, match="revision"):
        browser.sync()
    browser.rows[name] = (token, body)
    assert browser.sync(verify_only=True)["kept"] == 1
    assert browser.ledger.read_bytes() == before
    assert len(browser.events) == 1
    assert browser.sync()["created"] == 3
    assert browser.sync(verify_only=True)["status"] == "matched"


def test_retry_after_remove_uncertainty_observes_actual_result(case, browser, monkeypatch):
    browser.sync()
    delivery.supersede(case, "rules", case.selection)
    browser.version = delivery.export(case)["generation"]
    browser.events.clear()
    original = browser.remove

    def lost_ack(source_id, name):
        original(source_id, name)
        raise StudyExportError("lost removal confirmation")

    with monkeypatch.context() as patch:
        patch.setattr(browser, "remove", lambda *_: None)
        with pytest.raises(StudyExportError, match="still present"):
            browser.sync()
        patch.setattr(browser, "remove", lost_ack)
        with pytest.raises(StudyExportError, match="lost removal confirmation"):
            browser.sync()
    assert browser.sync()["kept"] == 4
    assert [e[0] for e in browser.events] == ["add", "remove"]


def test_ambiguous_or_partial_inventory_never_produces_a_mutation(browser, monkeypatch):
    with pytest.raises(StudyExportError, match="UUID"):
        browser.sync(notebook_id="../other")
    browser.sync()
    rows = browser.inventory()
    browser.events.clear()
    for invalid in (
        None,
        {},
        [],
        rows[:-1],
        [*rows, rows[0]],
        [{"title": "no ID"}],
        [*rows, {**rows[0], "id": uuid4().hex, "title": "User's personal note"}],
        [{**rows[0], "id": uuid4().hex}, *rows[1:]],
        [{**rows[0], "unexpected": True}, *rows[1:]],
    ):
        monkeypatch.setattr(browser, "inventory", lambda invalid=invalid: invalid)
        with pytest.raises(StudyExportError):
            browser.sync()
    assert not browser.events


def test_same_export_can_bind_to_a_new_notebook_without_sharing_ownership(case, browser):
    browser.sync()
    previous = browser.ledger.read_bytes()
    other = Browser(case)
    other.rows = browser.rows.copy()
    with pytest.raises(StudyExportError, match="unowned"):
        other.sync()
    assert not other.events
    other.rows.clear()
    assert other.sync()["created"] == 4
    assert browser.ledger.read_bytes() == previous
    other.ledger.write_bytes(previous)
    with pytest.raises(StudyExportError, match="receipt does not match"):
        other.sync()
    ledger = json.loads(previous)
    first = next(iter(ledger["sources"].values()))
    first["revision"] = "invalid"
    delivery.write_json(browser.ledger, ledger)
    with pytest.raises(StudyExportError, match="invalid personal notebook source receipt"):
        browser.sync()


def test_forged_revision_or_broken_journal_never_authorizes_removal(case, browser):
    browser.sync()
    browser.events.clear()
    ledger = json.loads(browser.ledger.read_bytes())
    old = next(item for name, item in ledger["sources"].items() if name.startswith("patterns-"))
    delivery.supersede(case, "patterns", case.selection)
    browser.version = delivery.export(case)["generation"]
    # A forged digest still matches the 12-character title, but not its original generation.
    old["revision"] = old["revision"][:12] + "0" * 52
    delivery.write_json(browser.ledger, ledger)
    with pytest.raises(StudyExportError, match="archived study generation"):
        browser.sync()
    browser.ledger.write_bytes(b"{")
    with pytest.raises(StudyExportError, match="invalid personal notebook receipt"):
        browser.sync()
    assert not browser.events


def test_file_edited_during_inventory_cannot_be_sent(browser, monkeypatch):
    def tamper():
        path = browser.output / "generations" / browser.version / "patterns.md"
        path.write_bytes(b"not part of the selected export")
        return []

    monkeypatch.setattr(browser, "inventory", tamper)
    with pytest.raises(StudyExportError, match="changed before personal upload"):
        browser.sync()
    assert not browser.events and not browser.ledger.exists()


def test_correction_after_upload_blocks_retiring_earlier_good_copy(case, browser, monkeypatch):
    browser.sync()
    original = browser.rows.copy()
    browser.events.clear()
    delivery.supersede(case, "rules", case.selection)
    browser.version = delivery.export(case)["generation"]
    upload = browser.upload

    def correct_again(name, data, token):
        result = upload(name, data, token)
        delivery.supersede(case, "rules", case.selection)
        return result

    monkeypatch.setattr(browser, "upload", correct_again)
    with pytest.raises(StudyExportError, match="not current"):
        browser.sync()
    assert original.items() <= browser.rows.items()
    assert [event for event, _ in browser.events] == ["add"]


def test_fresh_read_only_snapshots_detect_correction_during_remote_upload(
    case, browser, monkeypatch
):
    opened = []

    def fresh():
        opened.append(True)
        return DrawerStore(browser.source_path, HashEmbeddingProvider(32), read_only=True)

    original = browser.upload

    def correct(name, data, token):
        source_id = original(name, data, token)
        delivery.supersede(case, "projects", case.selection)
        return source_id

    monkeypatch.setattr(browser, "upload", correct)
    with pytest.raises(StudyExportError, match="not current"):
        browser.sync(open_store=fresh)
    assert len(opened) == 2 and len(browser.events) == 1


def test_competing_sync_and_changed_export_cannot_publish_old_plan(case, browser, monkeypatch):
    original = browser.upload

    def supersede_plan(name, data, token):
        with pytest.raises(StudyExportError, match="another"):
            browser.sync()
        source_id = original(name, data, token)
        case.selection["rules"].clear()
        delivery.export(case)
        return source_id

    monkeypatch.setattr(browser, "upload", supersede_plan)
    with pytest.raises(StudyExportError, match="changed during"):
        browser.sync()
    assert len(browser.events) == 1
