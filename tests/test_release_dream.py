"""Exercise the controller and worker sides of the same disposable Dream queue."""

from __future__ import annotations

import json
import os
import subprocess
from io import StringIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from cairntir import cli, dream
from cairntir import dream_controller as controller
from cairntir import dream_worker as worker
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer

ENDPOINT = "http://127.0.0.1:11501"
TEXT = "Remember the failed cache warmup before enabling the next job."


def provider():
    return HashEmbeddingProvider(32)


@pytest.fixture
def db(tmp_cairntir_home, monkeypatch):
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)
    monkeypatch.delenv("CAIRNTIR_DREAM_LAUNCH_ID", raising=False)
    path = tmp_cairntir_home / "cairntir.db"
    dream.enable(
        path, scope="all-local", model="local", endpoint=ENDPOINT, provider_factory=provider
    )
    with DrawerStore(path, provider()) as store:
        store.add(Drawer(wing="demo", room="notes", content=TEXT))
    controller.configure(path, poll_seconds=0.1, max_calls=1, window_seconds=3600)
    return path


def request(**changes):
    return {
        "model": "local",
        "wing": "demo",
        "endpoint": ENDPOINT,
        "evidence": [{"id": 1, "content": TEXT}],
        "timeout": 2,
        "claim_token": "257c2994-6734-435c-a0f0-08e894781adb",
        **changes,
    }


def wire(value):
    return json.dumps(value).encode() + b"\n"


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        pytest.param(b" " * 65536 + b"\n", id="oversized"),
        wire([]),
        wire(request(wing=" ")),
        wire(request(timeout=True)),
        wire(request(timeout=61)),
        wire(request(evidence=[])),
        wire(request(evidence=[{"id": True, "content": TEXT}])),
        wire(request(evidence=[{"id": 1, "content": TEXT}] * 2)),
        wire(request(attempt_id="ac5e3dc3-60d8-48c6-80d0-535a01a04530")),
        wire(request(claim_token="a" * 32)),
        wire(request(endpoint="https://127.0.0.1:8000")),
        wire(request(endpoint="http://localhost:9999")),
        wire(request(endpoint="http://[::1]:8000/path")),
    ],
)
def test_bad_inference_envelopes_rejected_before_admission(raw):
    with pytest.raises((TypeError, ValueError)):
        worker._request(raw)


def test_worker_revalidates_source_and_claim_only_consumed_after_foreground_exits(db):
    token = dream._claim(db, "demo", [1], 2)
    req = worker._request(wire(request(claim_token=token)))
    for change in (
        {"model": "other"},
        {"wing": "other"},
        {"evidence": [{"id": 1, "content": "altered"}]},
        {"claim_token": str(uuid4())},
    ):
        assert not worker._admit(db, {**req, **change})
    with pytest.raises(RuntimeError, match="abort"), controller.foreground(db, "edit"):
        assert controller.status(db)["foreground_active"]
        assert not worker._admit(db, req)
        assert controller.step(db, provider, None) is None
        raise RuntimeError("abort")
    assert not controller.status(db)["foreground_active"]
    assert worker._admit(db, req)
    assert not worker._admit(db, req)
    assert controller.status(db)["requests_in_window"] == 0


def test_configuration_is_opt_in_and_invalid_edits_are_atomic(db):
    runner = CliRunner()
    result = runner.invoke(cli.app, ["dream", "configure", "--exclude-wing", "demo"])
    assert result.exit_code == 0
    assert controller.status(db)["config"]["exclude_wings"] == ["demo"]
    rejected = runner.invoke(
        cli.app, ["dream", "configure", "--exclude-wing", "private", "--clear-excluded-wings"]
    )
    assert rejected.exit_code == 1
    for changes in (
        {"exclude_wings": [""]},
        {"unknown": 1},
        {"poll_seconds": 0.01},
        {"max_calls": True},
        {"inference_seconds": 61},
    ):
        with pytest.raises(dream.DreamError):
            controller.configure(db, **changes)
    assert controller.status(db)["config"]["exclude_wings"] == ["demo"]
    assert runner.invoke(cli.app, ["dream", "configure", "--clear-excluded-wings"]).exit_code == 0
    assert controller.status(db)["config"]["exclude_wings"] == []
    other = db.parent / "unconfigured.db"
    with controller.foreground(other, "work"):
        assert not controller.foreground_active(other)
    with pytest.raises(dream.DreamError, match="Enable"):
        controller.start(other)
    assert not other.exists()


