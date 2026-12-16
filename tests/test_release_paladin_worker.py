"""Portable UI producer checks with controlled OS handles, streams and real file receipts."""

import ctypes
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from tests.unit.test_ui_worker_boundaries import digest, encoded, inventory, reference
from tests.unit.test_ui_worker_boundaries import prepared as prepared

from cairntir import _paladin_ui_worker as worker


def command(tmp_path, **changes):
    root = tmp_path.resolve()
    options = {
        "argv": [str(root / "producer"), "--local"],
        "cwd": str(root),
        "environment": {"SCOPE": "temporary"},
        "output_root": str(root / "logs"),
        "timeout_seconds": 10,
    }
    return worker.OwnedProcess(**(options | changes))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"argv": []}, "Invalid argv"),
        ({"argv": ["relative"]}, "Absolute path required"),
        ({"environment": {"A=B": "bad"}}, "Invalid environment"),
        ({"environment": {"A": "bad\0value"}}, "Invalid environment"),
        ({"timeout_seconds": True}, "Invalid number"),
        ({"timeout_seconds": float("nan")}, "Number outside bounds"),
        ({"timeout_seconds": 121}, "Number outside bounds"),
        ({"output_limit_bytes": 65537}, "Invalid integer"),
    ],
)
def test_invalid_launch_is_side_effect_free(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        command(tmp_path, **change)
    assert not list(tmp_path.iterdir())


@pytest.fixture
def native(monkeypatch):
    """Substitute the system calls only. The worker owns real threads, sinks and cleanup."""
    state = SimpleNamespace(now=100.0, active=1, result=None, events=[])
    kernel, ntdll = Mock(), Mock()
    child = MagicMock(pid=93, stdout=io.BytesIO(b"abcd"), stderr=io.BytesIO(b"err"))
    child._handle.__int__.return_value = 29
    child.poll.side_effect = lambda: state.result
    child.wait.side_effect = lambda **_: state.result
    launch = MagicMock(return_value=child)
    kernel.CreateJobObjectW.return_value = 17

    def accounting(job, kind, data, size, reserved):
        assert job == 17 and kind == 1 and reserved is None
        receipt = data._obj
        assert ctypes.sizeof(receipt) == size
        receipt.TotalProcesses = 2
        receipt.ActiveProcesses = state.active
        return True

    def terminate(job, code):
        assert job == 17 and code == 124
        state.events.append("terminate")
        state.active, state.result = 0, code
        return True

    def assign(job, handle):
        assert job == 17 and handle.value == 29
        state.events.append("assign")
        return True

    def resume(handle):
        assert handle.value == 29
        state.events.append("resume")
        return 0

    kernel.QueryInformationJobObject.side_effect = accounting
    kernel.AssignProcessToJobObject.side_effect = assign
    kernel.TerminateJobObject.side_effect = terminate
    ntdll.NtResumeProcess.side_effect = resume
    calls = SimpleNamespace(**vars(ctypes))
    calls.WinDLL = lambda name, **_: {"kernel32": kernel, "ntdll": ntdll}[name]
    processes = SimpleNamespace(**vars(subprocess))
    processes.Popen = launch
    processes.CREATE_NO_WINDOW = 0x08000000
    monkeypatch.setattr(worker, "ctypes", calls)
    monkeypatch.setattr(worker, "subprocess", processes)
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: state.now))
    state.kernel, state.child, state.launch, state.ntdll = kernel, child, launch, ntdll
    return state


