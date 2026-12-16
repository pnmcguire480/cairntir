"""Keep a broken lesson or untrusted inventory out of the return workflow."""

from __future__ import annotations

import json
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_code_study_returns as support
from cairntir import code_study
from cairntir.code_study import build_study, record_response
from cairntir.study import StudyExportError, export_study_sources, reconcile_notebook

lesson_inputs = support.lesson_inputs
_speech = code_study._speech


@pytest.mark.parametrize("failure", ["no_engine", "timeout", "bad_wave", "silence"])
def test_unavailable_voice_never_publishes_partial_artifacts(
    failure: str, lesson_inputs: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, args = lesson_inputs
    monkeypatch.setattr(code_study, "_speech", _speech)
    monkeypatch.setattr(code_study, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        code_study.shutil, "which", lambda _: None if failure == "no_engine" else "engine"
    )

    def run(command: list[str], **kwargs: object) -> None:
        assert "shell" not in kwargs and "-f" in command
        if failure == "timeout":
            raise subprocess.TimeoutExpired("test", 45)
        target = command[command.index("-w") + 1]
        if failure == "bad_wave":
            Path(target).write_bytes(b"broken")
        else:
            with wave.open(target, "wb") as wav:
                wav.setparams((1, 2, 8000, 16000, "NONE", ""))
                wav.writeframes(bytes(32000))

    monkeypatch.setattr(code_study.subprocess, "run", run)
    with pytest.raises(ValueError, match="speech"):
        build_study(**args)
    assert not args["output"].exists()
    assert store.wing_counts() == {"billing": 1}


def test_lesson_versions_cannot_overwrite_one_another_or_cross_grade(
    lesson_inputs: tuple,
) -> None:
    store, args = lesson_inputs
    answer = support._answer(args)
    with pytest.raises(ValueError, match="fresh"):
        build_study(**args)
    args["callee"].write_text(
        "def quote(units):\n    def unrelated():\n        return 0\n    return units * 5\n",
        encoding="utf-8",
    )
    args["output"] = args["output"].with_name("next")
    current = build_study(**args)
    assert "units * 5" in current["explanation"]
    assert "return 0" not in current["explanation"]
    with pytest.raises(ValueError, match="different lesson"):
        record_response(store, **{**answer, "output": args["output"]})
    assert store.wing_counts() == {"billing": 1}


@pytest.mark.parametrize(
    "broken",
    [
        "def quote(units):\n  pass\n",
        "def quote(units):\n  def nested(): return 5\n",
        "def quote(units):\n  return )\n",
        "def quote(units):\n  return '" + "x" * 500 + "'\n",
    ],
)
def test_no_invented_result_from_invalid_or_nested_code(
    lesson_inputs: tuple,
    broken: str,
) -> None:
    _, args = lesson_inputs
    args["callee"].write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError):
        build_study(**args)
    assert not args["output"].exists()


def test_empty_or_malformed_selection_never_claims_a_match(lesson_inputs: tuple) -> None:
    store, args = lesson_inputs
    export_study_sources(
        store,
        wing="billing",
        notebook_key="demo",
        selection={"patterns": [], "rules": [], "walkthroughs": [], "projects": []},
        output=args["sources"],
    )
    with pytest.raises(ValueError, match="project evidence"):
        build_study(**args)
    with pytest.raises(StudyExportError):
        reconcile_notebook(args["sources"], [{"selected": [1]}] * 4)


def test_async_context_handoff_and_lost_or_edited_receipt(lesson_inputs: tuple) -> None:
    store, args = lesson_inputs
    args["caller"].write_text(
        "from pricing.rates import quote\nasync def use():\n"
        "    async with quote(7) as result:\n        print(result)\n",
        encoding="utf-8",
    )
    args["callee"].write_text(
        "from contextlib import asynccontextmanager\n@asynccontextmanager\n"
        "async def quote(n):\n    yield n * 3\n",
        encoding="utf-8",
    )
    answer = support._answer(args)
    quiz = args["output"] / "quiz.json"
    assert (
        "binds the context manager's value to result"
        in json.loads(quiz.read_bytes())["explanation"]
    )
    (args["output"] / "receipt.json").unlink()
    with pytest.raises(ValueError, match="unavailable study evidence"):
        record_response(store, **answer)
    assert store.wing_counts() == {"billing": 1}
