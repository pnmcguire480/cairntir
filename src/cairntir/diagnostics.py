"""Best-effort tracing shared by the embedder and MCP transport."""

from __future__ import annotations

import os
from datetime import UTC, datetime

from cairntir.config import cairntir_home


def trace(message: str) -> None:
    """Keep both components on one timeline even when the host captures stderr."""
    try:
        log_path = cairntir_home() / "mcp.log"
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} pid={os.getpid()} {message}\n")
    except OSError:
        # A read-only home must not turn diagnostics into a failed request.
        return
