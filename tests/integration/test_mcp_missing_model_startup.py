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

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from cairntir.mcp.server import _tool_specs


def test_unavailable_server_states_the_fix_before_a_bounded_cause() -> None:
    # Imported here so the process test below fails on older code for its own reason.
    from cairntir.mcp.server import build_unavailable_server

    cause = "synthetic cause. " + "x" * 5000
    options = build_unavailable_server(cause).create_initialization_options()

    assert options.instructions is not None
    # Hosts truncate long instructions: the fix must survive, the cause may not.
    assert len(options.instructions) <= 2000
    assert options.instructions.index("cairntir setup") < options.instructions.index(
        "synthetic cause."
    )
    assert "Nothing was read or saved" in options.instructions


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
    assert {tool.name for tool in listed.tools} == {spec.name for spec in _tool_specs()}
    for result in (saved, read):
        assert result.isError
        text = result.content[0].text
        assert "Cairntir memory is not available" in text
        assert "cairntir setup" in text
