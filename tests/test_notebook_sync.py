"""Synthetic personal and licensed NotebookLM workflows. No Google account or network."""

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tests.unit import test_study_delivery as delivery
from typer.testing import CliRunner

from cairntir import cli, notebook_sync, study
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.taxonomy import Drawer
from cairntir.obsidian_bridge import apply_correction
from cairntir.provenance import WriteProvenance
from cairntir.study import StudyExportError

case = delivery.case
RESOURCE = "projects/123/locations/eu/notebooks/abc-123"
COMPLETE = "SOURCE_STATUS_COMPLETE"


class Google:
    """Exercise the real HTTP request builder against an independent in-memory inventory."""

    def __init__(self):
        self.sources = {"mine": {"title": "Personal reading", "name": RESOURCE + "/sources/mine"}}
        self.bodies = {}
        self.calls = []
        self.failure = None
        self.status = COMPLETE
        self.ignore_delete = False
        self.deleted = []

    def connect(self, host, *, timeout):
        assert host == "eu-discoveryengine.googleapis.com" and timeout == 30
        return self

    def request(self, method, url, *, body, headers):
        assert headers["Authorization"] == "Bearer synthetic-test-token"
        assert headers["Content-Type"] == "application/json"
        assert url.startswith("/v1alpha/" + RESOURCE)
        action = url.removeprefix("/v1alpha/" + RESOURCE)
        self.calls.append(action)
        if self.failure == len(self.calls):
            self.reply = 503, {"error": "synthetic-test-token"}
            return
        if action == "":
            assert method == "GET" and body is None
            self.reply = (
                200,
                {"name": RESOURCE, "notebookId": "abc-123", "sources": list(self.sources.values())},
            )
        elif action == "/sources:batchCreate":
            assert method == "POST"
            (item,) = json.loads(body)["userContents"]
            text = item["textContent"]
            title = text["sourceName"]
            assert title not in self.sources, "duplicate upload"
            self.bodies[title] = text["content"]
            row = {
                "name": RESOURCE + "/sources/" + str(len(self.calls)),
                "sourceId": {"id": str(len(self.calls))},
                "title": title,
                "settings": {"status": self.status},
            }
            self.sources[title] = row
            self.reply = 200, {"sources": [row]}
        else:
            assert method == "POST" and action == "/sources:batchDelete"
            for name in json.loads(body)["names"]:
                assert name != RESOURCE + "/sources/mine"
                self.deleted.append(name)
                if not self.ignore_delete:
                    title = next(k for k, v in self.sources.items() if v["name"] == name)
                    self.sources.pop(title)
            self.reply = 200, {}

    def getresponse(self):
        code, result = self.reply
        return SimpleNamespace(status=code, read=lambda _: json.dumps(result).encode())

    def close(self):
        pass


@pytest.fixture
def google(case, monkeypatch, tmp_path):
    client = Google()
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path))
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)
    monkeypatch.setenv("CAIRNTIR_NOTEBOOKLM_TOKEN", "synthetic-test-token")
    monkeypatch.setattr(notebook_sync, "HTTPSConnection", client.connect)
    monkeypatch.setattr(delivery, "KEY", RESOURCE)
    delivery.export(case)
    return client


def _cli(case, *extra, success=True):
    result = CliRunner().invoke(
        cli.app,
        [
            "study-sync",
            "--output",
            str(case.output),
            "--destination",
            str(case.dest),
            *map(str, extra),
        ],
    )
    assert result.exit_code == (0 if success else 1), (result.output, result.exception)
    if not success:
        assert "cairntir:" in result.stderr and not result.stdout.strip()
        return result.stderr
    return json.loads(result.stdout)


def _sync(case):
    return notebook_sync.sync_notebook(
        case.output,
        case.dest,
        enterprise=RESOURCE,
        open_store=lambda: nullcontext(case.owner),
        apply=True,
    )


