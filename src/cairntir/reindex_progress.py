"""Line-oriented reindex status, independent of the model and stored data."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_HEARTBEAT_SECONDS = 15.0


class ReindexProgress:
    """Report phase changes, at most twenty batch milestones, and quiet intervals."""

    def __init__(self, emit: Callable[[str], None]) -> None:
        """Start elapsed time at model preflight."""
        self.phase = ""
        self._start = self._last = time.monotonic()
        self._emit = emit
        self._lock = threading.Lock()
        self._counts = ""
        self._milestone = -1

    def _write(self) -> None:
        self._last = time.monotonic()
        elapsed = self._last - self._start
        self._emit(f"reindex: {self.phase}{self._counts} | elapsed {elapsed:.1f}s")

    def update(self, phase: str, completed: int = 0, total: int = -1) -> None:
        """Count fully staged drawers, never partial chunks or estimated work."""
        with self._lock:
            self._counts = f" {completed}/{total} drawers" if total >= 0 else ""
            milestone = completed * 20 // total if total > 0 else 0
            if phase != self.phase or milestone != self._milestone:
                self.phase = phase
                self._milestone = milestone
                self._write()

    @contextmanager
    def monitor(self) -> Iterator[None]:
        """Keep reporting during slow model calls and stop before returning to the CLI."""
        stop = threading.Event()

        def heartbeat() -> None:
            while not stop.wait(_HEARTBEAT_SECONDS):
                with self._lock:
                    if self.phase and time.monotonic() - self._last >= _HEARTBEAT_SECONDS:
                        self._write()

        thread = threading.Thread(target=heartbeat, name="reindex-progress", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
