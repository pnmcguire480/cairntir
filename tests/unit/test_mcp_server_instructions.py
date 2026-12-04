"""The MCP handshake tells every connected host that saving is explicit.

Kept apart from ``test_mcp_server.py``, which is a frozen acceptance artifact.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from cairntir.hosts import MCP_SERVER_INSTRUCTIONS
from cairntir.mcp.backend import CairntirBackend
from cairntir.mcp.server import _tool_specs, build_server
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore


@pytest.fixture()
def _backend(tmp_path: Path) -> Iterator[CairntirBackend]:
    store = DrawerStore(tmp_path / "mcp.db", HashEmbeddingProvider(dimension=32))
    try:
        yield CairntirBackend(store)
    finally:
        store.close()


def test_server_handshake_tells_every_host_to_save(_backend: CairntirBackend) -> None:
    """A connected host with no policy file must still learn that saving is explicit.

    CLI auto-registration adds the MCP entry without an instruction file, and
    several hosts have no file-backed policy surface at user scope. Before the
    handshake carried instructions, such a host listed the tools, was never
    asked to call ``cairntir_remember``, and the store stayed empty silently.
    """
    options = build_server(_backend).create_initialization_options()

    assert options.instructions == MCP_SERVER_INSTRUCTIONS
    advertised = {spec.name for spec in _tool_specs()}
    for tool in ("cairntir_remember", "cairntir_handoff", "cairntir_recall", "cairntir_get"):
        assert tool in options.instructions
        assert tool in advertised
    # Hosts truncate long server instructions; the full contract stays in
    # MEMORY_POLICY, installed by `cairntir init`.
    assert len(options.instructions) <= 2000
