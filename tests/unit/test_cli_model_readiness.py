"""`setup` and `init` say so when the embedding model is not usable.

A new store cannot be created without the model. `setup` used to stop with a
traceback after hosts were already registered, and `init` reported success for
a server that would then fail at its first start.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import cairntir.cli as cli
from cairntir.cli import app
from cairntir.errors import EmbeddingError
from cairntir.memory.embeddings import HashEmbeddingProvider

runner = CliRunner()
CAUSE = "embedding asset escapes its model directory: onnx/model.onnx"


class _UnavailableProvider:
    @property
    def dimension(self) -> int:
        raise EmbeddingError(CAUSE)

    @property
    def embedding_space_id(self) -> str:
        raise EmbeddingError(CAUSE)

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise EmbeddingError(CAUSE)


@pytest.fixture()
def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CAIRNTIR_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_init_warns_when_the_model_is_unavailable(
    _project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "production_embedding_provider", _UnavailableProvider)

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 0, result.output
    assert json.loads((_project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "registered cairntir" in result.stdout
    assert "embedding model is not available yet" in result.stderr
    assert CAUSE in result.stderr
    assert "cairntir setup" in result.stderr


def test_init_reports_an_unusable_home_as_the_cause(
    _project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairntir.errors import ConfigError

    def _provider() -> object:
        raise ConfigError("CAIRNTIR_HOME must be an absolute path")

    monkeypatch.setattr(cli, "production_embedding_provider", _provider)

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 0, result.output
    assert "CAIRNTIR_HOME must be an absolute path" in result.stderr
    assert "restart the configured agent host" in result.output


def test_init_is_quiet_when_the_model_is_ready(
    _project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "production_embedding_provider", lambda: HashEmbeddingProvider(dimension=384)
    )

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 0, result.output
    assert "embedding model" not in result.stderr


def test_setup_reports_an_unavailable_model_without_a_traceback(
    _project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "production_embedding_provider", _UnavailableProvider)
    monkeypatch.setattr(cli, "_setup_wire_user_hosts", lambda **_: None)

    result = runner.invoke(app, ["setup", "--yes"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "[6/8]" in result.output
    assert "the embedding model is unavailable" in result.output
    assert CAUSE in result.output
    assert "run `cairntir setup` again" in result.output
    assert "[7/8]" not in result.output
    assert "Local store check passed" not in result.output