class Worker:
    stdin = stderr = None

    def __init__(self, code=0, output=None):
        self.returncode = code
        self.stdout = StringIO('{"ready":true,"pid":314}\n')
        self.output = output or '{"status":"ok","proposal":["Test","Review cache contention"]}'
        self.calls = []
        self.killed = False

    def communicate(self, payload=None, *, timeout):
        self.calls.append((payload, timeout))
        return self.output, "worker unavailable"

    def kill(self):
        self.killed = True

    def wait(self, *, timeout):
        assert self.killed and timeout > 0

    def poll(self):
        return self.returncode


def test_controller_defers_without_leaking_the_lease_when_worker_dies(db, monkeypatch):
    def broken(path):
        raise OSError("inference worker crashed")

    monkeypatch.setattr(controller, "_spawn_worker", broken)
    with pytest.raises(OSError, match="crashed"):
        controller.step(db, provider, None)
    assert controller.status(db)["queued_jobs"] == 1
    controller._recover(db, controller.status(db)["config"])
    receipt = controller.status(db)["last_run"]
    assert receipt["status"] == "interrupted" and receipt["uncertain"]
    assert receipt["evidence_ids"] == [1]
    controller._recover(db, controller.status(db)["config"])
    assert controller.status(db)["last_run"] == receipt


@pytest.mark.parametrize(
    ("code", "outcome", "uncertain"),
    [(125, "interrupted", True), (124, "model_unavailable", True), (1, "model_unavailable", False)],
)
def test_worker_failure_sets_retry_without_inventing_a_candidate(
    db, monkeypatch, code, outcome, uncertain
):
    proc = Worker(code)
    monkeypatch.setattr(controller, "_spawn_worker", lambda path: (proc, 314))
    receipt = controller.step(db, provider, None)
    assert receipt["status"] == outcome and receipt["uncertain"] is uncertain
    assert receipt["candidate_id"] is None
    assert receipt["error"] and receipt["finished_at"]
    assert controller.status(db)["queued_jobs"] == 1
    assert controller.step(db, provider, None) is None
    assert len(controller.receipts(db)["receipts"]) == 1


def test_cancellation_after_worker_reply_does_not_persist_a_late_proposal(db, monkeypatch):
    owner = str(uuid4())
    controller._state(db, controller_id=owner, stop_requested=False)
    proc = Worker()
    monkeypatch.setattr(controller, "_spawn_worker", lambda path: (proc, 314))

    def complete(process, req):
        assert worker._admit(db, req)
        assert not worker._admit(db, req)
        controller._state(db, stop_requested=True)
        return ("late", "This result arrived after cancellation.")

    monkeypatch.setattr(controller, "_communicate", complete)
    receipt = controller.step(db, provider, owner)
    assert receipt["status"] == "interrupted" and receipt["uncertain"]
    assert receipt["candidate_id"] is None
    assert controller.step(db, provider, owner) is None
    assert controller.step(db, provider, None) is None
    assert controller.status(db)["requests_in_window"] == 1
    with DrawerStore(db, provider()) as store:
        assert store.wing_counts() == {"demo": 1}