def test_missing_incomplete_and_ambiguous_inventories_never_trigger_upload(
    case, google, monkeypatch
):
    notebook = {"name": RESOURCE, "title": "Example", "notebookId": "abc-123"}
    source = google.sources["mine"]
    replies = [
        (200, notebook),
        (200, {**notebook, "sources": None}),
        (200, {**notebook, "sources": [], "nextPageToken": "more"}),
        (200, {**notebook, "sources": [], "notebookId": "wrong"}),
        (206, {**notebook, "sources": []}),
        (200, {**notebook, "sources": [source, source]}),
        (200, {**notebook, "sources": [{"name": source["name"]}]}),
        (200, {**notebook, "sources": [{"title": "incomplete"}]}),
        (200, {**notebook, "sources": [{**source, "sourceId": {"id": "wrong"}}]}),
        (200, json.dumps(notebook)[:-1].encode() + b', "sources":[{}], "sources":[]}'),
    ]

    for status, reply in replies:
        data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        response = SimpleNamespace(status=status, read=lambda _, data=data: data)
        monkeypatch.setattr(google, "getresponse", lambda response=response: response)
        with pytest.raises(StudyExportError):
            _sync(case)
    assert google.calls == [""] * len(replies) and not google.bodies


def test_explicit_empty_inventory_accepts_one_upload_per_source(case, google):
    google.sources.clear()
    result = _sync(case)
    assert result["notebooklm"]["status"] == "matched"
    assert len(result["notebooklm"]["created"]) == 4
    assert _sync(case)["notebooklm"]["created"] == []
    assert google.calls.count("/sources:batchCreate") == 4


def test_partial_inventory_cannot_hide_old_revision_and_lost_delete_check_resumes(case, google):
    first = _sync(case)
    old = first["plan"][0]["name"]
    source = google.sources.pop(old)
    delivery.supersede(case, "patterns", case.selection)
    delivery.export(case)
    previous = len(google.calls)
    with pytest.raises(StudyExportError, match="missing"):
        _sync(case)
    assert google.calls[previous:] == [""]
    google.sources[old] = source
    # The delete succeeds, but the final inventory request is interrupted.
    google.failure = len(google.calls) + 5
    with pytest.raises(StudyExportError, match="HTTP 503"):
        _sync(case)
    assert google.deleted == [source["name"]]
    previous = len(google.calls)
    assert _sync(case)["notebooklm"]["status"] == "matched"
    assert google.calls[previous:] == [""]
    assert "retiring" not in json.loads(Path(first["notebooklm"]["receipt"]).read_bytes())


def test_personal_replans_from_observation_and_never_assumes_previous_upload(
    case, google, tmp_path
):
    first = _cli(case)
    assert first["notebooklm"]["status"] == "UNVERIFIED"
    assert set(delivery.actions(first).values()) == {"inspect"}
    assert _cli(case) == first
    observed = [{k: row[k] for k in ("source_id", "name", "selected")} for row in first["plan"]]
    path = tmp_path / "observed.json"
    delivery.write_json(path, observed[:2])
    partial = _cli(case, "--observed", path)
    assert partial["notebooklm"]["status"] == "changes_needed"
    assert list(delivery.actions(partial).values()) == ["keep", "keep", "add", "add"]
    delivery.write_json(path, list(reversed(observed)))
    matched = _cli(case, "--observed", path)
    assert matched["notebooklm"] == study.reconcile_notebook(case.output, observed)
    delivery.supersede(case, "projects", case.selection)
    delivery.export(case)
    updated = _cli(case, "--observed", path)
    assert list(delivery.actions(updated).values()) == ["keep", "keep", "keep", "replace"]
    assert updated["plan"][-1]["remove"] == observed[-1]["name"]
    assert _cli(case, "--observed", path) == updated
    for invalid in (None, [{}, {}], observed * 2, [{**observed[0], "selected": []}]):
        delivery.write_json(path, invalid)
        _cli(case, "--observed", path, success=False)
    assert not google.calls


def test_no_implicit_upload_or_target_switch_even_with_an_access_token(case, google, monkeypatch):
    assert _cli(case, "--enterprise", RESOURCE)["notebooklm"]["status"] == "UNVERIFIED"
    _cli(case, "--apply", success=False)
    _cli(case, "--enterprise", RESOURCE + "/../attacker", success=False)
    _cli(case, "--enterprise", RESOURCE + "x", success=False)
    with pytest.raises(StudyExportError, match="outside"):
        notebook_sync.sync_notebook(case.output, case.output / "staged")
    with pytest.raises(StudyExportError, match="live store"):
        notebook_sync.sync_notebook(case.output, case.dest, enterprise=RESOURCE, apply=True)
    monkeypatch.delenv("CAIRNTIR_NOTEBOOKLM_TOKEN")
    with pytest.raises(StudyExportError, match="access token"):
        _sync(case)
    assert not google.calls


