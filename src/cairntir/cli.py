"""Cairntir's host-neutral memory, reasoning, learning, and setup CLI."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, cast

import typer

from cairntir import __version__
from cairntir import backups as store_backups
from cairntir.config import cairntir_home, db_path, model_cache_dir
from cairntir.cost import measure as measure_cost
from cairntir.cost import render as render_cost
from cairntir.cost import run_context_demo
from cairntir.errors import (
    BackupError,
    CairntirError,
    ConfigError,
    EmbeddingError,
    MCPError,
    MemoryStoreError,
    ProjectionError,
)
from cairntir.handoff import DEFAULT_BUDGET_CHARS
from cairntir.hosts import (
    CURSOR_USER_RULE_PASTE_HINT,
    MEMORY_POLICY,
    POLICY_BEGIN_MARKER,
    POLICY_END_MARKER,
    SUPPORTED_HOSTS,
    TRANSCRIPT_HOSTS,
    HostConfigurationError,
    HostName,
    HostScope,
    claude_user_policy_notice,
    configure_host,
    inspect_host,
    upsert_marked_policy,
)
from cairntir.ideation_workflow import app as ideation_app
from cairntir.memory.embeddings import (
    PRODUCTION_MODEL,
    embedding_space_id,
    production_embedding_provider,
)
from cairntir.memory.store import (
    SCHEMA_VERSION,
    DrawerStore,
    inspect_database_integrity,
    inspect_embedding_space,
    inspect_wing_counts,
    reindex_database,
)
from cairntir.memory.taxonomy import Drawer
from cairntir.portable import export_drawers, import_drawers
from cairntir.provenance import TrustLevel, WriteProvenance
from cairntir.register import clear_checkpoint, ensure_registered
from cairntir.reindex_progress import ReindexProgress
from cairntir.transcript import (
    DEFAULT_MAX_REQUESTS,
    DEFAULT_RECOVERY_BUDGET_CHARS,
    RecoveredRequest,
    RecoveryContext,
    RecoveryReport,
    recover_transcript,
    render_recovery_report,
    store_recovered_request,
)
from cairntir.update import maybe_check_in_background, pending_update_banner

if TYPE_CHECKING:
    from cairntir.mcp.backend import CairntirBackend


def _configure_windows_stdio() -> None:
    """Keep Unicode CLI output safe when Windows redirects through cp1252.

    Typer renders help before invoking the root callback, so this boundary
    must run while the console-script module is imported. Test runners replace
    stdout/stderr with in-memory streams, which are intentionally left alone.
    """
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")


_configure_windows_stdio()

app = typer.Typer(
    name="cairntir",
    help="Host-neutral memory-first reasoning layer. Kills cross-chat AI amnesia.",
    no_args_is_help=False,
    add_completion=False,
)

app.add_typer(ideation_app, name="ideation")

question_app = typer.Typer(
    help="Record and resolve evidence-linked questions.", no_args_is_help=True
)
app.add_typer(question_app, name="question")

backup_app = typer.Typer(
    help="Configure and inspect verified SQLite backups.", no_args_is_help=True
)
app.add_typer(backup_app, name="backup")

dream_app = typer.Typer(help="Inspect and run the opt-in local Dream pilot.", no_args_is_help=True)
app.add_typer(dream_app, name="dream")

practice_review_app = typer.Typer(
    help="Schedule evidence-backed advisory practice reviews.", no_args_is_help=True
)
app.add_typer(practice_review_app, name="practice-review")

audience_app = typer.Typer(
    help="Confirm an audience and carry it into a specification.", no_args_is_help=True
)
app.add_typer(audience_app, name="audience")

claim_test_app = typer.Typer(
    help="Send a Crucible claim to a separate test author and execute the tests.",
    no_args_is_help=True,
)
app.add_typer(claim_test_app, name="claim-test")


def _dream_output(action: Callable[[], dict[str, Any]]) -> None:
    from cairntir.dream import DreamError

    try:
        result = action()
    except (DreamError, CairntirError, sqlite3.Error, OSError) as exc:
        typer.echo(f"cairntir: Dream failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@dream_app.command("enable")
def dream_enable(
    scope: str = typer.Option(..., "--scope"),
    model: str = typer.Option(..., "--model"),
    endpoint: str = typer.Option(..., "--endpoint"),
) -> None:
    """Opt in to one local model and local memory scope."""
    from cairntir.dream import enable

    _dream_output(
        lambda: enable(
            db_path(create=False),
            scope=scope,
            model=model,
            endpoint=endpoint,
            provider_factory=production_embedding_provider,
        )
    )


@dream_app.command("status")
def dream_status() -> None:
    """Inspect Dream without creating a disabled store."""
    from cairntir.dream import status

    _dream_output(
        lambda: status(db_path(create=False), provider_factory=production_embedding_provider)
    )


@dream_app.command("tick")
def dream_tick(
    max_wings: int = typer.Option(1, "--max-wings"),
    timeout_seconds: int = typer.Option(5, "--timeout-seconds"),
) -> None:
    """Process at most one wing and one bounded local model request."""
    from cairntir.dream import tick

    _dream_output(
        lambda: tick(
            db_path(create=False),
            provider_factory=production_embedding_provider,
            max_wings=max_wings,
            timeout_seconds=timeout_seconds,
        )
    )


@dream_app.command("configure")
def dream_configure(
    poll_seconds: float | None = typer.Option(None, "--poll-seconds"),
    review_seconds: float | None = typer.Option(None, "--review-seconds"),
    retry_seconds: float | None = typer.Option(None, "--retry-seconds"),
    inference_seconds: float | None = typer.Option(None, "--inference-seconds"),
    max_calls: int | None = typer.Option(None, "--max-calls"),
    window_seconds: float | None = typer.Option(None, "--window-seconds"),
    max_pending: int | None = typer.Option(None, "--max-pending"),
    exclude_wing: Annotated[list[str] | None, typer.Option("--exclude-wing")] = None,
    clear_excluded_wings: bool = typer.Option(False, "--clear-excluded-wings"),
) -> None:
    """Configure autonomous scheduling without implicitly enabling Dream."""
    from cairntir.dream import DreamError
    from cairntir.dream_controller import configure

    changes = {
        key: value
        for key, value in {
            "poll_seconds": poll_seconds,
            "review_seconds": review_seconds,
            "retry_seconds": retry_seconds,
            "inference_seconds": inference_seconds,
            "max_calls": max_calls,
            "window_seconds": window_seconds,
            "max_pending": max_pending,
        }.items()
        if value is not None
    }

    def apply() -> dict[str, Any]:
        if clear_excluded_wings and exclude_wing:
            raise DreamError("Cannot clear and supply excluded wings together")
        settings: dict[str, Any] = dict(changes)
        if clear_excluded_wings or exclude_wing:
            settings["exclude_wings"] = exclude_wing or []
        return configure(db_path(create=False), **settings)

    _dream_output(apply)


@dream_app.command("start")
def dream_start() -> None:
    """Start one detached controller for the selected store."""
    from cairntir.dream_controller import start

    _dream_output(lambda: start(db_path(create=False)))


@dream_app.command("run")
def dream_run() -> None:
    """Run the controller in the foreground until stopped."""
    from cairntir.dream_controller import run

    _dream_output(lambda: run(db_path(create=False), production_embedding_provider))


@dream_app.command("stop")
def dream_stop() -> None:
    """Stop scheduling and drain the bounded inference process."""
    from cairntir.dream_controller import stop

    _dream_output(lambda: stop(db_path(create=False)))


@dream_app.command("receipts")
def dream_receipts(limit: int = typer.Option(100, "--limit")) -> None:
    """Read finished controller attempts in chronological order."""
    from cairntir.dream_controller import receipts

    _dream_output(lambda: receipts(db_path(create=False), limit))


@dream_app.command("candidate")
def dream_candidate(candidate_id: str) -> None:
    """Read a pending proposal without promoting it into ordinary memory."""
    from cairntir.dream import candidate

    _dream_output(lambda: candidate(db_path(create=False), candidate_id))


def _backup_output(action: Callable[[], dict[str, Any]]) -> None:
    try:
        result = action()
    except BackupError as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@backup_app.command("configure")
def backup_configure(
    destination: Path,
    interval_hours: float = typer.Option(12, "--interval-hours"),
) -> None:
    """Enable backups to DESTINATION with a default 12-hour interval."""
    _backup_output(
        lambda: store_backups.configure(
            db_path(create=False), destination, interval_hours=interval_hours
        )
    )


@backup_app.command("run")
def backup_run() -> None:
    """Create a verified backup now, regardless of the configured interval."""
    _backup_output(lambda: store_backups.run(db_path(create=False)))


@backup_app.command("status")
def backup_status() -> None:
    """Inspect backup configuration and recovery points without creating files."""
    _backup_output(lambda: store_backups.status(db_path(create=False)))


@backup_app.command("disable")
def backup_disable() -> None:
    """Disable automatic backups while preserving existing recovery points."""
    _backup_output(lambda: store_backups.disable(db_path(create=False)))


def _backend(
    *,
    recovery_context: RecoveryContext | None = None,
    read_only: bool = False,
    close_with: typer.Context | None = None,
) -> CairntirBackend:
    """Open the on-disk drawer store and wrap it in a backend.

    Every production entry point uses the same provider factory. Equal
    dimensions do not make two embedding spaces compatible.
    """
    from cairntir.mcp.backend import CairntirBackend

    store = _open_store(read_only=True) if read_only else _open_store()
    if close_with is not None:
        close_with.call_on_close(store.close)
    return CairntirBackend(store, recovery_context=recovery_context)


def _open_store(
    path: Path | None = None,
    *,
    capture_path: str = "cli",
    read_only: bool = False,
) -> DrawerStore:
    from cairntir.access import bind_grant

    store = DrawerStore(
        path or (db_path(create=False) if read_only else db_path()),
        production_embedding_provider(),
        read_only=read_only,
        automatic_backups=not read_only and _startup_grant is None and path is None,
        provenance=WriteProvenance.create(
            host="cli",
            capture_path=capture_path,
            trust=TrustLevel.USER_ASSERTED,
        ),
    )
    if _startup_grant is not None:
        try:
            # The facade implements permitted store operations and denies every other access.
            store = cast(DrawerStore, bind_grant(store, _startup_grant))
        except BaseException:
            store.close()
            raise
    return store


_startup_grant: str | None = None


def _self_heal_registration() -> None:
    """Ensure the user-scope MCP entry and say when its memory policy is missing.

    Auto-registration connects Claude Code to the server but never writes an
    instruction file. Left unsaid, the host sees the tools, is never asked to
    save, and the store stays empty with no error. The notice is printed only
    when this call registered or first confirmed the entry, so the checkpoint
    fast path stays silent.
    """
    if ensure_registered() not in {"registered", "present"}:
        return
    try:
        notice = claude_user_policy_notice(Path.home())
    except (OSError, RuntimeError) as exc:
        typer.echo(
            f"cairntir: could not check the Claude memory policy: {type(exc).__name__}: {exc}",
            err=True,
        )
        return
    if notice is not None:
        typer.echo(notice, err=True)


@app.callback(invoke_without_command=True)
def _root(ctx: typer.Context) -> None:
    """Show a one-line status banner when invoked with no subcommand.

    Owner commands may perform the existing registration and update checks.
    Read-only diagnostics and continuity commands skip those side effects;
    cached registration or update state is not a live host observation.
    """
    from cairntir.access import AccessDenied, startup_token, validate_startup

    global _startup_grant
    if ctx.invoked_subcommand in {"managed", "codex-managed", "claude-session-start"}:
        return
    _startup_grant = startup_token()
    if _startup_grant is not None:
        validate_startup(db_path(create=False), _startup_grant)
        if ctx.invoked_subcommand not in {
            "get",
            "recall",
            "handoff",
            "checkpoint",
            "cross-recall",
            "recall-for-change",
            "anchor",
            "hotfix",
            "discover",
            "discovery-transition",
            "discoveries",
            "learning-log",
            "obsidian-project",
            "discover-scan",
            "calibration",
            "export",
            "study-export",
            "study-curate",
            "study-deliver",
            "import",
        }:
            raise AccessDenied("access denied: restricted session: administrative command denied")
        return
    if ctx.invoked_subcommand in {
        "handoff",
        "checkpoint",
        "context-demo",
        "backup",
        "doctor",
        "status",
        "version",
        "obsidian-sync",
        "obsidian-project",
        "question",
        "dream",
        "practice-review",
        "study-export",
        "study-curate",
        "study-deliver",
        "study-check",
        "study-sync",
        "study-code",
        "study-answer",
        "pilot-review",
        "ideation",
    }:
        return
    # Best-effort self-heal for commands not excluded above. Once
    # cairntir is installed, these commands check the user-scope
    # MCP entry. Uninstalling the package removes the
    # ``cairntir-mcp`` console script and Claude Code surfaces the
    # missing command — the FALSE state is visible by construction.
    _self_heal_registration()
    # Spawn the background PyPI check so the next invocation sees the
    # latest-version cache. The current process prints whatever the
    # previous check already wrote.
    maybe_check_in_background()

    if ctx.invoked_subcommand is not None:
        ctx.call_on_close(_print_update_banner)
        return
    home = cairntir_home()
    typer.echo(f"cairntir {__version__}  home={home}")
    typer.echo("commands: status · doctor · recall · get · discoveries · learning-log")
    _print_update_banner()


def _print_update_banner() -> None:
    """Print the pending-update banner, if any. Always safe to call."""
    banner = pending_update_banner()
    if banner is not None:
        typer.echo(banner)


@app.command()
def version() -> None:
    """Print the Cairntir version."""
    typer.echo(f"cairntir {__version__}")


@app.command()
def status() -> None:
    """Inspect the store location and counts without migrating or writing it."""
    home = cairntir_home(create=False)
    path = db_path(create=False)
    typer.echo(f"cairntir {__version__}")
    typer.echo(f"home: {home}")
    typer.echo(f"db:   {path}")
    typer.echo("live connection: unverified (store inspection does not contact an agent host)")
    if not path.exists():
        typer.echo("store: missing (not yet initialized here); check the intended store path")
        return
    typer.echo(
        "index readiness: unverified (counts do not assess embeddings; use doctor for metadata)"
    )
    try:
        counts = inspect_wing_counts(path)
    except MemoryStoreError as exc:
        typer.echo(f"cairntir: status failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    # A GROUP BY, not a capped scan. `cairntir status` exists to report how
    # much is in the store; counting the newest ten thousand and printing the
    # result as the total made it wrong on exactly the stores big enough to
    # need the command.
    if not counts:
        typer.echo("store: empty")
        return
    typer.echo(f"wings: {len(counts)}  drawers: {sum(counts.values())}")
    for wing, count in sorted(counts.items()):
        typer.echo(f"  {wing}  ({count} drawers)")


@app.command()
def doctor(
    gate: bool = typer.Option(
        False,
        "--gate",
        help=(
            "Also run the store-integrity and vault-drift gates. Exits 1 on "
            "damage or drift; skips loudly when there is no store to gate."
        ),
    ),
    vault: Path | None = typer.Option(  # noqa: B008 — Typer declares options at import time
        None,
        "--vault",
        envvar="CAIRNTIR_VAULT",
        help="Vault for the --gate drift check. Defaults to $CAIRNTIR_VAULT.",
    ),
) -> None:
    """Inspect semantic-index and agent-host wiring without modifying either."""
    path = db_path(create=False)
    typer.echo(
        "live connection: unverified (not probed; configuration and prior receipts "
        "do not verify a current host connection)"
    )
    if gate and not path.exists():
        # A gate that runs where its subject does not exist advertises
        # protection it cannot provide. Without a store there is nothing to
        # gate — say so loudly and pass, so pre-commit stays usable on a
        # fresh clone while failing hard wherever the bank actually lives.
        typer.echo(
            f"SKIP: no store at {path} -- the gate runs where the data lives; nothing to gate here."
        )
        raise typer.Exit()
    if not path.exists():
        typer.echo(f"store: missing at {path}; store health is unverified.")
        typer.echo("Check the intended store path before initializing a new store.")
        raise typer.Exit(code=1)
    provider = production_embedding_provider()
    try:
        report = inspect_embedding_space(path, provider)
    except MemoryStoreError as exc:
        typer.echo(f"cairntir: doctor failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"db:                 {path}")
    typer.echo(f"state:              {report.state}")
    typer.echo(f"active space:       {report.current_space_id}")
    typer.echo(f"stored space:       {report.stored_space_id or '(unknown)'}")
    typer.echo(f"stored dimension:   {report.stored_dimension or '(unknown)'}")
    typer.echo(f"vector dimension:   {report.vector_dimension or '(unknown)'}")
    typer.echo(f"index generation:   {report.generation or '(unknown)'}")
    typer.echo(f"drawers / vectors:  {report.drawer_count} / {report.vector_count}")
    typer.echo(f"detail:             {report.detail}")
    typer.echo("Index inspection checks stored metadata; semantic retrieval is not tested.")
    try:
        integrity = inspect_database_integrity(path)
    except MemoryStoreError as exc:
        typer.echo(f"cairntir: integrity check failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"sqlite integrity:   {'ok' if integrity.ok else 'FAILED'}")
    typer.echo(f"foreign-key errors: {integrity.foreign_key_violations}")
    typer.echo(f"workflows started:  {integrity.started_workflows}")
    typer.echo(f"workflows failed:   {integrity.failed_workflows}")
    if not integrity.ok:
        raise typer.Exit(code=1)
    if not report.verified:
        typer.echo("semantic reads and writes are disabled until `cairntir reindex` succeeds.")
        if gate:
            _run_gate(path, vault, semantic_failed=True)
        raise typer.Exit(code=1)

    typer.echo()
    typer.echo("agent hosts (read-only):")
    for scope in ("user", "project"):
        for host in SUPPORTED_HOSTS:
            status = inspect_host(
                host,
                scope=scope,
                root=Path.cwd(),
                home=Path.home(),
            )
            mcp = (
                "unknown"
                if status.mcp_configured is None
                else "configured"
                if status.mcp_configured
                else "missing"
            )
            policy = (
                "manual"
                if status.policy_configured is None
                else "configured"
                if status.policy_configured
                else "missing"
            )
            typer.echo(f"  {scope:7} {host:7} MCP={mcp:10} policy={policy}; live=unverified")
            if not status.mcp_configured:
                typer.echo(f"           MCP: {status.mcp_detail}")
            if not status.policy_configured:
                typer.echo(f"           policy: {status.policy_detail}")

    if gate:
        _run_gate(path, vault)


def _run_gate(path: Path, vault: Path | None, *, semantic_failed: bool = False) -> None:
    """The ``doctor --gate`` half: store integrity and vault drift.

    Runs the same five rules as ``scripts/check_store_health.py`` — one
    implementation in :mod:`cairntir.health`, so the script and the gate
    agree by construction — and then the vault drift check that
    ``vault-sync --check`` performs. A check that runs where its subject
    does not exist is worse than no check; this function is the answer to
    "where does it run instead" — here, beside the data.
    """
    import sqlite3

    from cairntir.health import store_health

    typer.echo()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        health = store_health(conn)
    finally:
        conn.close()

    failed = semantic_failed
    if health.drawer_count == 0:
        typer.echo("store gate: SKIP: store is empty -- nothing to gate.")
    else:
        typer.echo(f"store gate: {health.drawer_count} drawers, {health.anchored_count} anchored")
        if health.failures:
            failed = True
            for failure in health.failures:
                typer.echo(f"  FAIL: {failure}")
        else:
            typer.echo("  store is whole.")

    if semantic_failed and vault is not None:
        typer.echo("vault gate: SKIP: semantic store verification failed.")
    elif vault is None:
        typer.echo(
            "vault gate: SKIP: no vault given (pass --vault or set "
            "CAIRNTIR_VAULT) -- drift not checked."
        )
    else:
        from cairntir.vault import (
            VaultSyncError,
            plan_sync,
            render_plan,
            resolve_vault,
        )

        try:
            resolved = resolve_vault(vault)
        except VaultSyncError as exc:
            typer.echo(f"cairntir: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        store = _open_store(capture_path="cli.doctor-gate")
        try:
            try:
                plan = plan_sync(store, resolved)
            except (MemoryStoreError, VaultSyncError) as exc:
                typer.echo(f"cairntir: {exc}", err=True)
                raise typer.Exit(code=1) from exc
        finally:
            store.close()
        typer.echo(render_plan(plan, check=True))
        if plan.has_drift:
            failed = True

    if failed:
        typer.echo(
            "\ngate: FAIL -- repair before committing; the gate only runs "
            "where the data lives, so this is real.",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo("\ngate: ok")


@app.command()
def reindex(
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm the explicit semantic-index rebuild without prompting.",
    ),
    backup: Path | None = typer.Option(  # noqa: B008
        None,
        "--backup",
        help="Backup path. Defaults to a timestamped sibling of the database.",
    ),
    batch_size: int = typer.Option(64, "--batch-size", min=1),
) -> None:
    """Back up the store, rebuild every vector, and stamp its embedding identity."""
    path = db_path()
    if not path.exists():
        typer.echo(f"cairntir: {path} does not exist.", err=True)
        raise typer.Exit(code=1)

    # Preflight: load the model *before* touching the store. A reindex stamps
    # the store to the provider's vector space, and `_require_embedding_space`
    # gates both add() and search() on that stamp — so stamping a space whose
    # model cannot be loaded again fails the store closed for reads *and*
    # writes, and the resulting error tells the user to run reindex, which is
    # what did it. Failing here costs nothing; failing after the swap strands
    # the store. The cache is echoed because a mismatch between this shell's
    # cache and the MCP server's was the original mechanism.
    cache = model_cache_dir()
    typer.echo(f"model cache: {cache}")
    progress = ReindexProgress(lambda line: typer.echo(line, err=True))
    try:
        with progress.monitor():
            progress.update("preflight / model loading")
            provider = production_embedding_provider()
            dimension = provider.dimension
    except EmbeddingError as exc:
        typer.echo(f"cairntir: reindex preflight failed: {exc}", err=True)
        typer.echo(
            "cairntir: the store was NOT modified. Resolve the model above, then retry.",
            err=True,
        )
        raise typer.Exit(code=1) from exc
    typer.echo(f"model:       {embedding_space_id(provider)} (dim {dimension})")

    try:
        with progress.monitor():
            progress.update("inspection")
            before = inspect_embedding_space(path, provider)
    except MemoryStoreError as exc:
        typer.echo(f"cairntir: reindex inspection failed: {exc}", err=True)
        typer.echo("cairntir: check the store with 'cairntir doctor' before retrying.", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"current state: {before.state} — {before.detail}")
    if not yes and not typer.confirm(
        f"Back up and re-embed all {before.drawer_count} drawers?",
        default=False,
    ):
        typer.echo("reindex cancelled; no changes made.")
        raise typer.Exit()

    if backup is None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")
    try:
        with progress.monitor():
            progress.update("maintenance")
            result = reindex_database(
                path, provider, batch_size=batch_size, backup=backup, progress=progress.update
            )
    except (EmbeddingError, MemoryStoreError, ValueError) as exc:
        typer.echo(f"cairntir: reindex failed: {exc}", err=True)
        typer.echo(
            f"cairntir: failed during {progress.phase}. Keep any backup, resolve the "
            "error and retry with a new backup path.",
            err=True,
        )
        raise typer.Exit(code=1) from exc

    progress.update("complete")
    typer.echo(f"backup:      {backup}")
    typer.echo(f"drawers:     {result.drawer_count}")
    typer.echo(f"dimension:   {result.dimension}")
    typer.echo(f"space:       {result.space_id}")
    typer.echo(f"generation:  {result.generation}")


@app.command()
def recall(
    query: str,
    wing: str | None = typer.Option(None, "--wing", "-w", help="Scope to a wing (project)."),
    room: str | None = typer.Option(None, "--room", "-r", help="Scope to a room (topic)."),
    limit: int = typer.Option(10, "--limit", "-n", help="Max results to return."),
) -> None:
    """Search stored drawers by semantic query."""
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to recall.", err=True)
        raise typer.Exit(code=1)
    backend = _backend()
    typer.echo(backend.recall(query=query, wing=wing, room=room, limit=limit))


@app.command("get")
def get_cmd(drawer_id: int) -> None:
    """Print one complete, verbatim drawer as structured JSON."""
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to fetch.", err=True)
        raise typer.Exit(code=1)
    backend = _backend()
    try:
        typer.echo(backend.get(drawer_id=drawer_id))
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("hotfix")
def hotfix_cmd(
    action: str,
    wing: str = typer.Option(..., "--wing", "-w", help="Project wing."),
    case_id: str | None = typer.Option(None, "--case-id", help="Existing hotfix case id."),
    payload: str = typer.Option("{}", "--payload", help="Action payload as a JSON object."),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Stable retry key required by every mutating action.",
    ),
) -> None:
    """Advance or inspect one bounded, append-only hotfix case."""
    if not db_path().exists():
        typer.echo("cairntir: no store yet — run `cairntir setup` first.", err=True)
        raise typer.Exit(code=1)
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as exc:
        typer.echo(f"cairntir: --payload is not valid JSON: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if not isinstance(decoded, dict):
        typer.echo("cairntir: --payload must decode to a JSON object", err=True)
        raise typer.Exit(code=1)
    try:
        rendered = _backend().hotfix(
            action=action,
            wing=wing,
            payload=decoded,
            case_id=case_id,
            idempotency_key=idempotency_key,
        )
    except CairntirError as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(rendered)


@app.command("anchor")
def anchor_cmd(
    drawer_id: int,
    path: list[str] | None = typer.Option(  # noqa: B008 — Typer declares options at import time
        None, "--path", "-p", help="Repo-relative code path. Repeat for several."
    ),
    symbol: str | None = typer.Option(
        None, "--symbol", "-s", help="Optional function/class name, applied to every --path."
    ),
    repair: bool = typer.Option(
        False,
        "--repair",
        help="Rewrite this drawer's legacy string anchors into object form. Takes no --path.",
    ),
) -> None:
    """Attach structural anchors to an existing drawer, or repair broken ones.

    Anchored drawers surface from `cairntir recall-for-change` when those
    files change. New drawers can carry anchors at write time; this is the
    retroactive path for a corpus written before anchors existed.

    Append-only: existing anchors are kept, duplicates collapse, and the
    drawer's verbatim content is never touched.

    `--repair` handles drawers written with the legacy `["a.py", "b.py"]`
    shape, which the reader treats as malformed. Plain `--path` cannot fix
    those: it validates the merged list, so it refuses on the existing bad
    entries before it can append.
    """
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to anchor.", err=True)
        raise typer.Exit(code=1)
    paths = path or []
    if repair and paths:
        typer.echo(
            "cairntir: --repair rewrites the anchors already on the drawer and takes "
            "no --path. Run the two as separate commands.",
            err=True,
        )
        raise typer.Exit(code=1)
    if not repair and not paths:
        typer.echo("cairntir: give --path at least once, or --repair.", err=True)
        raise typer.Exit(code=1)
    try:
        if repair:
            merged = _open_store().repair_anchors(drawer_id)
        else:
            entries: list[dict[str, Any]] = []
            for raw in paths:
                entry: dict[str, Any] = {"path": raw}
                if symbol:
                    entry["symbol"] = symbol
                entries.append(entry)
            merged = _open_store().add_anchors(drawer_id, entries)
    except MemoryStoreError as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Drawer #{drawer_id} now carries {len(merged)} anchor(s):")
    for item in merged:
        label = item["path"] if not item.get("symbol") else f"{item['path']}:{item['symbol']}"
        typer.echo(f"  {label}")


@app.command("recall-for-change")
def recall_for_change_cmd(
    files: list[str],
    wing: str | None = typer.Option(None, "--wing", "-w", help="Scope to a wing (project)."),
    limit: int = typer.Option(20, "--limit", "-n", help="Max results to return."),
) -> None:
    """Surface drawers anchored to the files a change touches.

    Structural recall: answers the question you did not think to ask. Only
    drawers carrying anchors participate, so empty output means nothing was
    ever written about those files.
    """
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to recall.", err=True)
        raise typer.Exit(code=1)
    backend = _backend()
    try:
        typer.echo(backend.recall_for_change(files=files, wing=wing, limit=limit))
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("handoff")
def handoff_cmd(
    ctx: typer.Context,
    wing: str,
    budget: int = typer.Option(
        DEFAULT_BUDGET_CHARS,
        "--budget",
        "-b",
        help="Character ceiling: drawer content normally, full response with --task.",
    ),
    file: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--file",
        "-f",
        help="A path you are about to change. Repeat for several.",
    ),
    max_deltas: int = typer.Option(
        8, "--deltas", help="How many recent session drawers to consider."
    ),
    task: str | None = typer.Option(
        None, "--task", help="Select current relevant evidence for this task as bounded JSON."
    ),
    candidate_limit: int | None = typer.Option(
        None, "--candidate-limit", help="Optional task scan ceiling, disclosed in receipts."
    ),
    resume: bool = typer.Option(False, "--resume", help="Resume a saved task without rebriefing."),
    task_id: str | None = typer.Option(
        None, "--task-id", help="Resume this saved task instead of discovering active tasks."
    ),
    recover_from: str | None = typer.Option(
        None,
        "--recover-from",
        help="Opt in to transcript recovery from claude, codex, cursor, or qwen.",
    ),
    recovery_budget: int = typer.Option(
        DEFAULT_RECOVERY_BUDGET_CHARS,
        "--recovery-budget",
        help="Separate character budget for whole recovered messages.",
    ),
) -> None:
    """Compose one bounded brief for a wing — the replacement for HANDOFF.md.

    Where `session-start` lists what exists as truncated stubs, this returns
    what you need to start working, as whole drawers under a hard budget.
    Anything that does not fit is named with its id and size so you can
    fetch exactly what you want with `cairntir get`.

    The default drawer-only path is deterministic. Opt-in transcript recovery
    reflects changes in the host-owned transcript tail.
    """
    read_only = task is not None or resume or task_id is not None
    if not read_only:
        _self_heal_registration()
        maybe_check_in_background()
        ctx.call_on_close(_print_update_banner)
    if not (db_path(create=False) if read_only else db_path()).exists():
        typer.echo("cairntir: no store yet — nothing to hand off.", err=True)
        raise typer.Exit(code=1)
    try:
        recovery_context = _cli_recovery_context(recover_from) if recover_from else None
        typer.echo(
            _backend(
                recovery_context=recovery_context,
                read_only=read_only,
                close_with=ctx,
            ).handoff(
                wing=wing,
                budget_chars=budget,
                files=list(file) if file else None,
                max_deltas=max_deltas,
                recover_transcripts=recovery_context is not None,
                recovery_budget_chars=recovery_budget,
                task=task,
                candidate_limit=candidate_limit,
                resume=resume,
                task_id=task_id,
            )
        )
    except CairntirError as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("checkpoint")
def checkpoint_cmd(
    ctx: typer.Context,
    wing: str,
    room: str = typer.Option("tasks", "--room", help="Room containing this task's checkpoints."),
    input_file: Path = typer.Option(  # noqa: B008
        ..., "--input", help="UTF-8 JSON file with content, checkpoint, and optional model."
    ),
) -> None:
    """Persist an acknowledged task checkpoint for another host to resume."""
    try:
        payload = json.loads(input_file.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or set(payload) - {"content", "checkpoint", "model"}
            or not {"content", "checkpoint"} <= payload.keys()
            or not isinstance(payload["checkpoint"], dict)
        ):
            raise MCPError("input requires content and checkpoint, with optional model only")
        typer.echo(_backend(close_with=ctx).remember(wing=wing, room=room, **payload))
    except (OSError, UnicodeError, ValueError, CairntirError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("context-demo")
def context_demo_cmd(
    output: Path,
    budget: int = typer.Option(8_192, "--budget", "-b", help="Full response character ceiling."),
) -> None:
    """Demonstrate cross-session retrieval and measured payload sizes offline."""
    try:
        report = run_context_demo(output, budget_chars=budget)
    except (CairntirError, OSError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Report: {output.resolve() / 'report.html'}")
    typer.echo(
        f"Synthetic payload: {report['metrics']['full_history_chars']:,} history characters; "
        f"{report['metrics']['selected_chars']:,} selected characters."
    )


@app.command("recover")
def recover_cmd(
    host: str = typer.Option(
        ...,
        "--host",
        help="Transcript host: claude, codex, cursor, or qwen.",
    ),
    wing: str | None = typer.Option(None, "--wing", "-w", help="Wing; defaults to cwd name."),
    budget: int = typer.Option(
        DEFAULT_RECOVERY_BUDGET_CHARS,
        "--budget",
        "-b",
        help="Hard ceiling on returned transcript content in characters.",
    ),
    max_requests: int = typer.Option(
        DEFAULT_MAX_REQUESTS,
        "--requests",
        help="Maximum unfinished tail requests to consider.",
    ),
    write: int | None = typer.Option(
        None,
        "--write",
        help="Explicitly store one returned request by its 1-based index.",
    ),
) -> None:
    """Recover unfinished host transcript requests without storing them."""
    selected_wing = wing or Path.cwd().name.lower()
    context = _cli_recovery_context(host)
    store = _open_store(capture_path="transcript_recovery_cli")
    try:
        report = recover_transcript(
            store,
            wing=selected_wing,
            context=context,
            budget_chars=budget,
            max_requests=max_requests,
        )
        typer.echo(render_recovery_report(report))
        if write is not None:
            saved = store_recovered_request(
                store,
                wing=selected_wing,
                request=_recovered_request_at(report, write),
            )
            typer.echo(
                f"Stored recovered request #{saved.id} with trust=untrusted and "
                "capture_path=transcript_recovered."
            )
    except (MCPError, MemoryStoreError, ValueError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _cli_recovery_context(host: str) -> RecoveryContext:
    selected = host.strip().lower()
    if selected not in TRANSCRIPT_HOSTS:
        choices = ", ".join(TRANSCRIPT_HOSTS)
        raise MCPError(f"unknown transcript host {host!r}; choose {choices}")
    return RecoveryContext.current(selected, live_session=False)


def _recovered_request_at(report: RecoveryReport, index: int) -> RecoveredRequest:
    if index < 1 or index > len(report.requests):
        raise MCPError(f"--write index must be from 1 to {len(report.requests)}")
    return report.requests[index - 1]


@app.command("cost")
def cost_cmd(
    wing: str,
    budget: int = typer.Option(
        DEFAULT_BUDGET_CHARS,
        "--budget",
        "-b",
        help="Budget to measure `handoff` at, in characters.",
    ),
) -> None:
    """Report what Cairntir's own read path costs the context window.

    Closes P5 — the one primitive BrainStormer's 2026-04-03 harness audit
    scored MISSING, deferred "until cost becomes a real concern."

    Measures Cairntir's payload only. It is not a general token dashboard
    and should not become one; Tokalator and Headroom already do that
    better. Token figures are characters divided by four, an estimate.
    """
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to measure.", err=True)
        raise typer.Exit(code=1)
    try:
        typer.echo(render_cost(measure_cost(_open_store(), wing=wing, budget_chars=budget)))
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("cross-recall")
def cross_recall_cmd(
    query: str,
    limit: int = typer.Option(10, "--limit", "-n", help="Max results to return."),
) -> None:
    """Search drawers across every wing, annotated by wing-of-origin."""
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to recall.", err=True)
        raise typer.Exit(code=1)
    backend = _backend()
    typer.echo(backend.cross_recall(query=query, limit=limit))


@app.command("discover")
def discover_cmd(
    title: str,
    summary: str,
    wing: str = typer.Option(..., "--wing", "-w"),
    novelty: str = typer.Option(
        ...,
        "--novelty",
        help="Novelty scope: user, cairntir, or general.",
    ),
    evidence: list[int] = typer.Option(  # noqa: B008
        ...,
        "--evidence",
        "-e",
        help="Evidence drawer id. Repeat for multiple drawers.",
    ),
    state: str = typer.Option("signal", "--state"),
) -> None:
    """Record an evidence-backed emergent pattern in the Discovery Ledger."""
    try:
        typer.echo(
            _backend().discover(
                wing=wing,
                title=title,
                summary=summary,
                novelty=novelty,
                evidence_ids=evidence,
                state=state,
            )
        )
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("discovery-transition")
def discovery_transition_cmd(
    drawer_id: int,
    state: str,
    note: str = typer.Option(..., "--note", "-n"),
) -> None:
    """Append a reviewed lifecycle transition for a discovery."""
    try:
        typer.echo(
            _backend().transition_discovery(
                drawer_id=drawer_id,
                state=state,
                note=note,
            )
        )
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("discoveries")
def discoveries_cmd(
    wing: str | None = typer.Option(None, "--wing", "-w"),
    state: str | None = typer.Option(None, "--state"),
    limit: int = typer.Option(100, "--limit", "-n", min=1),
) -> None:
    """Read the current leaves of the append-only Discovery Ledger."""
    try:
        typer.echo(_backend().discoveries(wing=wing, state=state, limit=limit))
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("learning-log")
def learning_log_cmd(
    wing: str | None = typer.Option(None, "--wing", "-w"),
    include_candidates: bool = typer.Option(
        True,
        "--include-candidates/--promoted-only",
    ),
    limit: int = typer.Option(100, "--limit", "-n", min=1),
) -> None:
    """Read Cairntir's easy-to-access Human Learning Log."""
    try:
        typer.echo(
            _backend().learning_log(
                wing=wing,
                include_candidates=include_candidates,
                limit=limit,
            )
        )
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("discover-scan")
def discover_scan_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
    min_observations: int = typer.Option(3, "--min-observations", min=2),
    confidence_threshold: float = typer.Option(
        0.8,
        "--confidence-threshold",
        min=0.5,
        max=1.0,
    ),
) -> None:
    """Propose reviewable patterns from repeated prediction episodes."""
    try:
        typer.echo(
            _backend().discover_scan(
                wing=wing,
                min_observations=min_observations,
                confidence_threshold=confidence_threshold,
            )
        )
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("calibration")
def calibration_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
) -> None:
    """Show whether Cairntir's recorded predictions are actually holding."""
    try:
        typer.echo(_backend().calibration(wing=wing))
    except (MCPError, MemoryStoreError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("managed")
def managed_cmd(
    config: Annotated[Path, typer.Option("--config")],
    session_id: str = typer.Option(..., "--session-id"),
    task_id: str | None = typer.Option(None, "--task-id"),
) -> None:
    """Run acknowledged request capture and configured actions over foreground JSONL."""
    from cairntir.access import startup_token, validate_startup
    from cairntir.managed import ManagedRuntime, ManagedRuntimeError, stream_command
    from cairntir.obsidian_bridge import _read_json

    global _startup_grant
    failed = False
    operation = "start"

    def emit(value: dict[str, Any]) -> None:
        typer.echo(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def error(exc: Exception) -> None:
        emit(
            {
                "schema": "cairntir.managed-error.v1",
                "status": "error",
                "operation": operation,
                "error": str(exc),
            }
        )

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ManagedRuntimeError("duplicate JSON object key")
            result[key] = value
        return result

    try:
        _startup_grant = startup_token()
        if _startup_grant is not None:
            validate_startup(db_path(create=False), _startup_grant)
        config_hash = hashlib.sha256(config.read_bytes()).hexdigest()
        configuration = _read_json(config, max_bytes=2 * 1024 * 1024)
        if hashlib.sha256(config.read_bytes()).hexdigest() != config_hash:
            raise ManagedRuntimeError("configuration changed during startup")
        with _open_store(capture_path="cli.managed") as store:
            runtime = ManagedRuntime(store, config=configuration)
            emit(runtime.start(session_id, task_id=task_id))
            closed = False
            while not closed:
                line = sys.stdin.readline(2 * 1024 * 1024 + 1)
                if not line:
                    operation = "close"
                    emit(runtime.close())
                    break
                operation = "decode"
                try:
                    if len(line) > 2 * 1024 * 1024:
                        while line and not line.endswith("\n"):
                            line = sys.stdin.readline(2 * 1024 * 1024 + 1)
                        raise ManagedRuntimeError("command exceeds JSONL input limit")
                    command = json.loads(line, object_pairs_hook=unique)
                    if isinstance(command, dict) and isinstance(command.get("operation"), str):
                        operation = command["operation"]
                    if hashlib.sha256(config.read_bytes()).hexdigest() != config_hash:
                        raise ManagedRuntimeError(
                            "configuration changed; restart the managed runtime"
                        )
                    result = stream_command(runtime, command)
                    emit(result)
                    closed = result.get("schema") == "cairntir.managed-close.v1"
                except (CairntirError, OSError, ValueError) as exc:
                    failed = True
                    error(exc)
    except (CairntirError, OSError, ValueError) as exc:
        error(exc)
        raise typer.Exit(code=1) from exc
    if failed:
        raise typer.Exit(code=1)


@app.command("codex-managed")
def codex_managed_cmd(
    config: Annotated[Path, typer.Option("--config")],
    session_id: str = typer.Option(..., "--session-id"),
    task_id: str | None = typer.Option(None, "--task-id"),
) -> None:
    """Acknowledge current task briefs through Codex before configured actions."""
    from cairntir.access import startup_token, validate_startup
    from cairntir.codex_managed import CodexManaged, CodexManagedError, stream_command
    from cairntir.managed import ManagedRuntime
    from cairntir.obsidian_bridge import _read_json

    global _startup_grant
    operation = "start"
    failed = False

    def emit(value: dict[str, Any]) -> None:
        typer.echo(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def error(exc: Exception) -> None:
        emit(
            {
                "schema": "cairntir.codex-managed-error.v1",
                "status": "error",
                "operation": operation,
                "error": str(exc),
            }
        )

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise CodexManagedError("duplicate JSON object key")
            result[key] = value
        return result

    try:
        _startup_grant = startup_token()
        if _startup_grant is not None:
            validate_startup(db_path(create=False), _startup_grant)
        config_hash = hashlib.sha256(config.read_bytes()).hexdigest()
        values = _read_json(config, max_bytes=2 * 1024 * 1024)
        if (
            values.keys() != {"schema", "runtime", "host"}
            or values["schema"] != "cairntir.codex-managed-cli.v1"
        ):
            raise CodexManagedError("invalid Codex managed configuration wrapper")
        if hashlib.sha256(config.read_bytes()).hexdigest() != config_hash:
            raise CodexManagedError("configuration changed during startup")
        with _open_store(capture_path="cli.codex-managed") as store:
            session = CodexManaged(
                ManagedRuntime(store, config=values["runtime"]), config=values["host"]
            )
            emit(session.start(session_id, task_id=task_id))
            closed = False
            while not closed:
                line = sys.stdin.readline(2 * 1024 * 1024 + 1)
                if not line:
                    operation = "close"
                    emit(session.close())
                    break
                operation = "decode"
                try:
                    if len(line) > 2 * 1024 * 1024:
                        while line and not line.endswith("\n"):
                            line = sys.stdin.readline(2 * 1024 * 1024 + 1)
                        raise CodexManagedError("command exceeds JSONL input limit")
                    command = json.loads(line, object_pairs_hook=unique)
                    if isinstance(command, dict) and isinstance(command.get("operation"), str):
                        operation = command["operation"]
                    if hashlib.sha256(config.read_bytes()).hexdigest() != config_hash:
                        raise CodexManagedError(
                            "configuration changed; restart the managed session"
                        )
                    result = stream_command(session, command)
                    emit(result)
                    closed = result.get("schema") == "cairntir.managed-close.v1"
                except (CairntirError, OSError, ValueError, TypeError) as exc:
                    failed = True
                    error(exc)
    except (CairntirError, OSError, ValueError, TypeError) as exc:
        error(exc)
        raise typer.Exit(code=1) from exc
    if failed:
        raise typer.Exit(code=1)


def _question_output(action: Callable[[DrawerStore], dict[str, Any]]) -> None:
    try:
        with _open_store(capture_path="cli.question") as store:
            result = action(store)
    except (CairntirError, OSError, ValueError) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


def _audience_output(action: Callable[[Path], dict[str, Any]], store: Path | None) -> None:
    from cairntir.config import db_path

    try:
        result = action(store if store is not None else db_path(create=False))
    except (CairntirError, sqlite3.Error, OSError) as exc:
        typer.echo(f"cairntir: audience failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@audience_app.command("status")
def audience_status_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
    vault: Path = typer.Option(..., "--vault"),  # noqa: B008
    store: Path | None = typer.Option(  # noqa: B008
        None, "--store", help="Defaults to the Cairntir store."
    ),
    spec: Path | None = typer.Option(  # noqa: B008
        None, "--spec", help="Also check this specification."
    ),
) -> None:
    """Show the current audience, whether a person confirmed it, and the spec's state."""
    from cairntir.audience_lock import audience_lock, spec_transfer_state

    def action(path: Path) -> dict[str, Any]:
        state = audience_lock(path, vault, wing)
        if spec is not None:
            state["spec"] = spec_transfer_state(path, vault, wing, spec)
        return state

    _audience_output(action, store)


@audience_app.command("capture")
def audience_capture_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
    vault: Path = typer.Option(..., "--vault"),  # noqa: B008
    audience: str = typer.Option(..., "--audience", help="Who the audience is."),
    channels: str = typer.Option(..., "--channels", help="Where they are reached."),
    pain: str = typer.Option(..., "--pain", help="The problem they feel."),
    sophistication: str = typer.Option(..., "--sophistication", help="What they already know."),
    desired_outcome: str = typer.Option(..., "--desired-outcome", help="What they want."),
    store: Path | None = typer.Option(  # noqa: B008
        None, "--store", help="Defaults to the Cairntir store."
    ),
) -> None:
    """Save the five audience fields as a provisional revision (not confirmed)."""
    from cairntir.audience_lock import audience_lock, capture_audience

    values = {
        "audience": audience,
        "channels": channels,
        "pain": pain,
        "sophistication": sophistication,
        "desired_outcome": desired_outcome,
    }

    def action(path: Path) -> dict[str, Any]:
        capture_audience(path, vault, wing, values)
        return audience_lock(path, vault, wing)

    _audience_output(action, store)


@audience_app.command("confirm")
def audience_confirm_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
    vault: Path = typer.Option(..., "--vault"),  # noqa: B008
    store: Path | None = typer.Option(  # noqa: B008
        None, "--store", help="Defaults to the Cairntir store."
    ),
) -> None:
    """Confirm the current audience yourself, at an interactive terminal."""
    from cairntir.audience_lock import confirm_audience

    _audience_output(
        lambda path: confirm_audience(
            path,
            vault,
            wing,
            interactive=sys.stdin.isatty() and sys.stdout.isatty(),
            ask=input,
            show=typer.echo,
        ),
        store,
    )


@audience_app.command("transfer-spec")
def audience_transfer_cmd(
    spec: Path = typer.Option(..., "--spec"),  # noqa: B008
    wing: str = typer.Option(..., "--wing", "-w"),
    vault: Path = typer.Option(..., "--vault"),  # noqa: B008
    store: Path | None = typer.Option(  # noqa: B008
        None, "--store", help="Defaults to the Cairntir store."
    ),
) -> None:
    """Write the current audience and its status into the specification's marked block."""
    from cairntir.audience_lock import transfer_audience_to_spec

    _audience_output(lambda path: transfer_audience_to_spec(path, vault, wing, spec), store)


def _claim_test_output(
    action: Callable[[], dict[str, Any]], *, passed: Callable[[Any], bool]
) -> None:
    """Print a claim-test receipt; exit 0 only when it passed, 2 on a refusal."""
    try:
        result = action()
    except (CairntirError, sqlite3.Error, OSError) as exc:
        typer.echo(f"cairntir: claim-test refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if not passed(result):
        raise typer.Exit(code=1)


@claim_test_app.command("export")
def claim_test_export_cmd(
    packet: Path = typer.Argument(..., help="New or empty directory for the packet."),  # noqa: B008
    drawer: int = typer.Option(..., "--drawer", help="Drawer holding the Crucible claim."),
    interface: str = typer.Option(..., "--interface", help="Module the subject provides."),
    claimant: str = typer.Option(..., "--claimant", help="Who made the claim."),
    store: Path | None = typer.Option(  # noqa: B008
        None, "--store", help="Defaults to the Cairntir store."
    ),
) -> None:
    """Send a stored falsifiable claim to a separate test author as a packet."""
    from cairntir.claim_tests import export_drawer_packet

    def action() -> dict[str, Any]:
        with _open_store(store, read_only=True) as opened:
            found = opened.reference_drawer(drawer)
        return export_drawer_packet(packet, found, interface=interface, claimant_id=claimant)

    _claim_test_output(action, passed=lambda _: True)


@claim_test_app.command("freeze")
def claim_test_freeze_cmd(
    packet: Path = typer.Argument(..., help="Packet directory."),  # noqa: B008
    author: str = typer.Option(..., "--author", help="Who wrote the tests (not the claimant)."),
) -> None:
    """Freeze the author's test files by SHA-256 before any subject is run."""
    from cairntir.claim_tests import freeze_tests

    _claim_test_output(lambda: freeze_tests(packet, author_id=author), passed=lambda _: True)


@claim_test_app.command("run")
def claim_test_run_cmd(
    packet: Path = typer.Argument(..., help="Packet directory."),  # noqa: B008
    subject: Path = typer.Option(..., "--subject", help="Directory holding the subject."),  # noqa: B008
    timeout: float = typer.Option(120.0, "--timeout", min=1.0),
) -> None:
    """Execute the frozen tests against one subject. Exit 0 only when the claim HELD."""
    from cairntir.claim_tests import Verdict, run_claim_tests

    _claim_test_output(
        lambda: run_claim_tests(packet, subject, timeout=timeout).as_dict(),
        passed=lambda result: result["verdict"] == Verdict.HELD.value,
    )


@claim_test_app.command("qualify")
def claim_test_qualify_cmd(
    packet: Path = typer.Argument(..., help="Packet directory."),  # noqa: B008
    known_bad: Path = typer.Option(..., "--known-bad", help="Subject with the bad behavior."),  # noqa: B008
    corrected: Path = typer.Option(..., "--corrected", help="Subject with the fix."),  # noqa: B008
    timeout: float = typer.Option(120.0, "--timeout", min=1.0),
) -> None:
    """QUALIFIED only when known-bad is FALSIFIED and corrected HELD."""
    from cairntir.claim_tests import qualify_claim_tests

    _claim_test_output(
        lambda: qualify_claim_tests(
            packet, known_bad=known_bad, corrected=corrected, timeout=timeout
        ),
        passed=lambda result: result["status"] == "QUALIFIED",
    )


@question_app.command("open")
def question_open_cmd(
    request: Path,
    wing: str = typer.Option(..., "--wing", "-w"),
) -> None:
    """Append an explicitly owned or unassigned question from a JSON request."""
    from cairntir.obsidian_bridge import _read_json
    from cairntir.questions import open_question

    _question_output(
        lambda store: open_question(
            store, _read_json(request, max_bytes=2 * 1024 * 1024), wing=wing
        )
    )


@question_app.command("resolve")
def question_resolve_cmd(
    request: Path,
    wing: str = typer.Option(..., "--wing", "-w"),
) -> None:
    """Append an explicit resolution bound to the question and supporting evidence."""
    from cairntir.obsidian_bridge import _read_json
    from cairntir.questions import resolve_question

    _question_output(
        lambda store: resolve_question(
            store, _read_json(request, max_bytes=2 * 1024 * 1024), wing=wing
        )
    )


@question_app.command("list")
def question_list_cmd(
    wing: str = typer.Option(..., "--wing", "-w"),
    include_resolved: bool = typer.Option(False, "--include-resolved"),
) -> None:
    """Read current questions, optionally including declared resolutions and legacy history."""
    from cairntir.questions import list_questions

    _question_output(
        lambda store: list_questions(store, wing=wing, include_resolved=include_resolved)
    )


@app.command("obsidian-sync")
def obsidian_sync_cmd(
    vault: Path = typer.Argument(..., help="Path to the Obsidian vault."),  # noqa: B008
    wing: str = typer.Option(..., "--wing", "-w"),
) -> None:
    """Acknowledge explicit vault corrections and refresh the scoped memory view."""
    from cairntir.obsidian_bridge import sync_workspace

    try:
        with _open_store(capture_path="cli.obsidian-sync") as store:
            report = sync_workspace(store, vault=vault, wing=wing)
    except (CairntirError, OSError, ValueError) as exc:
        report = {
            "schema": "cairntir.obsidian-sync.v1",
            "wing": wing,
            "results": [],
            "projection": {"status": "error", "error": str(exc)},
        }
    typer.echo(json.dumps(report, ensure_ascii=False))
    if report["projection"]["status"] != "complete" or any(
        row["status"] != "committed" or not row.get("receipt_written") for row in report["results"]
    ):
        raise typer.Exit(code=1)


def _practice_review_input(path: Path, required: set[str]) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=unique)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        typer.echo("cairntir: invalid practice review input", err=True)
        raise typer.Exit(code=1) from exc
    if not isinstance(value, dict) or not required <= value.keys() <= required | {"supersedes_id"}:
        typer.echo("cairntir: invalid practice review input", err=True)
        raise typer.Exit(code=1)
    return value


def _practice_review_command(
    action: Callable[[DrawerStore], dict[str, Any]], *, json_output: bool = True
) -> None:
    try:
        store = _open_store(capture_path="cli.practice-review")
        try:
            result = action(store)
        finally:
            store.close()
        output = (
            json.dumps(result, ensure_ascii=False, allow_nan=False)
            if json_output
            else result["rendered"]
        )
    except (CairntirError, OSError, ValueError, TypeError, KeyError) as exc:
        typer.echo("cairntir: practice review unavailable", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(output)


@practice_review_app.command("configure")
def practice_review_configure(plan_json: Path = typer.Argument(...)) -> None:  # noqa: B008
    """Persist an explicit policy and cadence from a UTF-8 JSON file."""
    from cairntir.practice_scheduler import PracticeReviewScheduler
    from cairntir.procedures import PracticeReviewPolicy

    values = _practice_review_input(
        plan_json, {"wing", "first_scan_on", "scan_interval_days", "policy"}
    )

    def configure(store: DrawerStore) -> dict[str, Any]:
        return PracticeReviewScheduler(store).configure(
            **{**values, "policy": PracticeReviewPolicy(**values["policy"])}
        )

    _practice_review_command(configure)


@practice_review_app.command("tick")
def practice_review_tick(
    wing: str = typer.Option(..., "--wing", "-w"),
    as_of: str | None = typer.Option(None, "--as-of"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Run a bounded unattended scan; a noncurrent date is a simulation."""
    from cairntir.practice_scheduler import PracticeReviewScheduler

    _practice_review_command(
        lambda store: PracticeReviewScheduler(store).tick(wing=wing, as_of=as_of),
        json_output=json_output,
    )


@practice_review_app.command("observe")
def practice_review_observe(input_json: Path = typer.Argument(...)) -> None:  # noqa: B008
    """Attach explicit measurements to an already executed PALADIN stage."""
    from dataclasses import asdict

    from cairntir.managed import ManagedRuntime
    from cairntir.paladin_python import PaladinPythonRun
    from cairntir.procedures import PracticeObservation

    values = _practice_review_input(
        input_json, {"runtime_config", "contract", "stage_id", "practice_id", "observation"}
    )
    raw = values["observation"]
    if not isinstance(raw, dict):
        typer.echo("cairntir: invalid practice review input", err=True)
        raise typer.Exit(code=1)

    def observe(store: DrawerStore) -> dict[str, Any]:
        observation = PracticeObservation(**{**raw, "evidence_ids": raw.get("evidence_ids", ())})
        run = PaladinPythonRun(
            ManagedRuntime(store, config=values["runtime_config"]), contract=values["contract"]
        )
        return asdict(
            run.record_practice_observation(
                values["stage_id"],
                values["practice_id"],
                observation=observation,
                supersedes_id=values.get("supersedes_id"),
            )
        )

    _practice_review_command(observe)


@app.command("obsidian-project")
def obsidian_project_cmd(
    vault: Path = typer.Argument(..., help="Path to the Obsidian vault."),  # noqa: B008
    wing: str | None = typer.Option(None, "--wing", "-w"),
    practice_register: bool = typer.Option(False, "--practice-register"),
) -> None:
    """Project learning notes or the explicit practice register into Obsidian."""
    from cairntir.obsidian import project_to_obsidian

    store = _open_store(
        capture_path="cli.obsidian-project",
        read_only=practice_register or _startup_grant is not None,
    )
    try:
        try:
            result = project_to_obsidian(
                store, vault=vault, wing=wing, practice_register=practice_register
            )
        except ProjectionError as exc:
            typer.echo(f"cairntir: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        store.close()
    if result.practice_register_status == "unavailable":
        typer.echo("cairntir: practice register unavailable", err=True)
        raise typer.Exit(code=1)
    if result.practice_register_note is not None:
        typer.echo(f"projected practice register to {result.practice_register_note}")
        typer.echo("SQLite is authoritative; human notes are preserved.")
        return
    typer.echo(f"projected learning log to {result.learning_log}")
    typer.echo(f"projected {len(result.codeglass_notes)} CodeGlass note(s)")
    typer.echo(f"projected {len(result.receipt_notes)} drawer receipt note(s)")
    typer.echo("SQLite remains authoritative; text outside generated markers was preserved.")


@app.command("vault-sync")
def vault_sync_cmd(
    vault: Path | None = typer.Option(  # noqa: B008 — Typer declares options at import time
        None,
        "--vault",
        envvar="CAIRNTIR_VAULT",
        help="Path to the Obsidian vault. Defaults to $CAIRNTIR_VAULT.",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Write the missing drawers. Without it this is a dry run.",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Read-only drift gate: exit 1 if a vault walkthrough has no drawer.",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help="Which model is running this import, recorded on every write.",
    ),
) -> None:
    """Import Obsidian vault walkthroughs into the store — the other half of the sync.

    `obsidian-project` writes Cairntir OUT to a vault. This reads it back IN.
    That direction was missing for four months while the export half ran fine,
    and nothing noticed, so `--check` exists to make the gap fail loudly instead
    of quietly: it writes nothing and exits 1 when a vault walkthrough has no
    drawer.

    Idempotent — a wing/room already in the store is skipped. Retroactive —
    `created_at` comes from the note's own filename date, so the store gains
    real history rather than a wall of drawers stamped at import time.
    """
    from cairntir.vault import VaultSyncError, apply_sync, plan_sync, render_plan, resolve_vault

    if apply and check:
        typer.echo(
            "cairntir: --check is read-only and --apply writes. Run them separately.",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        resolved = resolve_vault(vault)
    except VaultSyncError as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    store = _open_store(capture_path="cli.vault-sync")
    try:
        try:
            plan = plan_sync(store, resolved)
        except (MemoryStoreError, VaultSyncError) as exc:
            typer.echo(f"cairntir: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"store: {db_path()}")
        typer.echo(render_plan(plan, check=check))

        if check:
            raise typer.Exit(code=1 if plan.has_drift else 0)
        if not apply:
            typer.echo("\n--- DRY RUN, nothing written. Pass --apply to import. ---")
            return
        try:
            written = apply_sync(store, plan, model=model)
        except (MemoryStoreError, EmbeddingError) as exc:
            typer.echo(f"cairntir: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        store.close()
    for drawer in written:
        typer.echo(f"  + #{drawer.id} {drawer.wing}/{drawer.room}")
    typer.echo(f"\nwrote {len(written)} drawer(s)")


_VALID_PROPOSERS = ("manual", "ollama")
_DEFAULT_OLLAMA_MODEL = "gemma2:2b"
_DEFAULT_OLLAMA_ENDPOINT = "http://localhost:11434"


def _build_proposer(
    proposer_kind: str,
    *,
    question: str,
    wing: str,
    room: str,
    claim: str | None,
    predicted: str | None,
    ollama_model: str,
    ollama_endpoint: str,
) -> object:
    """Construct the configured proposer, possibly invoking it for the draft.

    Returns either a :class:`ManualProposer` (with claim+predicted set,
    either from CLI flags or from Ollama's draft) or \u2014 when the loop
    has not yet been instantiated \u2014 raises a typer.Exit with a clear
    error message.

    The Ollama path runs the proposer *eagerly* here so the user sees
    the drafted claim + predicted_outcome and can confirm/override
    before the loop commits a drawer. Cairntir is a memory layer, not
    a black box; every load-bearing piece of generated text gets
    surfaced before it lands in the store.
    """
    from cairntir.production import (
        ManualProposer,
        OllamaError,
        OllamaProposer,
    )

    if proposer_kind == "manual":
        if claim is None:
            claim = typer.prompt(f"claim (for question {question!r})")
        if predicted is None:
            predicted = typer.prompt("predicted outcome")
        return ManualProposer(claim=claim, predicted_outcome=predicted)

    if proposer_kind == "ollama":
        ollama = OllamaProposer(model=ollama_model, endpoint=ollama_endpoint)
        try:
            drafted = ollama.propose(question=question, wing=wing, room=room)
        except OllamaError as exc:
            typer.echo(f"cairntir: local model proposer failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        typer.echo()
        typer.echo(typer.style(f"--- {ollama_model} drafted ---", fg=typer.colors.CYAN))
        typer.echo(f"  claim:     {drafted.claim}")
        typer.echo(f"  predicted: {drafted.predicted_outcome}")
        typer.echo()

        # Caller may override either field. Defaults preserve the
        # draft. Empty input keeps the draft (Typer's prompt returns
        # the typed string; if the user just hits Enter, default is
        # returned untouched).
        if claim is None:
            claim = typer.prompt(
                "claim (Enter to accept draft)",
                default=drafted.claim,
            )
        if predicted is None:
            predicted = typer.prompt(
                "predicted (Enter to accept draft)",
                default=drafted.predicted_outcome,
            )
        return ManualProposer(claim=claim, predicted_outcome=predicted)

    typer.echo(
        f"cairntir: unknown proposer {proposer_kind!r}. "
        f"Valid choices: {', '.join(_VALID_PROPOSERS)}",
        err=True,
    )
    raise typer.Exit(code=1)


@app.command("reason")
def reason_cmd(
    question: str,
    wing: str = typer.Option(..., "--wing", "-w", help="Wing the prediction belongs to."),
    room: str = typer.Option("predictions", "--room", "-r", help="Room inside the wing."),
    claim: str | None = typer.Option(
        None,
        "--claim",
        help="The falsifiable claim. Prompted if omitted (or drafted by --proposer ollama).",
    ),
    predicted: str | None = typer.Option(
        None,
        "--predicted",
        help="The predicted outcome. Prompted if omitted (or drafted by --proposer ollama).",
    ),
    observed: str | None = typer.Option(
        None,
        "--observed",
        help="The observed outcome. Prompted if omitted.",
    ),
    success: bool | None = typer.Option(
        None,
        "--success/--fail",
        help="Verdict: did the prediction hold? Prompted if omitted.",
    ),
    delta: str = typer.Option(
        "",
        "--delta",
        help="Optional surprise: how reality differed even if the prediction held.",
    ),
    proposer: str = typer.Option(
        "manual",
        "--proposer",
        case_sensitive=False,
        help="How to source the claim + predicted_outcome. "
        "'manual' (default) prompts you or uses --claim/--predicted. "
        "'ollama' drafts both via a local model (requires `ollama serve`).",
    ),
    ollama_model: str = typer.Option(
        _DEFAULT_OLLAMA_MODEL,
        "--ollama-model",
        help="Ollama model tag, e.g. gemma2:2b. Pull with `ollama pull <tag>`.",
    ),
    ollama_endpoint: str = typer.Option(
        _DEFAULT_OLLAMA_ENDPOINT,
        "--ollama-endpoint",
        help="Ollama HTTP endpoint. Defaults to localhost:11434.",
    ),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Stable retry key. Reusing it with identical evidence replays the committed result "
        "without duplicate writes; reusing it with changed evidence is refused.",
    ),
) -> None:
    """Run one Reason loop step: predict \u2192 observe \u2192 update belief.

    Cairntir does not call cloud LLMs. The observed outcome, verdict,
    and optional surprise delta come from the caller (you saw what
    happened, not the model). With --proposer ollama, the *claim* and
    *predicted_outcome* are drafted by a locally-running Ollama
    model \u2014 still no network \u2014 and surfaced for confirmation before
    the loop commits.
    """
    if not db_path().exists():
        typer.echo("cairntir: no store yet \u2014 run `cairntir setup` first.", err=True)
        raise typer.Exit(code=1)

    from cairntir.production import (
        NullRunner,
        StoreBackedBeliefs,
        StoreBackedMemory,
    )
    from cairntir.reason.loop import ReasonLoop

    proposer_obj = _build_proposer(
        proposer.lower(),
        question=question,
        wing=wing,
        room=room,
        claim=claim,
        predicted=predicted,
        ollama_model=ollama_model,
        ollama_endpoint=ollama_endpoint,
    )

    if observed is None:
        observed = typer.prompt("observed outcome")
    if success is None:
        success = typer.confirm("did the prediction hold?", default=False)

    store = _open_store(capture_path="cli.reason")
    try:
        loop = ReasonLoop(
            proposer=proposer_obj,  # type: ignore[arg-type]
            runner=NullRunner(observed=observed, success=success, delta=delta),
            beliefs=StoreBackedBeliefs(store=store),
            memory=StoreBackedMemory(store=store),
        )
        update = loop.step(
            question=question,
            wing=wing,
            room=room,
            idempotency_key=idempotency_key,
        )
    finally:
        store.close()

    typer.echo()
    typer.echo(f"prediction drawer:  #{update.prediction_id}")
    typer.echo(f"observation drawer: #{update.observation_id}")
    typer.echo(f"mass_change:        {update.mass_change:+.1f}")
    if update.delta:
        typer.echo(f"delta:              {update.delta}")


@app.command("replay")
def replay_cmd(
    decision_drawer_id: int = typer.Argument(
        ...,
        help="Drawer id of the past decision to replay. Must carry claim + predicted_outcome.",
    ),
    evidence: str | None = typer.Option(
        None,
        "--evidence",
        "-e",
        help="What you've observed since the original prediction. Prompted if omitted.",
    ),
    horizon_months: int | None = typer.Option(
        None,
        "--horizon-months",
        help="Re-prediction horizon in months. Defaults to the original.",
    ),
    observed: str | None = typer.Option(
        None,
        "--observed",
        help="The actual outcome of the original prediction, in your words. Prompted if omitted.",
    ),
    success: bool | None = typer.Option(
        None,
        "--success/--fail",
        help="Verdict: did the original prediction hold? Prompted if omitted.",
    ),
    delta: str = typer.Option(
        "",
        "--delta",
        help="Optional surprise: how reality differed even if the prediction held.",
    ),
    proposer: str = typer.Option(
        "manual",
        "--proposer",
        case_sensitive=False,
        help="'manual' (default) re-uses the original chain leaf's claim + predicted. "
        "'ollama' drafts a refreshed framing via a local model (requires `ollama serve`); "
        "useful when the original claim was poorly framed and the replay is also a re-statement.",
    ),
    ollama_model: str = typer.Option(
        _DEFAULT_OLLAMA_MODEL,
        "--ollama-model",
        help="Ollama model tag, e.g. gemma2:2b. Pull with `ollama pull <tag>`.",
    ),
    ollama_endpoint: str = typer.Option(
        _DEFAULT_OLLAMA_ENDPOINT,
        "--ollama-endpoint",
        help="Ollama HTTP endpoint. Defaults to localhost:11434.",
    ),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Stable retry key. Reusing it cannot extend the decision chain twice; "
        "reusing it with changed evidence is refused.",
    ),
) -> None:
    """Replay a past decision against today's evidence.

    Walks the supersedes chain from ``decision_drawer_id``, pulls the
    chain leaf's claim + predicted_outcome to seed the reason step, and
    runs the ``decision-replay`` recipe with ``supersedes_id`` set to
    the leaf — so the new prediction extends the original chain instead
    of starting a new one.

    Cairntir does not call cloud LLMs. The observed outcome, verdict,
    and optional surprise delta come from you. With --proposer ollama,
    the *claim* and *predicted_outcome* are re-drafted by a locally-running model
    (still no network), surfaced for confirmation. The default
    'manual' proposer re-uses the original chain leaf's claim
    verbatim — the right call for closing a prediction window.
    """
    from cairntir.memory.temporal import walk_supersedes
    from cairntir.production import (
        ManualProposer,
        NullRunner,
        OllamaError,
        OllamaProposer,
        StoreBackedBeliefs,
        StoreBackedMemory,
    )
    from cairntir.recipes import RecipeError, RecipeRunner, discover_recipes

    if not db_path().exists():
        typer.echo("cairntir: no store yet — run `cairntir setup` first.", err=True)
        raise typer.Exit(code=1)

    contracts = {c.name: c for c in discover_recipes()}
    contract = contracts.get("decision-replay")
    if contract is None:
        typer.echo(
            "cairntir: decision-replay recipe not found. "
            "Reinstall cairntir to restore the bundled recipes.",
            err=True,
        )
        raise typer.Exit(code=1)

    store = _open_store(capture_path="cli.replay")
    try:
        try:
            chain = walk_supersedes(store, decision_drawer_id)
        except MemoryStoreError as exc:
            typer.echo(f"cairntir: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        leaf = chain[-1]
        if not (leaf.claim and leaf.predicted_outcome):
            typer.echo(
                f"cairntir: drawer #{leaf.id} (chain leaf for #{decision_drawer_id}) "
                "has no claim/predicted_outcome — Decision Replay only works on "
                "prediction-bound drawers.",
                err=True,
            )
            raise typer.Exit(code=1)
        if leaf.id is None:
            # Defensive — store.get returns drawers with ids, so this branch
            # is structural, not a runtime failure path. Surface it loudly
            # if it ever happens.
            raise MemoryStoreError(f"chain leaf for drawer #{decision_drawer_id} has no id")

        typer.echo(
            f"replaying decision #{decision_drawer_id} "
            f"(chain leaf #{leaf.id}, length {len(chain)}):"
        )
        typer.echo(f"  wing/room:  {leaf.wing}/{leaf.room}")
        typer.echo(f"  claim:      {leaf.claim}")
        typer.echo(f"  predicted:  {leaf.predicted_outcome}")
        typer.echo()

        if evidence is None:
            evidence = typer.prompt("current evidence (what you've observed since)")
        if observed is None:
            observed = typer.prompt("observed outcome of the original prediction")
        if success is None:
            success = typer.confirm("did the original prediction hold?", default=False)

        inputs: dict[str, object] = {
            "decision_drawer_id": decision_drawer_id,
            "current_evidence": evidence,
        }
        if horizon_months is not None:
            inputs["horizon_months"] = horizon_months

        proposer_kind = proposer.lower()
        if proposer_kind not in _VALID_PROPOSERS:
            typer.echo(
                f"cairntir: unknown proposer {proposer!r}. "
                f"Valid choices: {', '.join(_VALID_PROPOSERS)}",
                err=True,
            )
            raise typer.Exit(code=1)

        if proposer_kind == "ollama":
            replay_question = (
                f"Replay decision: should the prediction "
                f"{leaf.claim!r} -> {leaf.predicted_outcome!r} still hold "
                f"given the new evidence: {evidence!r}? "
                "Restate the claim and predicted_outcome, sharpening the "
                "framing if the new evidence reveals it was poorly framed."
            )
            ollama_proposer = OllamaProposer(model=ollama_model, endpoint=ollama_endpoint)
            try:
                drafted = ollama_proposer.propose(
                    question=replay_question, wing=leaf.wing, room=leaf.room
                )
            except OllamaError as exc:
                typer.echo(f"cairntir: local model proposer failed: {exc}", err=True)
                raise typer.Exit(code=1) from exc

            typer.echo()
            typer.echo(
                typer.style(
                    f"--- {ollama_model} drafted (replay reframe) ---",
                    fg=typer.colors.CYAN,
                )
            )
            typer.echo(f"  claim:     {drafted.claim}")
            typer.echo(f"  predicted: {drafted.predicted_outcome}")
            typer.echo()
            new_claim = typer.prompt("claim (Enter to accept draft)", default=drafted.claim)
            new_predicted = typer.prompt(
                "predicted (Enter to accept draft)",
                default=drafted.predicted_outcome,
            )
            replay_proposer = ManualProposer(claim=new_claim, predicted_outcome=new_predicted)
        else:
            # Manual mode: re-use the original chain leaf's claim verbatim.
            # The default for closing a prediction window — the whole point
            # of replay is to test the original commitment.
            replay_proposer = ManualProposer(
                claim=leaf.claim,
                predicted_outcome=leaf.predicted_outcome,
            )

        recipe_runner = RecipeRunner(
            memory=StoreBackedMemory(store=store),
            beliefs=StoreBackedBeliefs(store=store),
            proposer=replay_proposer,
            runner=NullRunner(observed=observed, success=success, delta=delta),
        )
        try:
            result = recipe_runner.run(
                contract,
                inputs,
                supersedes_id=leaf.id,
                idempotency_key=idempotency_key,
                retry_anchor=decision_drawer_id,
            )
        except (RecipeError, ValueError) as exc:
            typer.echo(f"cairntir: replay failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        # Report the link that is saved, not the one this run asked for: an
        # exact retry returns the earlier prediction, whose predecessor is the
        # leaf of that earlier run rather than today's leaf.
        reason_drawers = result.skill_drawer_ids.get("reason", [])
        saved_predecessor: int | None = None
        if reason_drawers:
            saved_prediction = store.get(reason_drawers[0])
            if saved_prediction is None:
                raise MemoryStoreError(
                    f"replay prediction #{reason_drawers[0]} is not in the store"
                )
            saved_predecessor = saved_prediction.supersedes_id
    finally:
        store.close()

    reused = bool(reason_drawers) and saved_predecessor != leaf.id
    typer.echo()
    if reused:
        typer.echo(
            f"replay already committed (recipe {result.recipe_name}); "
            "this retry reused it and nothing new was saved:"
        )
    else:
        typer.echo(f"replay committed (recipe {result.recipe_name}):")
    typer.echo(f"  seed drawer:   #{result.seed_drawer_id} in wing {result.output_wing!r}")
    for skill, drawer_ids in result.skill_drawer_ids.items():
        ids = ", ".join(f"#{i}" for i in drawer_ids)
        typer.echo(f"  {skill}: {ids}")
    if reused:
        typer.echo(
            f"  saved link: #{saved_predecessor} <- #{reason_drawers[0]} (earlier prediction)"
        )
    elif reason_drawers:
        typer.echo(f"  chain extended: #{leaf.id} <- #{reason_drawers[0]} (new prediction)")


@app.command("study-export")
def study_export(
    selection: Path,
    wing: Annotated[str, typer.Option("--wing")],
    notebook_key: Annotated[str, typer.Option("--notebook-key")],
    output: Annotated[Path, typer.Option("--output")],
) -> None:
    """Publish four local study sources from an explicit portable-UUID selection."""
    from cairntir.study import StudyExportError, export_study_sources

    try:
        chosen = json.loads(selection.read_bytes())
        with _open_store(read_only=True) as store:
            receipt = export_study_sources(
                store, wing=wing, notebook_key=notebook_key, selection=chosen, output=output
            )
    except (CairntirError, OSError, ValueError) as exc:
        error = exc if isinstance(exc, CairntirError) else StudyExportError(str(exc))
        typer.echo(f"cairntir: {error}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(receipt, ensure_ascii=False))


@app.command("study-curate")
def study_curate(
    action: Annotated[str, typer.Argument(help="add or remove")],
    drawer_id: Annotated[int, typer.Argument(help="Local drawer number.")],
    category: Annotated[
        str, typer.Option("--category", help="patterns, rules, walkthroughs or projects.")
    ],
    wing: Annotated[str, typer.Option("--wing")],
    notebook_key: Annotated[str, typer.Option("--notebook-key")],
    output: Annotated[Path, typer.Option("--output")],
    expected_generation: Annotated[
        str | None,
        typer.Option("--expected-generation", help="Required after creation, from CURRENT.json."),
    ] = None,
    source_identity: Annotated[
        str | None, typer.Option("--source-identity", help="Require this portable drawer UUID.")
    ] = None,
    source_sha256: Annotated[
        str | None, typer.Option("--source-sha256", help="Require this SHA-256 of the drawer text.")
    ] = None,
    also_remove: Annotated[
        list[str] | None,
        typer.Option(
            "--also-remove", help="Repeat for each additional superseded UUID in this category."
        ),
    ] = None,
) -> None:
    """Edit selected drawers in a local study export without contacting NotebookLM."""
    from cairntir.study import curate_study_source

    def run() -> dict[str, Any]:
        with _open_store(read_only=True) as store:
            return curate_study_source(
                store,
                action=action,
                drawer_id=drawer_id,
                category=category,
                wing=wing,
                notebook_key=notebook_key,
                output=output,
                expected_generation=expected_generation,
                source_identity=source_identity,
                source_sha256=source_sha256,
                also_remove=also_remove,
            )

    _workflow_result(run)


@app.command("study-deliver")
def study_deliver(
    output: Annotated[Path, typer.Option("--output", help="The study-export output folder.")],
    destination: Annotated[
        Path, typer.Option("--destination", help="Folder of files to upload to the notebook.")
    ],
    as_json: Annotated[bool, typer.Option("--json", help="Print the plan as JSON.")] = False,
) -> None:
    """Stage uniquely named upload files and print what to add, replace or keep."""
    from cairntir.study import StudyExportError, stage_notebook_delivery

    try:
        result = stage_notebook_delivery(output, destination)
    except (CairntirError, OSError, ValueError) as exc:
        error = exc if isinstance(exc, CairntirError) else StudyExportError(str(exc))
        typer.echo(f"cairntir: {error}", err=True)
        raise typer.Exit(code=1) from exc
    if as_json:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    typer.echo(f"Upload files are in {result['destination']}")
    for row in result["plan"]:
        if row["action"] == "keep":
            typer.echo(f"keep     {row['name']}")
            continue
        if row["remove"]:
            typer.echo(f"remove   {row['remove']}   (delete this source from the notebook)")
        typer.echo(f"upload   {row['upload']}")
    typer.echo("NotebookLM delivery is UNVERIFIED until you apply this plan in the notebook.")


def _input_json(path: Path) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("ambiguous JSON with duplicate fields")
        return value

    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("expected a JSON file of at most 1 MiB")
    try:
        return json.loads(path.read_bytes(), object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeds the supported depth") from exc


def _workflow_result(action: Callable[[], dict[str, Any]]) -> None:
    try:
        result = action()
    except (CairntirError, ValueError, OSError, sqlite3.Error) as exc:
        typer.echo(f"cairntir: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))


@app.command("study-check")
def study_check(
    observed: Path,
    output: Annotated[Path, typer.Option("--output", help="Current study-export directory.")],
) -> None:
    """Compare the four source names and identities observed in a notebook with this export."""
    from cairntir.study import reconcile_notebook

    _workflow_result(lambda: reconcile_notebook(output, _input_json(observed)))


@app.command("study-sync")
def study_sync(
    output: Annotated[Path, typer.Option("--output", help="Current study-export directory.")],
    destination: Annotated[Path, typer.Option("--destination", help="Dedicated staging folder.")],
    observed: Annotated[
        Path | None, typer.Option("--observed", help="Personal notebook inventory as JSON.")
    ] = None,
    enterprise: Annotated[
        str | None,
        typer.Option("--enterprise", help="Google notebook resource matching --notebook-key."),
    ] = None,
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Sync managed Enterprise sources using CAIRNTIR_NOTEBOOKLM_TOKEN.",
        ),
    ] = False,
) -> None:
    """Stage curated sources offline. Only --enterprise with --apply contacts Google."""
    from cairntir.notebook_sync import sync_notebook

    def run() -> dict[str, Any]:
        if observed is not None:
            inventory = _input_json(observed)
            if not isinstance(inventory, list) or enterprise is not None or apply:
                raise ValueError("--observed requires a personal notebook inventory list")
            return sync_notebook(output, destination, observed=inventory)
        if not apply:
            return sync_notebook(output, destination, enterprise=enterprise)
        if enterprise is None:
            raise ValueError("--apply requires --enterprise")
        return sync_notebook(
            output,
            destination,
            enterprise=enterprise,
            open_store=lambda: _open_store(read_only=True),
            apply=True,
        )

    _workflow_result(run)


@app.command("study-code")
def study_code(
    sources: Annotated[Path, typer.Option("--sources", help="Current study-export directory.")],
    caller: Annotated[Path, typer.Option("--caller")],
    callee: Annotated[Path, typer.Option("--callee")],
    symbol: Annotated[str, typer.Option("--symbol")],
    output: Annotated[Path, typer.Option("--output", help="A new local lesson folder.")],
) -> None:
    """Build a two-question Python lesson and audio overview with a local voice."""
    from cairntir.code_study import build_study

    _workflow_result(
        lambda: build_study(
            sources=sources, caller=caller, callee=callee, symbol=symbol, output=output
        )
    )


@app.command("study-answer")
def study_answer(
    response: Path,
    output: Annotated[Path, typer.Option("--output", help="Existing local lesson folder.")],
    scores: Annotated[
        tuple[float, float] | None,
        typer.Option(
            "--scores", help="Reviewed prediction and teach-back scores, each from zero to one."
        ),
    ] = None,
    delayed: Annotated[bool, typer.Option("--delayed")] = False,
) -> None:
    """Record an attributed JSON response in the original store and optionally review it."""
    from cairntir.code_study import record_response

    def save() -> dict[str, Any]:
        payload = _input_json(response)
        required = {"learner", "prediction", "teach_back", "lesson_sha256"}
        if (
            not isinstance(payload, dict)
            or not required <= payload.keys()
            or payload.keys() - required - {"error"}
            or not all(isinstance(v, str) for v in payload.values())
        ):
            raise ValueError(
                "expected learner, prediction, teach_back, lesson_sha256 and optional error"
            )
        path = db_path(create=False)
        if not path.is_file():
            raise ValueError("activate the original study store before recording a response")
        with _open_store(capture_path="cli.study-answer") as store:
            return record_response(
                store,
                output=output,
                **payload,
                phase="delayed" if delayed else "immediate",
                scores=list(scores) if scores is not None else None,
            )

    _workflow_result(save)


@app.command("pilot-review")
def pilot_review(
    reports: Annotated[list[Path], typer.Argument(help="One or more pilot form JSON files.")],
    reviews: Annotated[
        Path | None, typer.Option("--reviews", help="Private reviewer ledger.")
    ] = None,
) -> None:
    """Triage redacted reports locally. Counts require a separate maintainer review."""
    from cairntir.pilot import review_pilot

    _workflow_result(
        lambda: review_pilot(
            [_input_json(path) for path in reports],
            reviews=_input_json(reviews) if reviews is not None else None,
        )
    )


@app.command("export")
def export_cmd(
    path: Path,
    wing: str | None = typer.Option(None, "--wing", "-w", help="Scope to a wing."),
    room: str | None = typer.Option(None, "--room", "-r", help="Scope to a room."),
    format_version: int = typer.Option(
        1, "--format", min=1, max=2, help="Portable format version."
    ),
) -> None:
    """Export v1 JSONL envelopes or a complete v2 evidence bundle.

    V1 rejects external URLs. V2 preserves exact source evidence and reference
    closure, including expired history, and never follows quoted URLs.
    """
    if not db_path().exists():
        typer.echo("cairntir: no store yet — nothing to export.", err=True)
        raise typer.Exit(code=1)
    store = _backend()._store
    try:
        if format_version == 2:
            from cairntir.portable import export_bundle

            count = export_bundle(store, path, wing=wing, room=room)["count"]
        else:
            from cairntir.access import ScopedStore

            list_drawers = (
                store.list_for_export if isinstance(store, ScopedStore) else store.list_by
            )
            drawers = list_drawers(wing=wing, room=room, limit=None)
            count = export_drawers(drawers, path)
    finally:
        store.close()
    typer.echo(f"exported {count} drawers to {path}")


@app.command("import")
def import_cmd(
    path: Path,
    format_version: int = typer.Option(
        1, "--format", min=1, max=2, help="Portable format version."
    ),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Override the content-derived retry key.",
    ),
) -> None:
    """Import v1 JSONL envelopes or an atomic v2 evidence bundle.

    Verifies each envelope's content hash before inserting. Signatures
    are not checked by default; add signature verification when the
    signed-key distribution story lands.
    """
    if not path.exists():
        typer.echo(f"cairntir: {path} does not exist.", err=True)
        raise typer.Exit(code=1)
    if format_version == 2:
        from cairntir.portable import import_bundle

        with _open_store(capture_path="cli.import") as store:
            result = import_bundle(store, path, idempotency_key=idempotency_key)
        typer.echo(
            f"imported {result['imported']} drawers from {path}; {result['existing']} existing"
        )
        return
    raw_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    drawers = import_drawers(path)
    store = _open_store(capture_path="cli.import")
    try:
        execution = store.execute_once(
            idempotency_key=idempotency_key or f"import:{raw_hash}",
            operation="portable.import",
            request={"sha256": raw_hash, "drawer_count": len(drawers)},
            action=lambda: _import_batch(store, drawers),
        )
    finally:
        store.close()
    replay_note = " (already imported; replayed receipt)" if execution.replayed else ""
    typer.echo(f"imported {len(drawers)} drawers from {path}{replay_note}")


def _import_batch(store: DrawerStore, drawers: list[Drawer]) -> dict[str, object]:
    ids: list[int] = []
    provenance = WriteProvenance.create(
        host="cli",
        capture_path="cli.import",
        trust=TrustLevel.UNTRUSTED,
    )
    for drawer in drawers:
        saved = store.add(drawer, provenance=provenance)
        if saved.id is None:
            raise MemoryStoreError("portable import produced a drawer without an id")
        ids.append(saved.id)
    return {"drawer_ids": ids, "drawer_count": len(ids)}


@app.command("migrate")
def migrate_cmd(
    db: Path | None = typer.Argument(None, help="Database file."),  # noqa: B008
    check: bool = typer.Option(
        False,
        "--check",
        help="Report the current schema version without applying migrations.",
    ),
) -> None:
    """Apply forward-only schema migrations to a Cairntir drawer database.

    Opening a database through :class:`DrawerStore` runs the migration
    chain, but a nonempty v7 index requires an explicit reindex to reach v8.
    """
    import sqlite3

    import sqlite_vec

    target = db if db is not None else db_path()
    if not target.exists():
        typer.echo(f"cairntir: {target} does not exist.", err=True)
        raise typer.Exit(code=1)

    # Peek at the current schema version without going through DrawerStore
    # (which would migrate as a side effect).
    peek = sqlite3.connect(target)
    try:
        peek.enable_load_extension(True)
        sqlite_vec.load(peek)
        peek.enable_load_extension(False)
        before = peek.execute("PRAGMA user_version").fetchone()[0]
    finally:
        peek.close()

    typer.echo(f"db:               {target}")
    typer.echo(f"current version:  {before}")
    typer.echo(f"library version:  {SCHEMA_VERSION}")

    if check:
        return

    if before == SCHEMA_VERSION:
        typer.echo("already up to date — no migration needed")
        return

    with _open_store(target, capture_path="cli.migrate") as store:
        after = store._conn.execute("PRAGMA user_version").fetchone()[0]
    if after != SCHEMA_VERSION:
        typer.echo(
            f"cairntir: migration remains at schema {after}; run `cairntir reindex` "
            f"to rebuild the semantic index and reach schema {SCHEMA_VERSION}.",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(f"migrated to:      {after}")


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _load_or_init_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise typer.BadParameter(f"{path} is not a JSON object")
    return loaded


GREETING_BEGIN_MARKER: str = POLICY_BEGIN_MARKER
GREETING_END_MARKER: str = POLICY_END_MARKER
GREETING_BODY: str = MEMORY_POLICY
"""Backward-compatible names for the now host-neutral memory policy."""


def _upsert_greeting(path: Path, *, body: str = GREETING_BODY) -> str:
    """Idempotently install the host-neutral policy into a Markdown file."""
    return upsert_marked_policy(path, body=body)


@app.command("init")
def init_cmd(
    host: str = typer.Option(
        "claude",
        "--host",
        help=f"Agent host to configure: {', '.join(SUPPORTED_HOSTS)}, or all.",
    ),
    user: bool = typer.Option(
        False,
        "--user",
        help="Configure the selected host(s) at user scope. Without this flag,"
        " configuration is project-local.",
    ),
    force: bool = typer.Option(
        False, "--force", help="Refresh Cairntir-owned entries even when already present."
    ),
    no_greeting: bool = typer.Option(
        False,
        "--no-greeting",
        "--no-policy",
        help="Skip installing the memory-first startup policy. --no-greeting"
        " remains as a backward-compatible alias.",
    ),
) -> None:
    """Connect any supported agent host, or all of them, to one Cairntir store.

    Existing JSON, TOML, and instruction-file content is preserved. Cairntir
    only replaces blocks carrying its own markers and refuses ambiguous
    conflicts.
    """
    requested = host.strip().lower()
    if requested == "all":
        hosts: tuple[HostName, ...] = SUPPORTED_HOSTS
    elif requested in SUPPORTED_HOSTS:
        hosts = (requested,)
    else:
        choices = ", ".join((*SUPPORTED_HOSTS, "all"))
        typer.echo(f"cairntir: unknown host {host!r}; choose {choices}", err=True)
        raise typer.Exit(code=2)

    scope: HostScope = "user" if user else "project"
    failures = 0
    for selected in hosts:
        try:
            result = configure_host(
                selected,
                scope=scope,
                root=Path.cwd(),
                home=Path.home(),
                force=force,
                install_policy=not no_greeting,
            )
        except HostConfigurationError as exc:
            failures += 1
            typer.echo(f"cairntir: {selected} configuration failed: {exc}", err=True)
            continue

        location = f" in {result.registration_path}" if result.registration_path else ""
        if selected == "claude" and result.registration == "unchanged":
            typer.echo(f"cairntir already registered at {scope} scope{location}")
        else:
            typer.echo(
                f"registered cairntir MCP server for {selected} "
                f"at {scope} scope{location} ({result.registration})"
            )
            if selected == "claude" and result.registration == "already registered":
                typer.echo(
                    "If its launcher is stale, refresh it with "
                    "`cairntir init --user --force --host claude`."
                )
        if selected == "claude" and result.policy_path is not None:
            typer.echo(f"greeting preamble {result.policy} at {result.policy_path}")
        elif result.policy_path is None:
            typer.echo(f"{selected}: policy {result.policy}")
            if selected == "cursor":
                _echo_manual_cursor_rule()
        else:
            typer.echo(f"{selected}: policy {result.policy} at {result.policy_path}")
        if selected == "claude" and force:
            clear_checkpoint()

    if failures:
        raise typer.Exit(code=1)
    _warn_if_embedding_model_unavailable()
    typer.echo("restart the configured agent host(s) so they reload MCP and policy settings.")


def _warn_if_embedding_model_unavailable() -> None:
    """Say so when a registered host could not use memory yet.

    Registration succeeds without the embedding model, and the server a host
    starts never downloads it. This reads the local cache only: it downloads
    nothing and writes nothing.
    """
    try:
        embedding_space_id(production_embedding_provider())
    except (EmbeddingError, ConfigError) as exc:
        typer.echo(
            "cairntir: registered, but the embedding model is not available yet, "
            f"so a host cannot use memory: {exc}",
            err=True,
        )
        typer.echo(
            "cairntir: run `cairntir setup` once with network access to fetch and check it.",
            err=True,
        )


def _setup_smoke_test() -> None:
    """Write a drawer, read it back, fail loudly if anything is off."""
    from cairntir.memory.taxonomy import Drawer, Layer

    with _open_store(capture_path="cli.setup") as store:
        saved = store.add(
            Drawer(
                wing="cairntir",
                room="setup",
                content="cairntir setup smoke test — if you can read this, it works",
                layer=Layer.ESSENTIAL,
                metadata={"source": "setup"},
            )
        )
        if saved.id is None:
            raise RuntimeError("store.add returned no id")
        fetched = store.get(saved.id)
        if fetched is None or "smoke test" not in fetched.content:
            raise RuntimeError("smoke test drawer did not round-trip")


def _emoji_step(num: int, total: int, title: str) -> None:
    """Print a numbered step header (plain ASCII for terminal compatibility)."""
    typer.echo()
    typer.echo(typer.style(f"[{num}/{total}] {title}", fg=typer.colors.CYAN, bold=True))


def _emoji_ok(message: str) -> None:
    typer.echo(typer.style(f"  ok   {message}", fg=typer.colors.GREEN))


def _emoji_warn(message: str) -> None:
    typer.echo(typer.style(f"  warn {message}", fg=typer.colors.YELLOW))


def _emoji_fail(message: str) -> None:
    typer.echo(typer.style(f"  fail {message}", fg=typer.colors.RED))


def _emoji_tip(message: str) -> None:
    typer.echo(typer.style(f"  tip  {message}", fg=typer.colors.BLUE))


def _echo_manual_cursor_rule() -> None:
    """Print the paste-ready User Rule Cursor cannot install from a file."""
    typer.echo(f"  {CURSOR_USER_RULE_PASTE_HINT}")
    typer.echo()
    for line in MEMORY_POLICY.strip().splitlines():
        typer.echo(f"  {line}")
    typer.echo()


def _setup_wire_user_hosts(*, force: bool) -> None:
    """Register every supported host at user scope. Missing CLIs are skipped."""
    home = Path.home()
    root = Path.cwd()
    for selected in SUPPORTED_HOSTS:
        try:
            result = configure_host(
                selected,
                scope="user",
                root=root,
                home=home,
                force=force,
                install_policy=True,
            )
        except HostConfigurationError as exc:
            _emoji_warn(f"{selected}: {exc}")
            continue
        location = f" in {result.registration_path}" if result.registration_path else ""
        _emoji_ok(f"{selected} MCP {result.registration}{location}")
        if result.policy_path is None:
            _emoji_warn(f"{selected}: {result.policy}")
        else:
            _emoji_ok(f"{selected} policy {result.policy} at {result.policy_path}")
        if selected == "claude" and force:
            clear_checkpoint()


@app.command("setup")
def setup_cmd(
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Accept every default without prompting. Use in scripts and CI.",
    ),
    home: Path | None = typer.Option(None, "--home", help="Override the Cairntir home directory."),  # noqa: B008
) -> None:
    """Interactive setup wizard. The one command a new user ever types.

    Walks you through: confirming which Python interpreter will be pinned,
    choosing where Cairntir's memory lives, registering every supported
    host at user scope (Claude Code, Codex, Cursor, Qwen Code — missing
    CLIs are skipped, not fatal), printing the Cursor User Rule that
    Cursor cannot install from a file, running a smoke test, and telling
    you exactly what to do next.

    This is the command the docs and the README both point at. If you
    only ever run one Cairntir command in your life, this is it.
    """
    import os
    import shutil
    import subprocess
    import sys

    total = 8

    # ---- Step 1: detect hosts — never fail --------------------------------
    _emoji_step(1, total, "Looking for agent hosts")
    for name in ("claude", "codex"):
        path = shutil.which(name)
        if path is None:
            _emoji_warn(f"`{name}` is not on PATH — {name} user-scope MCP will be skipped")
        else:
            try:
                version = subprocess.run(  # noqa: S603
                    [path, "--version"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
            except OSError:
                version = name
            _emoji_ok(f"found {version or name}")
    _emoji_ok("Cursor and Qwen Code are wired via config files; no CLI required")

    # ---- Step 2: Python interpreter ---------------------------------------
    _emoji_step(2, total, "Confirming Python interpreter")
    python = sys.executable
    _emoji_ok(f"pinning to {python}")
    in_venv = hasattr(sys, "real_prefix") or sys.prefix != sys.base_prefix
    if in_venv:
        _emoji_warn("this Python lives inside a virtual environment")
        _emoji_tip(
            "Cairntir will register this exact absolute path, so every host "
            "will find it regardless of which venv is active. If you delete or "
            "move this venv, re-run `cairntir setup`."
        )

    # ---- Step 3: cairntir_home --------------------------------------------
    _emoji_step(3, total, "Choosing where Cairntir's memory lives")
    if home is not None:
        os.environ["CAIRNTIR_HOME"] = str(home.expanduser().resolve())
    resolved_home = cairntir_home()
    _emoji_ok(f"memory directory: {resolved_home}")
    if home is not None:
        _emoji_tip(
            "to make this override permanent, set the CAIRNTIR_HOME environment "
            "variable in your shell profile."
        )
    else:
        _emoji_tip(
            "to move this later, set the CAIRNTIR_HOME environment variable "
            "before launching your agent host."
        )

    # ---- Step 4: register every host at user scope ------------------------
    _emoji_step(4, total, "Registering MCP servers at user scope")
    if not yes:
        confirm = typer.confirm(
            "This will register Cairntir for Claude Code, Codex, Cursor, and "
            "Qwen Code at user scope (skipping any host whose CLI is missing). "
            "Proceed?",
            default=True,
        )
        if not confirm:
            _emoji_warn("skipped host registration — run `cairntir init --host all --user` later.")
        else:
            _setup_wire_user_hosts(force=False)
    else:
        _setup_wire_user_hosts(force=False)

    # ---- Step 5: Cursor User Rule (manual paste) --------------------------
    _emoji_step(5, total, "Cursor User Rule")
    _emoji_warn("Cursor user-scope MCP is a file; the User Rule is not")
    _echo_manual_cursor_rule()
    _emoji_tip("project-local `cairntir init --host cursor` writes the rule automatically")

    # ---- Step 6: initialize / migrate the store --------------------------
    _emoji_step(6, total, "Initializing the memory store")
    try:
        _open_store(capture_path="cli.setup").close()
    except MemoryStoreError as exc:
        _emoji_fail(f"could not initialize store: {exc}")
        raise typer.Exit(code=1) from exc
    except EmbeddingError as exc:
        # A new store cannot be created without the embedding model.
        _emoji_fail(f"could not initialize store: the embedding model is unavailable: {exc}")
        _emoji_tip(
            "Fix the model error, then run `cairntir setup` again. "
            "Any completed host registrations are already saved."
        )
        raise typer.Exit(code=1) from exc
    _emoji_ok(f"store ready at {db_path()}")

    # ---- Step 7: pre-warm the production embedder ------------------------
    _emoji_step(7, total, "Pre-warming the embedder model (one-time download)")
    _emoji_tip(
        f"this downloads the ONNX model used for semantic search "
        f"({PRODUCTION_MODEL}) and caches it under {model_cache_dir()}. "
        "Successful warmup checks model loading; startup and retrieval performance "
        "depend on the host and workload."
    )
    try:
        provider = production_embedding_provider()
        provider.embed(["cairntir setup warmup probe"])
    except Exception as exc:  # noqa: BLE001 — we want to log + continue, not crash setup
        _emoji_warn(f"embedder warmup did not complete: {type(exc).__name__}: {exc}")
        _emoji_tip(
            "semantic operation remains unverified. Check the reported model/cache "
            "error before retrying; an offline host cannot fetch missing assets. "
            "Re-run `cairntir setup` later to retry the warmup."
        )
    else:
        _emoji_ok("embedder model cached and ready")

    # ---- Step 8: smoke test -----------------------------------------------
    _emoji_step(8, total, "Smoke test: local write + read by ID")
    try:
        _setup_smoke_test()
    except (MemoryStoreError, EmbeddingError, RuntimeError) as exc:
        _emoji_fail(f"smoke test failed: {exc}")
        raise typer.Exit(code=1) from exc
    _emoji_ok("local write + read round-trip passed")
    _emoji_tip("semantic recall is not tested by this direct read; host connection is unverified")

    # ---- Done -------------------------------------------------------------
    typer.echo()
    typer.echo(typer.style("Local store check passed; host verification remains.", bold=True))
    typer.echo("Review any skipped or failed host configuration and warmup warnings above.")
    typer.echo()
    typer.echo("Next:")
    typer.echo("  1. Fully quit the host you use — not just close the window.")
    typer.echo("  2. Reopen it in any folder.")
    typer.echo(
        "  3. Ask it to save a harmless, unique test task with cairntir_remember and a checkpoint."
    )
    typer.echo("     Require the actual tool receipt; keep the wing, task_id and revision.")
    typer.echo()
    typer.echo(
        "  4. In a fresh chat, call cairntir_handoff with the same wing/task_id and resume=true."
    )
    typer.echo("     Use cairntir_get to compare the exact saved text and current task revision.")
    typer.echo(
        "  A promise to call a tool is not a receipt. Missing or stale results remain unverified."
    )
    typer.echo()
    typer.echo("Learn more:  docs/how-to-use.md")
    typer.echo("Troubleshoot: cairntir status     # shows wings + drawer counts")
    typer.echo("Optional:    python -m cairntir.daemon   # spool capture; not started by setup")
    typer.echo("Recipes:     cairntir recipe-list        # CLI-only; agents do not see these")


@app.command("recipe-list")
def recipe_list_cmd() -> None:
    """List every recipe discovered under docs/recipes/ and ~/.claude/recipes/."""
    from cairntir.recipes import discover_recipes, recipe_search_paths

    paths = recipe_search_paths()
    typer.echo(f"search paths ({len(paths)}):")
    for p in paths:
        typer.echo(f"  {p}")
    contracts = discover_recipes()
    if not contracts:
        typer.echo("no recipes found.")
        return
    typer.echo(f"\n{len(contracts)} recipe(s):")
    for c in contracts:
        typer.echo(f"  {c.name} v{c.version}  -> {c.output_wing}")
        typer.echo(f"    {c.description}")
        if c.source_path is not None:
            typer.echo(f"    source: {c.source_path}")


@app.command("recipe-run")
def recipe_run_cmd(
    name: str,
    input_args: list[str] = typer.Option(  # noqa: B008
        [],
        "--input",
        "-i",
        help="Input as KEY=VALUE. Repeat for multiple inputs.",
    ),
    claim: str | None = typer.Option(
        None,
        "--claim",
        help="Falsifiable claim for the reason step. Prompted if the recipe"
        " chains reason and this is omitted.",
    ),
    predicted: str | None = typer.Option(
        None,
        "--predicted",
        help="Predicted outcome for the reason step. Prompted if omitted.",
    ),
    observed: str | None = typer.Option(
        None,
        "--observed",
        help="Observed outcome for the reason step. Prompted if omitted.",
    ),
    success: bool | None = typer.Option(
        None,
        "--success/--fail",
        help="Verdict for the reason step. Prompted if omitted.",
    ),
    delta: str = typer.Option(
        "",
        "--delta",
        help="Optional surprise: how reality differed even if the prediction held.",
    ),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Stable retry key. Reusing it with identical evidence replays the recipe result "
        "without duplicate writes; reusing it with changed evidence is refused.",
    ),
) -> None:
    """Execute a named recipe with the given inputs.

    Zero network calls. If the recipe chains the ``reason`` skill, the
    CLI collects claim / prediction / observation / verdict via flags or
    prompts and accepts an optional surprise delta via `--delta` — no LLM runs
    inside Cairntir.
    """
    from cairntir.recipes import RecipeError, RecipeRunner, discover_recipes

    if not db_path().exists():
        typer.echo("cairntir: no store yet \u2014 run `cairntir setup` first.", err=True)
        raise typer.Exit(code=1)

    contracts = {c.name: c for c in discover_recipes()}
    contract = contracts.get(name)
    if contract is None:
        typer.echo(
            f"cairntir: recipe {name!r} not found. Known: {sorted(contracts) or '(none)'}",
            err=True,
        )
        raise typer.Exit(code=1)

    inputs: dict[str, object] = {}
    for raw in input_args:
        if "=" not in raw:
            typer.echo(f"cairntir: --input {raw!r} must be KEY=VALUE", err=True)
            raise typer.Exit(code=1)
        key, value = raw.split("=", 1)
        spec = contract.input_spec(key.strip())
        if spec is None:
            typer.echo(
                f"cairntir: recipe {name!r} has no input named {key!r}",
                err=True,
            )
            raise typer.Exit(code=1)
        inputs[key.strip()] = _coerce_input(value, spec.type)

    from cairntir.production import (
        ManualProposer,
        NullRunner,
        StoreBackedBeliefs,
        StoreBackedMemory,
    )

    needs_reason = "reason" in contract.skills
    if needs_reason:
        if claim is None:
            claim = typer.prompt(f"claim (for recipe {contract.name!r})")
        if predicted is None:
            predicted = typer.prompt("predicted outcome")
        if observed is None:
            observed = typer.prompt("observed outcome")
        if success is None:
            success = typer.confirm("did the prediction hold?", default=False)
    else:
        # Crucible / quality-only recipes don't drive the reason loop;
        # the runner still needs a proposer and runner to satisfy the
        # constructor, but they are never called. Use placeholders.
        claim = claim or ""
        predicted = predicted or ""
        observed = observed or ""
        success = success if success is not None else True

    store = _open_store(capture_path="cli.recipe")
    try:
        recipe_runner = RecipeRunner(
            memory=StoreBackedMemory(store=store),
            beliefs=StoreBackedBeliefs(store=store),
            proposer=ManualProposer(
                claim=claim or "(no claim)",
                predicted_outcome=predicted or "(no predicted outcome)",
            ),
            runner=NullRunner(observed=observed, success=success, delta=delta),
        )
        try:
            result = recipe_runner.run(
                contract,
                inputs,
                idempotency_key=idempotency_key,
            )
        except (RecipeError, ValueError) as exc:
            typer.echo(f"cairntir: recipe execution failed: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    finally:
        store.close()

    typer.echo(f"recipe {result.recipe_name} executed.")
    typer.echo(f"  seed drawer: #{result.seed_drawer_id} in wing {result.output_wing!r}")
    for skill, drawer_ids in result.skill_drawer_ids.items():
        ids = ", ".join(f"#{i}" for i in drawer_ids)
        typer.echo(f"  {skill}: {ids}")


def _coerce_input(raw: str, type_name: str) -> object:
    """Turn a CLI string into the type the recipe declared.

    The recipe contract accepts ``string``, ``url``, ``integer``,
    ``boolean``. Unknown types would have been rejected at load time.
    """
    if type_name in ("string", "url"):
        return raw
    if type_name == "integer":
        try:
            return int(raw)
        except ValueError as exc:
            raise typer.BadParameter(f"expected integer, got {raw!r}: {exc}") from exc
    if type_name == "boolean":
        truthy = {"1", "true", "yes", "on", "y", "t"}
        falsy = {"0", "false", "no", "off", "n", "f"}
        lowered = raw.strip().lower()
        if lowered in truthy:
            return True
        if lowered in falsy:
            return False
        raise typer.BadParameter(f"expected boolean, got {raw!r}")
    raise typer.BadParameter(f"unknown input type {type_name!r}")


def main() -> None:
    """Module entry point for ``python -m cairntir``."""
    app()


def _claude_session_input(binding: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    if not binding.is_absolute():
        raise ValueError("binding path must be absolute")
    values = json.loads(binding.read_text(encoding="utf-8"))
    event = json.load(sys.stdin)
    if not isinstance(values, dict) or not isinstance(event, dict):
        raise TypeError("binding and event must be JSON objects")
    return values, event


@app.command("claude-session-start")
def claude_session_start(binding: Annotated[Path, typer.Option("--binding")]) -> None:
    """Deliver a fixed, read-only Cairntir brief to Claude SessionStart."""
    from cairntir.access import AccessDenied, ScopedStore, startup_token, validate_startup
    from cairntir.hosts import _claude_session_binding, compose_claude_session_start

    global _startup_grant
    previous = _startup_grant
    try:
        values, event = _claude_session_input(binding)
        fixed = _claude_session_binding(values)
        token = startup_token()
        if token is None:
            raise AccessDenied("startup brief requires CAIRNTIR_GRANT_FILE")
        validate_startup(fixed.store_path, token)
        _startup_grant = token
        with _open_store(path=fixed.store_path, read_only=True) as store:
            result = compose_claude_session_start(
                cast(ScopedStore, store), binding=values, event=event
            )
        typer.echo(json.dumps(result, ensure_ascii=False))
    except (CairntirError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
        typer.echo(f"cairntir: startup brief unavailable: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _startup_grant = previous


if __name__ == "__main__":
    main()