@pytest.mark.parametrize("reason", ["scope", "stop", "mismatched-receipt", "budget"])
def test_new_policy_checked_again_between_queue_and_launch(db, monkeypatch, reason):
    owner = str(uuid4())
    controller._state(db, controller_id=owner, stop_requested=False)
    proc = Worker()
    monkeypatch.setattr(controller, "_spawn_worker", lambda path: (proc, 314))

    def deferred(process, req):
        assert not worker._admit(db, {**req, "attempt_id": str(uuid4())})
        if reason == "scope":
            controller.configure(db, exclude_wings=["demo"])
        elif reason == "stop":
            controller._state(db, stop_requested=True)
        elif reason == "mismatched-receipt":
            with controller._connection(db) as conn:
                conn.execute(
                    "UPDATE dream_attempts SET receipt=?", (json.dumps({"wing": "another"}),)
                )
            conn.close()
        else:
            import time

            with controller._connection(db) as conn:
                conn.execute(
                    "INSERT INTO dream_attempts(id,job_id,owner_key,created,receipt,done,launched) "
                    "VALUES(?,?,?,?,?,1,?)",
                    (str(uuid4()), "previous", "owner", 0, "{}", time.time()),
                )
            conn.close()
        assert not worker._admit(db, req)
        raise InterruptedError("admission refused")

    monkeypatch.setattr(controller, "_communicate", deferred)
    outcome = controller.step(db, provider, owner)
    assert outcome["candidate_id"] is None
    assert outcome["error"] == "admission refused"


@pytest.mark.parametrize("ready", ['{"ready":1,"pid":-1}', "garbage", '{"ready":false,"pid":10}'])
def test_failed_handshake_is_drained_before_leaving(db, monkeypatch, ready):
    child = Worker()
    child.stdout = StringIO(ready + "\n")
    monkeypatch.setattr(controller.subprocess, "Popen", lambda *a, **kw: child)
    with pytest.raises(dream.DreamError):
        controller._spawn_worker(db)
    assert child.calls == [(None, 5)]
    assert child.killed == ("false" not in ready)


def test_missed_deadline_kills_and_drains_worker():
    child = Worker()

    def stalled(payload=None, *, timeout):
        if payload:
            raise subprocess.TimeoutExpired("inference", timeout)
        assert child.killed
        child.calls.append(timeout)
        return "", ""

    child.communicate = stalled
    with pytest.raises(TimeoutError):
        controller._communicate(child, request())
    assert child.calls == [5]


def test_live_controller_lock_prevents_double_start_and_exit_releases_it(db, monkeypatch):
    calls = []

    def stop_during_step(path, factory, owner):
        calls.append(owner)
        assert controller.status(path)["running"]
        for start in (controller.start(path), controller.run(path, factory)):
            assert start["status"] == "already_running"
            assert start["pid"] == os.getpid() and start["controller_id"] == owner
        controller._state(path, stop_requested=True)

    monkeypatch.setattr(controller, "step", stop_during_step)
    monkeypatch.setattr(cli, "production_embedding_provider", provider)
    result = CliRunner().invoke(cli.app, ["dream", "run"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(calls) == 1 and not controller.status(db)["running"]


def test_launch_acknowledges_only_the_observed_owner(db, monkeypatch):
    states = [{"running": False}]

    def launch(argv, **kwargs):
        assert argv[-3:] == ["cairntir", "dream", "run"]
        assert kwargs["env"]["CAIRNTIR_HOME"] == str(db.parent)
        assert kwargs["stdin"] == subprocess.DEVNULL
        states.append(
            {
                "running": True,
                "controller_id": kwargs["env"]["CAIRNTIR_DREAM_LAUNCH_ID"],
                "pid": 314,
            }
        )
        return Worker()

    monkeypatch.setattr(controller, "status", lambda p: states.pop(0))
    monkeypatch.setattr(controller.subprocess, "Popen", launch)
    result = CliRunner().invoke(cli.app, ["dream", "start"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.stdout)["status"] == "started"
    assert not states


@pytest.mark.parametrize("exited", [True, False])
def test_unconfirmed_launch_cannot_be_reported_as_started(db, monkeypatch, exited):
    proc = Worker(4 if exited else None)
    clock = iter([0, 1, 8])
    monkeypatch.setattr(
        controller,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda t: None, time=lambda: 1),
    )
    monkeypatch.setattr(controller, "status", lambda p: {"running": False})
    monkeypatch.setattr(controller.subprocess, "Popen", lambda *a, **kw: proc)
    with pytest.raises(dream.DreamError, match=r"exited|confirm"):
        controller.start(db)
    assert proc.killed is not exited
