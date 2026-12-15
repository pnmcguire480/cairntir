"""A complete child report cannot attest to a changed or missing request."""

import sys

import pytest

from cairntir import _paladin_ui_worker as worker
from test_release_paladin_worker import invocation as invocation
from test_release_paladin_worker import native as native
from test_release_paladin_worker import prepared as prepared


@pytest.mark.parametrize("mutation", ["rewrite", "delete"])
def test_producer_cannot_replace_the_input_under_its_original_digest(
    invocation, native, mutation, capsys
):
    root, _ = invocation
    output = root / "output"
    request = output / "request.json"
    initial = request.read_bytes()
    worker.sys.stderr = sys.stderr

    def change_request():
        if mutation == "rewrite":
            request.write_bytes(initial + b" ")
        else:
            request.unlink()

    native.after = change_request
    result = worker.main()
    native.ntdll.NtResumeProcess.assert_called_once()
    native.kernel.CloseHandle.assert_called_once_with(17)
    assert (output / "producer/ui-result.json").is_file()
    assert result != 0
    captured = capsys.readouterr()
    assert not captured.out and "request" in captured.err.lower()
    assert not (output / "operations/CLOSURE.json").exists()
