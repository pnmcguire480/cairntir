"""Public managed execution against disposable stores and an offline reporting child."""

import unittest
from copy import deepcopy
from unittest.mock import patch

import pytest
from tests.acceptance.paladin_python_unit.fixtures import PreparedFixture, canonical, digest

from cairntir.paladin_python import (
    HostNarrationAdapter,
    HumanFlowRun,
    PaladinPythonError,
    PaladinPythonRun,
)


@pytest.fixture
def project():
    case = unittest.TestCase()
    try:
        yield PreparedFixture(case)
    finally:
        case.doCleanups()


def test_malformed_actions_leave_acknowledged_stage_available(project):
    run = PaladinPythonRun(project.runtime, contract=project.contract())
    action = project.action("unit")
    before = project.state()
    with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
        for change, reason in [
            ({"extra": True}, "fields do not match"),
            ({"profile": "slot0_build"}, "configured managed action profile"),
            ({"action_id": 1}, "canonical UUIDs"),
            ({"claim": " "}, "prediction text is required"),
            ({"predicted_outcome": None}, "prediction text is required"),
            ({"event_ids": action["event_ids"] * 2}, "unique canonical captured event"),
        ]:
            with pytest.raises(PaladinPythonError, match=reason):
                run.execute("unit", action | change)
            assert project.state() == before
            assert not project.effects()
    assert run.execute("unit", action)["status"] == "PASS"
    assert project.effects() == b"unit\n"


def test_misbound_tools_and_stages_fail_before_registration(project):
    contract = project.contract()
    before = project.state()
    with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
        for path, replacement, reason in [
            (("tools", 0, "executable"), "relative", "must be absolute"),
            (("tools", 0, "sha256"), "F" * 64, "lowercase SHA256"),
            (("tools", 0, "version_evidence", "sha256"), "0" * 64, "bound in its payload"),
            (("environment", "values"), {"KEY=INVALID": "1"}, "invalid environment"),
            (("stages", 0, "requires"), ["unit"], "prerequisites must precede"),
            (("stages", 0, "command", "cwd", "root"), "home", "unknown root"),
            (("stages", 0, "command", "argv", 0), str(project.root / "other"), "no selected tool"),
            (("stages", 2, "artifacts"), [], "requires a wheel artifact"),
            (("stages", 3, "artifacts", 0, "format"), "unknown", "unknown artifact format"),
            (("stages", 3, "coverage", "source_paths"), ["src/other"], "bound sources"),
            (("stages", 3, "required_test_ids"), [["dup", "unit"]] * 2, "duplicate required test"),
            (("attempt_slots", 0, "profiles", 0, "stage_id"), "unplanned", "unknown stage"),
        ]:
            changed = deepcopy(contract)
            target = changed["plan"]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = replacement
            with pytest.raises(PaladinPythonError, match=reason):
                PaladinPythonRun(project.runtime, contract=changed)
            assert project.state() == before
    assert not project.effects()


def test_check_publication_retries_without_redispatch_and_replays_after_restart(project):
    run = PaladinPythonRun(project.runtime, contract=project.contract())
    with pytest.raises(PaladinPythonError, match="no recorded stage evidence"):
        run.publish_check_report()
    assert run.execute("unit", project.action("unit"))["status"] == "PASS"
    evidence = run.check_report()["evidence_ids"]
    assert evidence
    before = project.store.list_by(limit=None)
    with patch("cairntir.paladin_python.record_walkthrough", side_effect=OSError("offline vault")):
        pending = run.publish_check_report()
    assert pending["status"] == "PENDING" and pending["walkthrough_id"] is None
    assert "offline vault" in pending["error"] and project.store.list_by(limit=None) == before
    failed = project.store._conn.execute(
        "SELECT idempotency_key, state, result, error FROM workflow_runs "
        "WHERE operation='paladin.python.check-report.v1'"
    ).fetchall()
    assert len(failed) == 1 and tuple(failed[0])[1:] == ("failed", None, "offline vault")
    receipt = run.publish_check_report()
    assert receipt["status"] == "PUBLISHED" and not receipt["replayed"]
    assert project.store.workflow_receipt(failed[0][0]).attempt_count == 2
    body = project.store.get(receipt["walkthrough_id"]).content
    assert all(f"[source:cairntir://drawer/{key}]" in body for key in evidence)
    project.restart()
    reopened = PaladinPythonRun(project.runtime, contract=project.contract())
    before = project.state()
    with patch("subprocess.Popen", side_effect=AssertionError("unexpected replay launch")):
        assert reopened.publish_check_report() == receipt | {"replayed": True}
    assert project.state() == before
    assert project.effects() == b"unit\n"


