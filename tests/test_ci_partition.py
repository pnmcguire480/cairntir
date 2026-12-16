"""Check exact JUnit identity across parts, including literal parameter separators."""

import subprocess
import sys

import pytest
from scripts import check_ci_partition as gate


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ("test_b[x::y/z &amp; [q]]", 0),
        ("test_b[x::y/z &amp; [other]]", 1),
        ("test_a", 1),
    ],
)
def test_partition_checks_identity_even_when_totals_match(
    tmp_path, monkeypatch, capsys, second, expected
):
    collected = (
        "tests/unit/test_demo.py::Checks::test_a\n"
        "tests\\unit\\test_demo.py::Checks::test_b[x::y/z & [q]]\n"
        "2/3 tests collected (1 deselected) in 0.10s\n"
    )
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=collected),
    )
    reports = []
    for number, name in enumerate(("test_a", second)):
        path = tmp_path / f"part-{number}.xml"
        path.write_text(
            '<testsuite><testcase classname="tests.unit.test_demo.Checks" '
            f'name="{name}"/></testsuite>',
            encoding="utf-8",
        )
        reports.append(str(path))
    monkeypatch.setattr(sys, "argv", ["check_ci_partition.py", *reports])
    assert gate.main() == expected
    message = capsys.readouterr().out
    if "other" in second:
        assert "missing" in message and "unexpected" in message
        assert "test_b[x::y/z & [q]]" in message and "other" in message
