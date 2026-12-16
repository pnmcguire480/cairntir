"""Prove both outline guards reject a snapshot helper inheriting the MCP input pipe."""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pytest
from ideation_assembler_unit import test_i05_staged
from ideation_outlines_unit import test_i05


@pytest.mark.parametrize("packet", [test_i05, test_i05_staged], ids=["outline", "staged"])
def test_snapshot_requires_isolated_stdin(packet, tmp_path, monkeypatch):
    delegated = Mock()
    monkeypatch.setattr(subprocess, "Popen", delegated)
    fixture = packet.case.__wrapped__(tmp_path, monkeypatch)
    case = next(fixture)
    try:
        with TemporaryDirectory(prefix="cairntir-context-") as directory:
            command = [
                sys.executable,
                "-P",
                "-c",
                "from pathlib import Path; import sys; "
                "from cairntir.memory.store import _copy_locked_database; "
                "_copy_locked_database(Path(sys.argv[1]), Path(sys.argv[2]))",
                str(case.db.resolve()),
                str(Path(directory) / case.db.name),
            ]
            options = {
                "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
            }
            guarded = subprocess.Popen
            guarded(command, stdin=subprocess.DEVNULL, **options)
            with pytest.raises(pytest.fail.Exception, match=r"[Uu]ndeclared subprocess"):
                guarded(command, **options)
            delegated.assert_called_once_with(command, stdin=subprocess.DEVNULL, **options)
            assert case.snapshot_helpers == [command]
            assert len(case.unauthorized_processes) == 1
            assert not case.unauthorized_network
        # The fixture must also fail closed if a caller catches the initial rejection.
        with pytest.raises(AssertionError):
            next(fixture)
    finally:
        case.store.close()
