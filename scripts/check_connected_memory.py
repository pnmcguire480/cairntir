"""Prove ordinary memory and Code Mode share evidence across fresh MCP processes.

Run with a local production embedding model. Uses a disposable Cairntir home.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client

import cairntir
from cairntir.config import model_cache_dir


@asynccontextmanager
async def _host(
    home: Path, *, compact: bool = False, host: str = "codex"
) -> AsyncIterator[ClientSession]:
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "cairntir.mcp.server",
            "--host",
            host,
            *(["--code-mode"] if compact else []),
        ],
        cwd=home,
        env={
            "PYTHONPATH": str(Path(cairntir.__file__).resolve().parents[1]),
            "CAIRNTIR_HOME": str(home),
            "FASTEMBED_CACHE_PATH": str(model_cache_dir(create=False).resolve()),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "CAIRNTIR_DISABLE_UPDATE_CHECK": "1",
            "CAIRNTIR_DISABLE_AUTOREGISTER": "1",
            "CAIRNTIR_ENABLE_EMBEDDER_WARMUP": "0",
        },
    )
    async with (
        stdio_client(server) as (reader, writer),
        ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=90)) as client,
    ):
        await client.initialize()
        yield client


async def _call(client: ClientSession, tool: str, **args: Any) -> str:
    result = await client.call_tool("cairntir_" + tool, args)
    if (
        result.isError
        or len(result.content) != 1
        or not isinstance(result.content[0], types.TextContent)
    ):
        raise RuntimeError(f"{tool} failed: {result.content}")
    return result.content[0].text


async def _exercise(home: Path) -> None:
    claim = "Restoring the build cache saves time"
    async with _host(home) as client:
        for i in range(4):
            saved = await _call(
                client,
                "remember",
                wing="demo",
                room="build",
                content=f"Cache trial {i + 1}",
                claim=claim,
                predicted_outcome="Under one minute",
            )
            if f"Stored drawer #{i * 2 + 1} " not in saved:
                raise RuntimeError("Unexpected prediction receipt")
            if i < 3:
                receipt = await _call(
                    client,
                    "settle",
                    drawer_id=i * 2 + 1,
                    observed_outcome=f"{30 + i} seconds",
                    held=True,
                )
        if "3 held" not in receipt:
            raise RuntimeError("The third settlement did not report earlier outcomes")
        if "prior_outcomes" not in await _call(client, "handoff", wing="demo"):
            raise RuntimeError("The pending prediction lost its prior observations")
        if "Repeated claim held" not in await _call(client, "discover_scan", wing="demo"):
            raise RuntimeError("No candidate to review")
    print("PASS   Three scored outcomes, one open prediction, one candidate")

    async with _host(home, compact=True) as client:
        plan = [
            {
                "tool": "cairntir_recall",
                "args": {"query": "Cache trial", "limit": 10},
                "emit": False,
            },
            {"tool": "cairntir_get", "from_step": 0, "where": {"prediction_state": "open"}},
        ]
        response = json.loads(await _call(client, "execute", wing="demo", steps=plan))
        if response["status"] != "complete" or len(response["results"]) != 1:
            raise RuntimeError("Expected one whole result")
        drawer = response["results"][0]["value"]
        if drawer["id"] != 7 or drawer["prior_outcomes"] != {
            "held": 3,
            "failed": 0,
            "recent_observation_ids": [2, 4, 6],
        }:
            raise RuntimeError("Read-only plan disagreed with the original evidence")
    print("PASS   A new read-only process returned the pending trial and its evidence")

    async with _host(home) as client:
        if "Repeated claim held" not in await _call(client, "handoff", wing="demo"):
            raise RuntimeError("Candidate missing on restart")
        await _call(
            client,
            "discovery_transition",
            drawer_id=8,
            state="rejected",
            note="Nonrepresentative sample",
        )
        brief = await _call(client, "handoff", wing="demo")
        if "Repeated claim held" in brief or "prior_outcomes" in brief:
            raise RuntimeError("A withdrawn finding reappeared as active")
        if "Repeated claim held" not in await _call(client, "get", drawer_id=8):
            raise RuntimeError("History disappeared")
    print("PASS   Withdrawal hid the finding and preserved its history")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="cairntir-preview-") as directory:
        asyncio.run(_exercise(Path(directory)))
