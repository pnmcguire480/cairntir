"""A first start without the embedding model must say why, not close the connection.

A new store needs the model before it can be created, and the server never
downloads it. The process used to exit before the handshake, so the host saw
only a closed connection while ``cairntir init`` had reported success.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from cairntir.config import db_path
from cairntir.errors import EmbeddingError
from cairntir.mcp.server import _tool_specs


def test_unavailable_server_keeps_cache_details_out_of_instructions() -> None:
    from cairntir.mcp.server import build_unavailable_server

    cause = "synthetic cause. " + "x" * 5000
    options = build_unavailable_server(cause).create_initialization_options()

    assert options.instructions is not None
    assert "cairntir setup" in options.instructions
    assert "synthetic cause" not in options.instructions
    assert "No memories were read or saved" in options.instructions


async def test_scoped_startup_still_refuses_an_unavailable_store(
    tmp_cairntir_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cairntir.mcp import server

    def reject(*args: object, **kwargs: object) -> None:
        raise EmbeddingError("synthetic model error")

    monkeypatch.setattr("cairntir.access.startup_token", lambda: "synthetic grant")
    monkeypatch.setattr("cairntir.access.validate_startup", lambda *_: None)
    monkeypatch.setattr(server, "DrawerStore", reject)
    with pytest.raises(EmbeddingError, match="synthetic model error"):
        await server._amain()


async def test_first_start_without_a_model_answers_with_the_cause(
    tmp_cairntir_home: Path,
) -> None:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"FASTEMBED_CACHE_PATH", "HF_HUB_OFFLINE", "CAIRNTIR_GRANT"}
    }
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cairntir.mcp.server", "--host", "codex"],
        env=environment,
        cwd=tmp_cairntir_home,
    )
    async with (
        asyncio.timeout(60),
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=30)) as session,
    ):
        initialized = await session.initialize()
        listed = await session.list_tools()
        # Deliberately invalid arguments: the cause must not hide behind a schema error.
        saved = await session.call_tool("cairntir_remember", {})
        read = await session.call_tool("cairntir_handoff", {"wing": "audit"})

    assert initialized.instructions is not None
    assert "not available" in initialized.instructions
    assert not db_path(create=False).exists()
    assert {tool.name for tool in listed.tools} == {spec.name for spec in _tool_specs()}
    for result in (saved, read):
        assert result.isError
        text = result.content[0].text
        assert "Cairntir memory is not available" in text
        assert "cairntir setup" in text
        assert "Cause:" in text
