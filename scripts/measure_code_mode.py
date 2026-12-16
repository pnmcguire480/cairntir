"""Compare MCP request and response sizes on a disposable five-drawer store.

Run with `uv run python scripts/measure_code_mode.py`. Counts are Unicode
characters in compact MCP requests and results, excluding initialization,
JSON-RPC framing, client prompts and transport. Cold includes tools/list and
any discovery call. Warm assumes the host already knows the required schemas.
Tool call counts exclude the host's tools/list request.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from mcp import types

from cairntir.impl import DrawerStore, HashEmbeddingProvider
from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.server import build_server
from cairntir.memory.taxonomy import Drawer, Layer

_QUERY = "Which policy applies to the archive?"


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


async def _exchange(server: Any, request: Any) -> tuple[Any, dict[str, int]]:
    result = (await server.request_handlers[type(request)](request)).root
    sizes = {
        "request": _size(request.model_dump(by_alias=True, exclude_none=True)),
        "response": _size(result.model_dump(by_alias=True, exclude_none=True)),
    }
    return result, sizes


async def _call(server: Any, name: str, **args: Any) -> tuple[dict[str, Any], dict[str, int]]:
    request = types.CallToolRequest(params=types.CallToolRequestParams(name=name, arguments=args))
    result, sizes = await _exchange(server, request)
    if result.isError or len(result.content) != 1:
        raise RuntimeError(f"{name} failed or returned unexpected content: {result.content}")
    return json.loads(result.content[0].text), sizes


def _workflow(
    listing: dict[str, int], search: dict[str, int] | None, **execution: dict[str, int]
) -> dict[str, Any]:
    warm = sum(sum(pair.values()) for pair in execution.values())
    return {
        "search": search,
        "execution": execution,
        "warm_chars": warm,
        "cold_chars": sum(listing.values()) + sum((search or {}).values()) + warm,
        "warm_tool_calls": len(execution),
        "cold_tool_calls": len(execution) + int(search is not None),
    }


async def _measure(store: DrawerStore) -> dict[str, Any]:
    backend = CairntirBackend(store)
    direct = build_server(backend)
    compact = build_server(backend, code_mode=True)
    report: dict[str, Any] = {}
    for label, server in (("direct", direct), ("compact", compact)):
        listed, sizes = await _exchange(server, types.ListToolsRequest())
        tools = listed.model_dump(by_alias=True, exclude_none=True)["tools"]
        report[label] = {"tools": len(tools), "definition_chars": _size(tools), "list": sizes}

    # Send the identical ordinary request twice. Disable only intent recognition
    # in the control, leaving the catalog, ranking, envelope and budgets intact.
    request = {
        "wing": "demo",
        "query": "Show me the essential memories about the archive",
        "limit": 5,
        "full_content": 5,
        "budget_chars": 32768,
    }
    with patch("cairntir.mcp.code_mode.infer_selection", return_value=None):
        control, baseline = await _call(direct, "cairntir_recall", **request)
    routed, automatic = await _call(direct, "cairntir_recall", **request)
    target = [hit for hit in control["evidence"] if hit["layer"] == "essential"]
    if (
        len(control["evidence"]) != 5
        or len(target) != 1
        or routed["evidence"] != target
        or routed["status"] != "complete"
        or routed["selection"]["where"] != {"layer": "essential"}
    ):
        raise RuntimeError("Automatic recall did not preserve the exact essential evidence")
    report["automatic"] = {"control": baseline, "routed": automatic}

    hits, recall = await _call(
        direct,
        "cairntir_recall",
        wing="demo",
        query=_QUERY,
        limit=5,
        full_content=5,
        budget_chars=32768,
    )
    if len(hits["evidence"]) != 5:
        raise RuntimeError("Expected all five drawers in direct recall")
    (selected,) = [d for d in hits["evidence"] if d["layer"] == "essential"]
    lookup = {"drawer_id": selected["drawer_id"]}
    drawer, get = await _call(direct, "cairntir_get", **lookup)
    if drawer["room"] != "target" or drawer["metadata"] != {"policy": 3}:
        raise RuntimeError("Direct lookup did not return the target metadata")

    cases = {
        "filter_and_fetch": (
            "recall get",
            [
                {"tool": "cairntir_recall", "args": {"query": _QUERY, "limit": 5}, "emit": False},
                {
                    "tool": "cairntir_get",
                    "from_step": 0,
                    "where": {"layer": "essential"},
                    "take": 1,
                },
            ],
            {"recall": recall, "get": get},
        ),
        "known_id": ("get", [{"tool": "cairntir_get", "args": lookup}], {"get": get}),
    }
    for case, (query, steps, calls) in cases.items():
        found, search = await _call(compact, "cairntir_search", query=query)
        offered = {tool["name"] for tool in found["tools"] if tool["inputSchema"]}
        if not all(step["tool"] in offered for step in steps):
            raise RuntimeError(f"{case} discovery missed a required schema")
        result, execute = await _call(compact, "cairntir_execute", wing="demo", steps=steps)
        if result["status"] != "complete" or [r["value"] for r in result["results"]] != [drawer]:
            raise RuntimeError(f"{case} did not return exactly the same whole drawer")
        report["direct"][case] = _workflow(report["direct"]["list"], None, **calls)
        report["compact"][case] = _workflow(report["compact"]["list"], search, execute=execute)
    return report


def main() -> None:
    """Seed synthetic evidence and compare the same retrievals through both profiles."""
    with (
        TemporaryDirectory() as home,
        patch.dict(os.environ, CAIRNTIR_HOME=home, CAIRNTIR_DISABLE_UPDATE_CHECK="1"),
        DrawerStore(Path(home) / "sample.db", HashEmbeddingProvider()) as store,
    ):
        for number in range(1, 6):
            store.add(
                Drawer(
                    wing="demo",
                    room="target" if number == 3 else f"room-{number}",
                    layer=Layer.ESSENTIAL if number == 3 else Layer.ON_DEMAND,
                    content=(f"Archive policy {number}. " + "Keep the original decision. " * 18)[
                        :500
                    ],
                    metadata={"policy": number},
                )
            )
        print(json.dumps(asyncio.run(_measure(store)), indent=2))


if __name__ == "__main__":
    main()