@pytest.mark.parametrize("stop", ["cancel", "close", "timeout", "exited"])
def test_owned_tree_stops_once_and_preserves_exit_evidence(native, tmp_path, stop):
    env = {"SCOPE": "local"}
    job = command(tmp_path, environment=env, output_limit_bytes=4)
    env["SCOPE"] = "changed"
    assert job.pid is None and not job.closed
    for action in (job.poll, job.cancel):
        with pytest.raises(ValueError, match="not started"):
            action()

    def durable(state):
        assert state["assigned_owned_job"] and state["suspended_creation"]
        assert state["pid"] == 93 and state["job_active_processes"] == 1
        state["errors"].append("changed by caller")
        native.events.append("recorded")

    job.start(durable)
    assert native.events == ["assign", "recorded", "resume"]
    initial = job.poll()
    assert job.pid == 93 and initial is None
    options = native.launch.call_args.kwargs
    assert options["env"] == {"SCOPE": "local"}
    assert options["stdin"] == subprocess.DEVNULL
    assert options["creationflags"] == 0x08000004
    if stop == "timeout":
        native.now += 9
        state = job.poll()
        native.child.wait.assert_called_once_with(timeout=1)
    elif stop == "exited":
        native.active, native.result = 0, 7
        state = job.poll()
    else:
        state = job.cancel() if stop == "cancel" else job.close()
    assert state["cancelled"] is (stop in {"close", "cancel"})
    assert state["timed_out"] is (stop == "timeout")
    assert state["direct_exit_code"] == (7 if stop == "exited" else 124)
    assert not state["output_truncated"] and not state["errors"]
    assert job.closed and state["job_active_processes"] == 0
    assert state["job_total_processes"] == 2
    assert inventory(tmp_path / "logs") == {"stdout.txt": b"abcd", "stderr.txt": b"err"}
    cancelled = job.cancel()
    closed = job.close()
    polled = job.poll()
    assert cancelled == closed == polled == state
    state["errors"].append("mutated receipt")
    repeated = job.close()
    assert repeated["errors"] == []
    native.kernel.CloseHandle.assert_called_once_with(17)
    native.child._handle.Close.assert_called_once_with()
    assert native.kernel.TerminateJobObject.call_count == int(stop != "exited")
    with pytest.raises(RuntimeError, match="one-shot"):
        job.start()


@pytest.mark.parametrize("failure", ["record", "assignment", "resume", "close", "wait"])
def test_ownership_failures_never_hide_uncertainty(native, tmp_path, failure):
    job = command(tmp_path)

    def record(_state):
        if failure == "record":
            raise OSError("Cannot persist receipt")

    if failure == "assignment":
        native.kernel.AssignProcessToJobObject.side_effect = OSError("No job")
    if failure == "resume":
        native.ntdll.NtResumeProcess.side_effect = None
        native.ntdll.NtResumeProcess.return_value = -1
    if failure == "close":
        native.kernel.CloseHandle.side_effect = OSError("Unknown job handle")
    if failure == "wait":
        native.child.wait.side_effect = subprocess.TimeoutExpired("local", 1)
    if failure in {"record", "assignment", "resume"}:
        with pytest.raises(worker.OwnedProcessError) as raised:
            job.start(record)
        state = raised.value.state
        closed = job.close()
        assert state == closed
        assert state["errors"][0]["stage"] == ("resume" if failure == "resume" else "assign")
        if failure != "resume":
            native.ntdll.NtResumeProcess.assert_not_called()
        if failure == "assignment":
            native.child.kill.assert_called_once_with()
            assert not state["assigned_owned_job"]
        else:
            native.kernel.TerminateJobObject.assert_called_once_with(17, 124)
    else:
        job.start()
        state = job.cancel()
        assert state["errors"][0]["stage"] == ("close" if failure == "close" else "cleanup")
    assert state["cleanup_uncertain"] is (failure in {"assignment", "close", "wait"})
    assert job.closed is not state["cleanup_uncertain"]
    assert state["direct_process_handle_closed"]


def test_truncation_stops_a_running_tree_and_preserves_bounded_bytes(native, tmp_path):
    native.child.stdout = io.BytesIO(b"A" * 4096 + b"stop!")
    job = command(tmp_path, output_limit_bytes=4100)
    job.start()
    for thread in job._threads:
        thread.join(timeout=3)
    state = job.poll()
    assert state["output_truncated"] and job.closed
    assert not state["cancelled"] and not state["timed_out"]
    assert (tmp_path / "logs/stdout.txt").read_bytes() == b"A" * 4096 + b"stop"
    assert (tmp_path / "logs/stderr.txt").read_bytes() == b"err"
    native.kernel.TerminateJobObject.assert_called_once_with(17, 124)


