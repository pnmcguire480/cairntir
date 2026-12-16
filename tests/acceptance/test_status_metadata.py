"""Collect independently amended real-store controls with immutable hash pins."""

import hashlib
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

_PACKET = Path(__file__).resolve().parents[2] / "plans/acceptance/core-status-20261001"
_PINS = {
    "FROZEN.json": "a0fd71e5ddcea39356d0c9ef5e9b8acbbbf558d179546e5b5f7f220f79a7d21f",
    "FIXTURE-AMENDMENT.json": "64fe9f9701e62a47f2272535537a2656c262ed94fd8cb38f19334ef4ef7e2247",
    "FIXTURE-CLOSE-AMENDMENT.json": (
        "de29da00b15b63740f3998c5fd6903fc9a982f8f16703281bbb9b93ce6098585"
    ),
    "test_status_metadata_v3.py": (
        "b85f114e488887f3d1317ec4b4602d1ee28d4feab70b8bfa1eff2b9c6e317c22"
    ),
}
for _name, _expected in _PINS.items():
    assert hashlib.sha256((_PACKET / _name).read_bytes()).hexdigest() == _expected

_namespace = runpy.run_path(str(_PACKET / "test_status_metadata_v3.py"))
globals().update({name: value for name, value in _namespace.items() if name.startswith("test_")})

# V3 predates safe-path mode and MCP pipe isolation. Keep its seven cases, store
# setup and teardown intact, replacing only its five-argument transport fixture.
_frozen_bank = contextmanager(_namespace["bank"].__wrapped__)
_HELPER = (
    "from pathlib import Path; import sys; "
    "from cairntir.memory.store import _copy_locked_database; "
    "_copy_locked_database(Path(sys.argv[1]), Path(sys.argv[2]))"
)
_OPTIONS = {
    "stdin": subprocess.DEVNULL,
    "check": True,
    "capture_output": True,
    "text": True,
    "timeout": 12,
    "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
}


@pytest.fixture
def bank(tmp_path, monkeypatch):
    original_run = subprocess.run
    with _frozen_bank(tmp_path, monkeypatch) as state:

        def snapshot_run(argv, **kwargs):
            assert isinstance(argv, list) and len(argv) == 6, "UNEXPECTED_CHILD_ARGUMENTS"
            assert argv[:4] == [sys.executable, "-P", "-c", _HELPER], "UNEXPECTED_CHILD_CODE"
            assert kwargs == _OPTIONS, "UNEXPECTED_CHILD_OPTIONS"
            source, destination = Path(argv[4]), Path(argv[5])
            assert source.resolve() == state.database.resolve(), "UNEXPECTED_SNAPSHOT_SOURCE"
            target = destination.resolve()
            assert target.parent.parent == state.snapshots.resolve(), "SNAPSHOT_ESCAPED_TEMP"
            assert target.parent.name.startswith("cairntir-context-")
            assert target.name == state.database.name and not target.exists()
            state.calls.append((source, destination))
            if state.failure == "helper":
                destination.write_bytes(b"incomplete snapshot")
                raise subprocess.CalledProcessError(1, argv, stderr="synthetic snapshot failure")
            if state.failure == "query":
                shutil.copyfile(source, destination)
                with closing(sqlite3.connect(destination)) as connection:
                    connection.execute("DROP TABLE drawers")
                    connection.commit()
            elif os.environ.get("CAIRNTIR_TEST_REAL_SNAPSHOT") == "1":
                return original_run(argv, **kwargs)
            else:
                shutil.copyfile(source, destination)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", snapshot_run)
        yield state


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("inherited-stdin", "UNEXPECTED_CHILD_OPTIONS"),
        ("unsafe-path", "UNEXPECTED_CHILD_ARGUMENTS"),
        ("changed-code", "UNEXPECTED_CHILD_CODE"),
        ("other-source", "UNEXPECTED_SNAPSHOT_SOURCE"),
        ("escaped-temp", "SNAPSHOT_ESCAPED_TEMP"),
    ],
)
def test_reject_unsafe_status_snapshot(bank, monkeypatch, defect, reason):
    monkeypatch.delenv("CAIRNTIR_TEST_REAL_SNAPSHOT", raising=False)
    with TemporaryDirectory(prefix="cairntir-context-", dir=bank.snapshots) as directory:
        target = Path(directory) / bank.database.name
        argv = [sys.executable, "-P", "-c", _HELPER, str(bank.database), str(target)]
        options = _OPTIONS.copy()
        if defect == "inherited-stdin":
            del options["stdin"]
        elif defect == "unsafe-path":
            argv.pop(1)
        elif defect == "changed-code":
            argv[3] += "; pass"
        elif defect == "other-source":
            argv[4] = str(bank.root / "other.db")
        elif defect == "escaped-temp":
            argv[5] = str(bank.root / bank.database.name)
        guarded = subprocess.run
        with pytest.raises(AssertionError, match=reason):
            guarded(argv, **options)
        assert not bank.calls
        assert not Path(argv[-1]).exists()