@pytest.mark.parametrize("before_retirement", [False, True])
def test_cli_checks_a_fresh_snapshot_after_network_io(case, google, monkeypatch, before_retirement):
    monkeypatch.setattr(cli, "db_path", lambda *, create: case.output.parent / "memory.db")
    monkeypatch.setattr(cli, "production_embedding_provider", lambda: HashEmbeddingProvider(32))
    if before_retirement:
        _sync(case)
        delivery.supersede(case, "patterns", case.selection)
        delivery.export(case)
    start = len(google.calls)
    previous = set(google.sources)
    response = google.getresponse

    def correct_during_request():
        if len(google.calls) - start == (3 if before_retirement else 1):
            delivery.supersede(case, "projects", case.selection)
        return response()

    monkeypatch.setattr(google, "getresponse", correct_during_request)
    error = _cli(case, "--enterprise", RESOURCE, "--apply", success=False)
    assert "not current" in error
    assert not google.deleted and previous <= google.sources.keys()
    assert google.calls[start:] == (["", "/sources:batchCreate", ""] if before_retirement else [""])


def test_transport_uses_live_evidence_and_resumes_partial_create(case, google, monkeypatch):
    def read_store(*, read_only):
        assert read_only
        return nullcontext(case.owner)

    monkeypatch.setattr(cli, "_open_store", read_store)
    google.failure = 3
    cmd = ("--enterprise", RESOURCE, "--apply")
    error = _cli(case, *cmd, success=False)
    assert "HTTP 503" in error and "synthetic-test-token" not in error
    assert len(google.bodies) == 1
    receipt = _cli(case, *cmd)["notebooklm"]
    assert receipt["basis"] == "enterprise_inventory" and receipt["status"] == "matched"
    assert len(receipt["created"]) == 3 and len(google.bodies) == 4
    assert "synthetic-test-token" not in Path(receipt["receipt"]).read_text()
    for title, content in google.bodies.items():
        assert content.encode() == (case.dest / title).read_bytes()
    google.calls.clear()
    assert _sync(case)["notebooklm"]["created"] == []
    assert google.calls == [""]
    delivery.supersede(case, "patterns", case.selection)
    with pytest.raises(StudyExportError, match="not current"):
        _sync(case)
    assert google.calls == [""]


def test_retire_only_receipted_ids_after_complete_replacement_and_check_again(case, google):
    first = _sync(case)
    old = first["plan"][0]["name"]
    old_id = google.sources[old]["name"]
    original = case.drawers["patterns"]
    result = apply_correction(
        case.owner,
        {
            "schema": "cairntir.obsidian-correction.v1",
            "request_id": str(uuid4()),
            "wing": delivery.WING,
            "source_drawer_id": original.id,
            "source_identity": case.selection["patterns"][0],
            "source_sha256": hashlib.sha256(original.content.encode()).hexdigest(),
            "content": "Verified different approach to synthetic patterns",
        },
        wing=delivery.WING,
    )
    before = google.calls.copy()
    with pytest.raises(StudyExportError, match="not current"):
        _sync(case)
    assert google.calls == before
    replacement = case.owner.portable_identity(result["correction_drawer_id"])
    case.selection["patterns"] = [replacement]
    delivery.export(case)
    google.status = "SOURCE_STATUS_PENDING"
    with pytest.raises(StudyExportError, match="incomplete"):
        _sync(case)
    assert not google.deleted and old in google.sources
    assert len(google.bodies) == 5
    new = next(k for k in google.sources if k.startswith("patterns-") and k != old)
    assert "Verified different approach" in google.bodies[new]
    assert original.content in google.bodies[new]
    google.sources[new]["settings"]["status"] = COMPLETE
    google.ignore_delete = True
    with pytest.raises(StudyExportError, match="stale"):
        _sync(case)
    google.sources[old]["settings"]["status"] = "SOURCE_STATUS_PENDING_DELETION"
    with pytest.raises(StudyExportError, match="still processing"):
        _sync(case)
    google.sources[old]["settings"]["status"] = COMPLETE
    assert google.deleted == [old_id]
    google.ignore_delete = False
    applied = _sync(case)
    assert applied["notebooklm"]["retired"] == [old]
    assert set(google.sources) == {"mine", *(r["name"] for r in applied["plan"])}
    assert len(google.bodies) == 5
    assert _sync(case)["notebooklm"]["retired"] == []


