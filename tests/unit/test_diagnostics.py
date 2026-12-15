"""Embedding diagnostics must work before any MCP transport is loaded."""

import os
import subprocess
import sys

from cairntir.diagnostics import trace


def test_embedding_uses_shared_log_without_importing_server(tmp_cairntir_home):
    script = """
import sys
from cairntir.memory.embeddings import _embed_trace
_embed_trace("probe")
assert "cairntir.mcp.server" not in sys.modules
"""
    subprocess.run(  # noqa: S603 - fixed interpreter and test program, no external input
        [sys.executable, "-c", script],
        env={**os.environ, "CAIRNTIR_HOME": str(tmp_cairntir_home)},
        check=True,
        timeout=30,
    )
    trace("ready")
    lines = (tmp_cairntir_home / "mcp.log").read_text(encoding="utf-8").splitlines()
    assert lines[-2].endswith(" embed: probe")
    assert lines[-1].endswith(f" pid={os.getpid()} ready")


def test_unwritable_log_cannot_break_an_embedding_request(tmp_cairntir_home):
    (tmp_cairntir_home / "mcp.log").mkdir()
    trace("unwritable")
