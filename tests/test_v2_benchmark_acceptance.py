"""Frozen external S receipt controls. No operator files belong in the repo."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif("CAIRNTIR_C50_REFERENCE" not in os.environ, reason="external S run required")
def test_c50_replay_and_negative_controls(tmp_path: Path) -> None:
    root = Path(os.environ["CAIRNTIR_C50_REFERENCE"])
    source = root / "run-out"
    out = tmp_path / "candidate"
    out.mkdir()
    for name in ("summary.json", "results.jsonl"):
        shutil.copyfile(source / name, out / name)
    cmd = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve().parents[1] / "scripts" / "longmemeval_bench.py"),
        "--verify",
        str(out),
        "--dataset",
        str(root / "data" / "longmemeval_s_cleaned.json"),
    ]

    def check(expected: int) -> None:
        run = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=180)  # noqa: S603
        assert run.returncode == expected, run.stderr or run.stdout
        data = json.loads(run.stdout)
        if expected:
            assert data["status"] == "rejected"
            return
        assert data["status"] == "verified"
        assert data["independent_custody"] == "unverified"
        assert data["historical_tolerance"] is True
        assert [
            data[key]
            for key in (
                "questions_total",
                "questions_evaluated",
                "questions_skipped",
                "hits_any_at_5",
            )
        ] == [500, 470, 30, 453]

    check(0)
    path = out / "results.jsonl"
    rows = path.read_text(encoding="utf-8").splitlines()
    for corrupt in (rows[:-1], [*rows[1:], rows[1]]):
        path.write_text("\n".join(corrupt) + "\n", encoding="utf-8")
        check(1)
    first = json.loads(rows[0])
    first["scores"]["any@5"] = not first["scores"]["any@5"]
    path.write_text("\n".join([json.dumps(first), *rows[1:]]) + "\n", encoding="utf-8")
    check(1)