def test_unsupported_platform_never_dispatches(native, tmp_path):
    worker.sys.platform = "linux"
    job = command(tmp_path)
    with pytest.raises(worker.OwnedProcessError) as raised:
        job.start()
    assert raised.value.state["errors"][0]["stage"] == "create"
    assert raised.value.state["cleanup_uncertain"] and not job.closed
    native.launch.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_comparison_requires_bound_approval_and_detaches_inputs(prepared):
    root, template, _ = prepared
    baseline = root / "approved.json"
    baseline.write_bytes(b"{}")
    binding = {
        "baseline_id": str(uuid4()),
        "approval_id": str(uuid4()),
        "generation": 1,
        "revision_sha256": digest(b"{}"),
        "baseline_origin_snapshot_sha256": template["project"]["snapshot_sha256"],
        "manifest_file": reference(baseline),
        "approval": {
            "drawer_id": 3,
            "source_identity": str(uuid4()),
            "content_sha256": digest(b"review"),
        },
    }
    template.update(mode="compare", baseline_reference=binding)
    valid = worker.validate_template(template)
    binding["approval"]["drawer_id"] = True
    with pytest.raises(ValueError, match="Invalid integer"):
        worker.validate_template(template)
    binding["approval"]["drawer_id"] = 4
    binding["revision_sha256"] = digest(b"other")
    with pytest.raises(ValueError, match="Approved manifest revision differs"):
        worker.validate_template(template)
    assert valid["baseline_reference"]["approval"]["drawer_id"] == 3
    assert not inventory(root / "output")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'{"count":1,"count":2}', "Duplicate JSON key"),
        (b'{"cost":[NaN]}', "Nonfinite JSON"),
        (b'{"cost":[1e500]}', "Nonfinite JSON"),
        (b"[" * 65 + b"1" + b"]" * 65, "JSON depth cap exceeded"),
    ],
)
def test_invalid_producer_json_never_reaches_receipts(tmp_path, raw, message):
    path = tmp_path.resolve() / "report.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError, match=message):
        worker.read_json(path, len(raw))
    assert path.read_bytes() == raw


@pytest.fixture
def invocation(prepared, native, monkeypatch):
    root, template, manifest = prepared
    output = root / "output"
    tools = {row["id"]: row for row in manifest["tools"]}
    for name, path, version in [
        ("python", Path(sys.executable).resolve(), ".".join(map(str, sys.version_info[:3]))),
        ("worker", Path(worker.__file__).resolve(), "1"),
    ]:
        tools[name].update(
            root=str(path.parent),
            entry_path=path.name,
            files=[reference(path, path.name)],
            version=version,
        )
    tools["producer"]["version"] = "1"
    manifest_path = root / "tools.json"
    manifest_path.write_bytes(encoded(manifest))
    template["selected_tools"] = reference(manifest_path)
    template_path = root / "template.json"
    template_path.write_bytes(encoded(template))
    identity = {
        "run_id": str(uuid4()),
        "attempt_id": str(uuid4()),
        "action_id": str(uuid4()),
        "contract_sha256": digest(b"controlled"),
        "template_sha256": digest(encoded(template)),
    }
    request = {"schema": "cairntir.paladin-ui-producer.v1", **identity, "template": template}
    request_path = output / "request.json"
    request_path.write_bytes(encoded(request))
    identity["request_sha256"] = digest(encoded(request))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ui-worker",
            "--request",
            str(request_path),
            "--template",
            str(template_path),
            "--template-sha256",
            identity["template_sha256"],
        ],
    )
    monkeypatch.setenv("SYSTEMROOT", str(root / "system"))
    monkeypatch.setenv("NODE_OPTIONS", "untrusted routing")
    monkeypatch.setenv("CAIRNTIR_HOME", str(root / "forbidden"))
    runtime = worker.sys
    runtime.flags = SimpleNamespace(isolated=True, optimize=0)
    runtime.dont_write_bytecode = True
    runtime.pycache_prefix = str(output / "runtime/python-cache")
    runtime.version_info = sys.version_info
    runtime.executable = sys.executable
    native.report = {"status": "COMPLETE", **identity}
    native.exit_code = 0
    native.after = lambda: None

    def produce(_handle):
        assert (output / "operations/OWNERSHIP-START.json").is_file()
        directory = output / "producer"
        directory.mkdir()
        (directory / "ui-result.json").write_bytes(encoded(native.report))
        native.after()
        native.active, native.result = 0, native.exit_code
        return 0

    native.ntdll.NtResumeProcess.side_effect = produce
    return root, identity