def test_selected_item_expires_after_export_and_before_sync(case, google, monkeypatch):
    expires = datetime.now(UTC) + timedelta(days=1)
    drawer = case.owner.add(
        Drawer(wing=delivery.WING, room="rules", content="Temporary policy"),
        provenance=WriteProvenance.create(host="example", capture_path="test", valid_until=expires),
    )
    case.selection["rules"] = [case.owner.portable_identity(drawer.id)]
    delivery.export(case)
    monkeypatch.setattr(study, "datetime", SimpleNamespace(now=lambda tz: expires))
    with pytest.raises(StudyExportError, match="not current"):
        _sync(case)
    assert not google.calls


def test_edited_staging_file_cannot_escape_through_verified_manifest(case, google, monkeypatch):
    response = google.getresponse

    def after_inventory():
        next(case.dest.glob("patterns-*.md")).write_bytes(b"unstaged information")
        return response()

    monkeypatch.setattr(google, "getresponse", after_inventory)
    with pytest.raises(StudyExportError, match="staged file changed"):
        _sync(case)
    assert google.calls == [""] and not google.bodies


def test_lost_or_mismatched_create_ack_never_entitles_another_send(case, google, monkeypatch):
    response = google.getresponse

    def broken_ack():
        if google.calls[-1] == "/sources:batchCreate":
            return SimpleNamespace(status=200, read=lambda _: b'{"sources":[]}')
        return response()

    monkeypatch.setattr(google, "getresponse", broken_ack)
    with pytest.raises(StudyExportError, match="creation receipt"):
        _sync(case)
    with pytest.raises(StudyExportError, match="unowned"):
        _sync(case)
    assert len(google.bodies) == 1 and not google.deleted


def test_tampering_renames_and_stale_remote_receipts_fail_closed(case, google):
    first = _sync(case)
    title = first["plan"][0]["name"]
    google.calls.clear()
    row = google.sources.pop(title)
    with pytest.raises(StudyExportError, match="missing"):
        _sync(case)
    google.sources[title] = {**row, "title": "A user's renamed source"}
    with pytest.raises(StudyExportError, match="renamed"):
        _sync(case)
    google.sources[title] = row
    google.sources["duplicate"] = {
        **row,
        "name": RESOURCE + "/sources/duplicate",
        "sourceId": {"id": "duplicate"},
    }
    with pytest.raises(StudyExportError, match="duplicate"):
        _sync(case)
    path = Path(first["notebooklm"]["receipt"])
    receipt = json.loads(path.read_bytes())
    receipt["owned"][title] = "projects/123/locations/eu/notebooks/other/sources/123"
    delivery.write_json(path, receipt)
    with pytest.raises(StudyExportError, match="mismatched"):
        _sync(case)
    assert google.calls == ["", "", ""] and not google.deleted


def test_wrong_resource_wrong_reply_and_network_errors_never_echo_body(case, google, monkeypatch):
    with pytest.raises(StudyExportError, match="invalid Enterprise"):
        notebook_sync._request("https://example.com")
    monkeypatch.setattr(
        google, "getresponse", lambda: SimpleNamespace(status=200, read=lambda _: b"[]")
    )
    with pytest.raises(StudyExportError, match="invalid Enterprise"):
        _sync(case)

    def fail():
        raise OSError("synthetic-test-token")

    monkeypatch.setattr(google, "getresponse", fail)
    with pytest.raises(StudyExportError, match="request or response") as error:
        _sync(case)
    assert "synthetic-test-token" not in str(error.value)