def narration(run, response=None, binding="0" * 64):
    adapter = HostNarrationAdapter(response or {}, model_id="test-host", bundle_sha256=binding)
    return HumanFlowRun(run, adapter=adapter)


def test_narration_selects_only_committed_ranges_and_artifacts(project):
    run = PaladinPythonRun(project.runtime, contract=project.contract())
    reader = narration(run)
    span = {
        "attempt_id": project.attempt_ids[0],
        "path": "src/subject.json",
        "start_line": 1,
        "end_line": 1,
    }
    artifact = {
        "attempt_id": project.attempt_ids[0],
        "path": "unit/report.xml",
        "stage_id": "unit",
    }
    with pytest.raises(PaladinPythonError, match="committed attempt"):
        reader.prepare(source_spans=(span,))
    assert run.execute("unit", project.action("unit"))["status"] == "PASS"
    before = project.state()
    options = {"source_spans": (span,), "artifact_paths": (artifact,)}
    bundle = reader.prepare(**options)["bundle"]
    source = project.snapshots[0] / span["path"]
    report = project.outputs[0] / artifact["path"]
    assert bundle["source_spans"][0]["content"] == source.read_text(encoding="utf-8")
    assert bundle["artifacts"][0]["sha256"] == digest(report.read_bytes())
    for change, reason in [
        ({"max_input_bytes": True}, "invalid narration bounds"),
        ({"max_input_bytes": 1}, "source text exceeds"),
        ({"source_spans": ()}, "source selectors"),
        ({"source_spans": (span | {"extra": 0},)}, "invalid source span selector"),
        ({"source_spans": (span | {"start_line": 0},)}, "positive inclusive range"),
        ({"source_spans": (span | {"end_line": 2},)}, "beyond the file"),
        ({"artifact_paths": (artifact | {"extra": 0},)}, "invalid artifact selector"),
        ({"artifact_paths": (artifact | {"stage_id": "build"},)}, "stage has not executed"),
        ({"artifact_paths": (artifact | {"path": "effects.log"},)}, "not recorded stage evidence"),
        ({"max_input_bytes": len(canonical(bundle)) - 1}, "complete narration bundle exceeds"),
    ]:
        with pytest.raises(PaladinPythonError, match=reason):
            reader.prepare(**(options | change))
    report.write_bytes(report.read_bytes() + b" ")
    with pytest.raises(PaladinPythonError):
        reader.prepare(**options)
    assert project.state() == before
    assert project.effects() == b"unit\n"


def test_claims_and_prose_cannot_invent_sources(project):
    run = PaladinPythonRun(project.runtime, contract=project.contract())
    assert run.execute("unit", project.action("unit"))["status"] == "PASS"
    spans = (
        {
            "attempt_id": project.attempt_ids[0],
            "path": "src/subject.json",
            "start_line": 1,
            "end_line": 1,
        },
    )
    before = project.state()
    export = narration(run).prepare(source_spans=spans)
    anchor = next(row["id"] for row in export["bundle"]["anchors"] if row["kind"] == "source_span")
    claim = {
        "id": "subject",
        "kind": "source",
        "epistemic": "observed",
        "text": "The fixture declares the input value.",
        "subject_ref": anchor,
        "support_refs": [anchor],
    }
    response = {
        "sections": {
            "what": "The input is in the fixture [claim:subject].",
            "why": "unknown",
            "when": "unknown",
            "how": "unknown",
            "where": "unknown",
        },
        "claims": [claim],
        "glossary": "unknown",
        "danger_zones": "unknown",
    }
    options = {"source_spans": spans, "reader_level": "intermediate"}
    binding = export["bundle_sha256"]
    assert narration(run, response, binding).draft(**options)["status"] == "DRAFT"
    for change, reason in [
        ({"sections": {"what": "unknown"}}, "all five sections"),
        ({"claims": []}, "anchored claims"),
        ({"claims": [claim, claim]}, "claim ids must be distinct"),
        ({"claims": [claim | {"epistemic": "certain"}]}, "unknown claim classification"),
        ({"claims": [claim | {"text": ""}]}, "empty claim"),
        ({"glossary": " "}, "empty narration field"),
        ({"danger_zones": "See [claim:missing]."}, "unavailable claim"),
    ]:
        with pytest.raises(PaladinPythonError, match=reason):
            narration(run, response | change, binding).draft(**options)
    with pytest.raises(PaladinPythonError, match="output bound"):
        narration(run, response, binding).draft(**options, max_output_chars=10)
    assert project.state() == before
    assert project.effects() == b"unit\n"
