"""Public CLI boundaries for local lessons, supplied inventory and synthetic feedback."""

from __future__ import annotations

import json
from contextlib import nullcontext
from html import unescape
from pathlib import Path

import pytest
from typer.testing import CliRunner

import test_code_study_returns as support
from cairntir import cli
from cairntir.codeglass import retention_report
from cairntir.study import read_study_sources
from test_pilot_reviews import _review, _synthetic

lesson_inputs = support.lesson_inputs


@pytest.fixture(autouse=True)
def _offline_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path))
    monkeypatch.setenv("CAIRNTIR_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CAIRNTIR_DISABLE_AUTOREGISTER", "1")
    monkeypatch.delenv("CAIRNTIR_GRANT_FILE", raising=False)


def _run(*args: str | Path) -> dict:
    result = CliRunner().invoke(cli.app, [str(item) for item in args])
    assert result.exit_code == 0, (result.exception, result.output)
    return json.loads(result.stdout)


def _reject(*args: str | Path) -> str:
    result = CliRunner().invoke(cli.app, [str(item) for item in args])
    assert result.exit_code == 1 and "cairntir:" in result.stderr, (result.exception, result.output)
    assert not result.stdout.strip()
    return result.stderr


def _lesson(request: dict) -> dict:
    args = ["study-code"]
    for name, value in request.items():
        args.extend([f"--{name}", str(value)])
    return _run(*args)


def test_lesson_page_contains_the_bound_quiz_and_local_audio(lesson_inputs: tuple) -> None:
    store, inputs = lesson_inputs
    marker = "<script>unexpected()</script>"
    inputs["caller"].write_text(
        f"from pricing.rates import quote\ntotal = quote({marker!r})\n", encoding="utf-8"
    )
    receipt = _lesson(inputs)
    assert receipt["status"] == "awaiting_response"
    page = Path(receipt["page"])
    assert page == inputs["output"] / "index.html"
    html = page.read_text(encoding="utf-8")
    assert marker not in html
    assert len(receipt["questions"]) == 2
    assert all(question in unescape(html) for question in receipt["questions"])
    assert receipt["lesson_sha256"] in html and "lesson_sha256" in html
    assert "<audio" in html and "overview.wav" in html
    assert "download" in html.casefold() and "json" in html.casefold()
    assert store.wing_counts() == {"billing": 1}


def test_reviewed_answer_and_delay_are_deliberate_cli_actions(
    lesson_inputs: tuple, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, inputs = lesson_inputs
    receipt = _lesson(inputs)
    opened = []

    def use_test_store(*, capture_path: str):
        opened.append(capture_path)
        return nullcontext(store)

    monkeypatch.setattr(cli, "db_path", lambda **kw: tmp_path / "test.db")
    monkeypatch.setattr(cli, "_open_store", use_test_store)
    answer = tmp_path / "response.json"
    cmd = ("study-answer", answer, "--output", inputs["output"])
    payload = {
        "learner": "synthetic-cli",
        "prediction": "I expect 21.",
        "teach_back": "Seven at three per unit.",
        "lesson_sha256": receipt["lesson_sha256"],
    }
    for invalid in (
        {**payload, "scores": [1, 1]},
        {**payload, "learner": False},
        {"learner": "test"},
    ):
        answer.write_text(json.dumps(invalid), encoding="utf-8")
        _reject(*cmd)
    answer.write_text(json.dumps(payload), encoding="utf-8")
    blank = CliRunner().invoke(cli.app, [*map(str, cmd), "--scores", "", "1"])
    assert blank.exit_code == 2 and blank.stderr
    assert not opened
    _reject(*cmd, "--scores", "1.5", "0")
    _reject(*cmd, "--delayed")
    assert store.wing_counts() == {"billing": 1}
    raw = _run(*cmd)
    assert raw["status"] == "recorded_ungraded" and raw["assessment_id"] is None
    first = _run(*cmd, "--scores", "0.5", "1")
    second = _run(*cmd, "--delayed", "--scores", "1", "1")
    assert first["status"] == second["status"] == "reviewed"
    retention = retention_report(store, walkthrough_id=first["walkthrough_id"])
    assert retention.retention_delta == 0.25
    assert retention.delayed_drawer_id == second["assessment_id"]
    assert set(opened) == {"cli.study-answer"}


def test_study_check_distinguishes_inventory_from_remote_delivery(
    lesson_inputs: tuple, tmp_path: Path
) -> None:
    _store, inputs = lesson_inputs
    root = inputs["sources"]
    receipt = _run(
        "study-deliver", "--output", root, "--destination", tmp_path / "uploads", "--json"
    )
    assert receipt["notebooklm"]["status"] == "UNVERIFIED"
    names = {item["category"]: item["name"] for item in receipt["plan"]}
    sources = read_study_sources(root)["manifest"]["sources"]
    inventory = [
        {
            "name": names[item["category"]],
            "source_id": item["source_id"],
            "selected": item["selected"],
        }
        for item in sources
    ]
    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(inventory[:-1]), encoding="utf-8")
    _reject("study-check", path, "--output", root)
    path.write_text(json.dumps(inventory), encoding="utf-8")
    matched = _run("study-check", path, "--output", root)
    assert matched["status"] == "matched"
    assert matched["basis"] == "supplied_inventory"
    assert matched["generation"] == receipt["generation"]


def test_pilot_review_joins_one_synthetic_report_and_rejects_duplicate_keys(tmp_path: Path) -> None:
    path = tmp_path / "feedback.json"
    row = _synthetic(1)
    path.write_text(json.dumps(row), encoding="utf-8")
    unreviewed = _run("pilot-review", path)
    assert unreviewed["confirmed_participants"] == 0 and unreviewed["pending"] == 1
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps([_review(row)]), encoding="utf-8")
    checked = _run("pilot-review", path, "--reviews", ledger)
    assert checked["status"] == "pending" and checked["pending"] == 0
    assert checked["findings"][0]["disposition"] == "deferred"
    path.write_text('{"participant":"P02",' + json.dumps(row)[1:], encoding="utf-8")
    assert "duplicate" in _reject("pilot-review", path).casefold()


def test_malformed_or_over_budget_json_is_a_visible_refusal(tmp_path: Path) -> None:
    path = tmp_path / "invalid.json"
    path.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    _reject("pilot-review", path)
    path.write_text("{", encoding="utf-8")
    _reject("pilot-review", path)
    path.write_bytes(b" " * (1024 * 1024 + 1))
    assert "1 MiB" in _reject("pilot-review", path)
