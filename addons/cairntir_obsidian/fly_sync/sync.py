"""Connect only selected study memories to an owner-only notebook.

Use CAIRNTIR_HOME for the configured store. On Windows, set
CAIRNTIR_FLYPOSTER_HOME to your trusted Flyposter + Agents installation root.
This path is an operating system setting, never supplied by a note or notebook.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from uuid import UUID

HERE = Path(__file__).resolve().parent
if __package__:
    from . import browser
else:
    # The plugin runs this script directly in isolated mode (-I).
    sys.path.insert(0, str(HERE))
    import browser


class GuardError(RuntimeError):
    """Describe a local validation error without revealing the project contents."""


def check(valid, why):
    """Require a local precondition."""
    if not valid:
        raise GuardError(why)


def identifier(raw):
    """Validate a canonical notebook ID."""
    try:
        canonical = str(UUID(raw))
    except (ValueError, AttributeError, TypeError):
        raise GuardError("Invalid notebook ID.") from None
    check(canonical == raw, "Expected a canonical notebook ID.")
    return canonical


def parse_url(raw):
    """Extract a notebook ID only from direct HTTPS notebook links."""
    m = re.fullmatch(
        r"https://notebook(?:lm)?\.google\.com/notebook/([a-fA-F0-9-]{36})/?", raw or ""
    )
    check(m, "Paste the direct URL for a dedicated notebook.")
    return identifier(m[1].lower())


def ensure_browser():
    """Check the local Agents profile and launch it if needed."""
    folder = Path(os.environ.get("CAIRNTIR_FLYPOSTER_HOME", ""))
    check(
        folder.is_absolute()
        and all((folder / name).is_file() for name in ("lib.ps1", "launch.ps1")),
        "Set CAIRNTIR_FLYPOSTER_HOME to your trusted Flyposter installation folder.",
    )
    system = Path(os.environ.get("SYSTEMROOT", ""))
    check(system.is_absolute(), "Flyposter + Agents requires Windows.")
    launcher = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    proc = subprocess.run(  # noqa: S603 - fixed launcher and helper only
        [str(launcher), "-NoProfile", "-NonInteractive", "-File", str(HERE / "ensure.ps1")],
        capture_output=True,
        timeout=30,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    check(proc.stdout.strip() == b"ready", "Flyposter unavailable.")
    return folder


def run(options):
    """Bind the local study to a specific notebook and reconcile it under a lock."""
    wing = options.wing
    check(
        re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}[a-z0-9]", wing)
        and not re.match(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)", wing),
        "Invalid project wing.",
    )
    check(
        "CAIRNTIR_GRANT_FILE" not in os.environ,
        "A restricted session cannot send notebook sources.",
    )
    home = Path(os.environ.get("CAIRNTIR_HOME", ""))
    check(
        home.is_absolute() and (home / "cairntir.db").is_file(),
        "The configured memory store is unavailable.",
    )
    root = home / "notebooks" / wing
    binding = root / "flyposter.json"
    check(root.resolve() == root, "Invalid project path.")
    if options.action == "status" and not root.exists():
        return {"status": "disconnected"}
    check(root.is_dir(), "Select at least one memory first.")
    from cairntir.backups import _file_lock
    from cairntir.notebook_sync import _save
    from cairntir.study import _json, _safe

    lock = root / "flyposter.lock"
    _safe(home / "cairntir.db")
    _safe(lock, missing=True)
    with _file_lock(lock, create=True) as acquired:
        check(acquired, "A sync is already running.")
        _safe(binding, missing=True)
        saved = _json(binding) if binding.exists() else None
        if saved is not None:
            check(
                isinstance(saved, dict)
                and saved.get("wing") == wing
                and saved.get("schema") == "cairntir.flyposter-binding.v1",
                "Wrong notebook binding.",
            )
            book = identifier(saved.get("notebook_id"))
        if options.action == "status":
            return (
                {"status": "connected", "notebook_id": book}
                if saved
                else {"status": "disconnected"}
            )
        if options.action == "connect":
            check(saved is None, "Disconnect before changing notebooks.")
            book = parse_url(options.notebook)
        else:
            check(
                saved and book == identifier(options.expected_notebook), "Notebook binding changed."
            )
            if options.action == "disconnect":
                binding.unlink()
                return {"status": "disconnected", "notebook_id": book}
        from cairntir.memory.embeddings import production_embedding_provider
        from cairntir.memory.store import DrawerStore
        from cairntir.personal_sync import sync_personal
        from cairntir.study import _canonical, check_live_selection, read_study_sources

        study = root / "study"
        snapshot = read_study_sources(study)
        manifest = snapshot["manifest"]
        check(
            manifest["wing"] == wing
            and manifest["notebook_key"] == "lessons"
            and hashlib.sha256(_canonical(manifest)).hexdigest() == options.generation,
            "Study selection changed. Refresh before syncing.",
        )
        if options.action == "connect":
            check(
                any(source["selected"] for source in manifest["sources"]),
                "Select a study memory first.",
            )
        provider = production_embedding_provider()

        def store():
            return DrawerStore(home / "cairntir.db", provider, read_only=True)

        with store() as local:
            check_live_selection(local, manifest)

        def deliver(notebook):
            if options.action == "connect":
                # A previously connected destination can be resumed only with its original journal.
                report = sync_personal(
                    study,
                    browser=notebook,
                    open_store=store,
                    notebook_id=book,
                    expected_generation=options.generation,
                    verify_only=True,
                )
                check(report["status"] in ("changes_needed", "matched"), "Unexpected destination.")
                _save(
                    binding,
                    {"schema": "cairntir.flyposter-binding.v1", "wing": wing, "notebook_id": book},
                )
            report = sync_personal(
                study,
                browser=notebook,
                open_store=store,
                notebook_id=book,
                expected_generation=options.generation,
                verify_only=options.action == "verify",
            )
            summary = {
                key: report[key]
                for key in (
                    "status",
                    "notebook_id",
                    "generation",
                    "created",
                    "retired",
                    "kept",
                    "basis",
                )
            }
            if summary["status"] == "matched":
                _safe(root / "last-matched.json", missing=True)
                _save(root / "last-matched.json", summary)
            return summary

        folder = ensure_browser()
        return asyncio.run(
            browser.run_browser(folder, "https://notebook.google.com/notebook/" + book, deliver)
        )


def arguments():
    """Parse the fixed Workspace command contract."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["connect", "status", "sync", "disconnect", "verify"])
    parser.add_argument("--wing", required=True)
    parser.add_argument("--notebook")
    parser.add_argument("--expected-notebook")
    parser.add_argument("--generation")
    return parser.parse_args()


def safe_error(exc):
    """Report a bounded diagnostic, never a traceback or raw notebook text."""
    if isinstance(exc, BaseExceptionGroup):
        return safe_error(exc.exceptions[0])
    if isinstance(exc, (GuardError, browser.BrowserError)):
        return str(exc)
    if isinstance(exc, subprocess.SubprocessError):
        return "Open Flyposter + Agents, then retry."
    return "Sync unconfirmed. Refresh the project and check the dedicated notebook before retrying."


if __name__ == "__main__":
    try:
        result = run(arguments())
    except Exception as exc:  # noqa: BLE001 - redact errors at the plugin boundary
        print(json.dumps({"status": "error", "error": safe_error(exc)}))
        sys.exit(1)
    print(json.dumps(result))