@pytest.mark.parametrize("outcome", ["complete", "nonzero", "oversized", "pipe-error"])
def test_exit_summary_binds_every_file_without_trusting_a_complete_report(
    invocation, native, capsys, outcome
):
    worker.sys.stderr = sys.stderr
    root, identity = invocation
    output = root / "output"
    if outcome == "nonzero":
        native.exit_code = 8
    elif outcome == "oversized":
        native.child.stdout = io.BytesIO(b"x" * 65537)
    elif outcome == "pipe-error":
        native.child.stderr.close()
    assert worker.main() == (0 if outcome == "complete" else 1)
    captured = capsys.readouterr()
    assert not captured.err
    summary = json.loads(captured.out)
    assert {k: summary[k] for k in identity} == identity
    for key, path in [
        ("report", "producer/ui-result.json"),
        ("ownership", "operations/OWNERSHIP-EXIT.json"),
        ("closure", "operations/CLOSURE.json"),
    ]:
        assert summary[key] == reference(output / path, path)
    files = inventory(output)
    exit_record = json.loads(files["operations/OWNERSHIP-EXIT.json"])
    assert exit_record["direct_exit_code"] == native.exit_code
    assert exit_record["output_truncated"] is (outcome == "oversized")
    assert bool(exit_record["errors"]) is (outcome == "pipe-error")
    closure = json.loads(files.pop("operations/CLOSURE.json"))
    assert closure["file_count"] == len(files)
    assert closure["total_bytes"] == sum(map(len, files.values()))
    assert closure["files"] == [reference(output / name, name) for name in sorted(files)]
    env = native.launch.call_args.kwargs["env"]
    assert not {"NODE_OPTIONS", "CAIRNTIR_HOME", "HTTPS_PROXY"} & env.keys()
    assert env["PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD"] == "1"
    for name in ("HOME", "TEMP", "APPDATA", "USERPROFILE"):
        assert Path(env[name]).parent == output / "runtime"
        assert Path(env[name]).is_dir()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("report", "Producer report binding differs"),
        ("project", "Complete project snapshot changed"),
        ("tool", "Pinned file changed"),
        ("cache", "Python cache changed"),
        ("request", "Request is not canonical"),
        ("isolation", "Python runtime/cache flags differ"),
    ],
)
def test_rejects_substitutions_before_sealing(invocation, native, capsys, fault, reason):
    worker.sys.stderr = sys.stderr
    root, _ = invocation
    output = root / "output"
    if fault == "report":
        native.report["run_id"] = str(uuid4())
    elif fault == "project":
        native.after = lambda: (root / "project/index.html").write_bytes(b"other")
    elif fault == "tool":
        native.after = lambda: (root / "tools/node/entry.txt").write_bytes(b"other")
    elif fault == "cache":

        def write_cache():
            directory = Path(worker.sys.pycache_prefix)
            directory.mkdir()
            (directory / "added").write_bytes(b"added")

        native.after = write_cache
    elif fault == "request":
        request = output / "request.json"
        request.write_bytes(request.read_bytes() + b" ")
    else:
        worker.sys.flags.isolated = False
    assert worker.main() == 1
    captured = capsys.readouterr()
    assert reason in captured.err and not captured.out
    assert not (output / "operations/CLOSURE.json").exists()
    if fault in {"request", "isolation"}:
        native.launch.assert_not_called()
        assert not (output / "operations").exists()
    else:
        native.kernel.CloseHandle.assert_called_once_with(17)
