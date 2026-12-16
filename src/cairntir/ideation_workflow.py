"""Connect provisional audience evidence to host-authored, source-bound production drafts."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Annotated, Any

import typer

from cairntir import ideation_angles as angles
from cairntir import ideation_audience as audience
from cairntir import ideation_channels as channels
from cairntir import ideation_outlines as outlines
from cairntir.errors import CairntirError, ProjectionError
from cairntir.memory.embeddings import HashEmbeddingProvider, production_embedding_provider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import WriteProvenance

app = typer.Typer(
    help="Rank host drafts and prepare a source-linked production plan.", no_args_is_help=True
)
_Record = dict[str, Any]
_VAULT = "cairntir-sync"
_ROOM = "ideation-workflow"


def _digest(data: object) -> str:
    return channels._sha(channels._canonical(data))


def _read(path: Path, keys: set[str]) -> _Record:
    with path.open("rb") as source:
        data = source.read(524289)
    if len(data) > 524288:
        raise ProjectionError(f"{path.name} exceeds 512 KiB")
    return channels._exact(channels._json(data, "INVALID_INPUT"), keys)


def _response(folder: Path, name: str, brief: _Record, idea: str | None = None) -> _Record:
    keys = {"candidates", "done"} if idea is None else {"responses"}
    packet = _read(folder / f"{name}.json", keys | {"brief_sha256", "model_id"})
    channels._text(packet["model_id"], 112)
    if packet["brief_sha256"] != _digest(brief):
        raise ProjectionError(f"{name} response does not match the audience brief")
    if idea is None:
        return packet
    rows = packet["responses"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ProjectionError(f"{name} responses must be a list of drafts")
    matches = [row for row in rows if row.get("idea_id") == idea]
    if len(matches) != 1:
        raise ProjectionError(f"Supply exactly one {name} response for the selected idea {idea}")
    return {"model_id": packet["model_id"], **matches[0]}


@dataclass(frozen=True)
class _AngleFile:
    data: _Record

    @property
    def identity(self) -> dict[str, str]:
        return {
            "kind": "host_response",
            "model_id": self.data["model_id"],
            "prompt_version": "host.v1",
        }

    def generate(self, bundle: _Record) -> _Record:
        answer = {
            "actual_model": self.data["model_id"],
            "done": self.data["done"],
            "candidates": self.data["candidates"],
        }
        return {
            **answer,
            "raw_request_sha256": angles._sha(angles._canonical(bundle)),
            "raw_response_sha256": angles._sha(angles._canonical(answer)),
        }


@dataclass(frozen=True)
class _ResponseFile:
    identity: _Record
    body: bytes

    def prepare(self, input_bytes: bytes, output_schema: _Record) -> bytes:
        return channels._request(input_bytes, output_schema)

    def generate(self, request_bytes: bytes, *, cancel: Event | None = None) -> bytes:
        if cancel is not None and cancel.is_set():
            raise channels.ChannelError("CANCELLED", "host input cancelled")
        return self.body


def _bind_audience(path: Path, vault: Path, wing: str, brief: _Record) -> _Record:
    profile, evidence, _ = audience._validate_request(
        brief["profile"], brief["evidence"], "provisional", None
    )
    with closing(angles._connection(path)) as conn:
        if (
            angles._exists(conn, "cairntir_audience_revisions")
            and conn.execute(
                "SELECT 1 FROM cairntir_audience_revisions WHERE wing=? LIMIT 1", (wing,)
            ).fetchone()
        ):
            current = angles._ready_audience(conn, vault, wing)
            if current["profile"] != profile or current["evidence"] != evidence:
                raise ProjectionError(
                    "Audience changed. Prepare fresh drafts for the current audience."
                )
            return current
    if any(item["kind"] != "inferred" for item in evidence.values()):
        raise ProjectionError("New host briefs require inferred audience evidence")
    return audience.publish_audience_revision(
        path, vault, wing, profile, evidence, idempotency_key="host-" + _digest([profile, evidence])
    )


def _ranked(path: Path, vault: Path, wing: str) -> _Record:
    current = audience.get_audience_revision(path, vault, wing)
    ranked = angles.get_angle_set(path, vault, wing)
    if ranked["currentness"] != "current" or ranked["projection_status"] != "ready":
        raise ProjectionError("The audience or ranked angle projection is no longer current")
    return {
        "wing": wing,
        "status": "ranked",
        "audience_revision": ranked["audience_revision"],
        "audience": current["profile"],
        "evidence": current["evidence"],
        "angle_revision": ranked["revision"],
        "objectives": ranked["objectives"],
        "angles": ranked["candidates"],
        "provisional_id": ranked["automatic_choice"],
        "selection_history": ranked["selection_history"],
        "attribution": ranked["generation_provenance"],
        "human_confirmation": False,
        "vault_paths": [
            current["snapshot_path"],
            ranked["snapshot_path"],
            ranked["current_note_path"],
        ],
    }


def _selection(rank: _Record, vault: Path, idea: str) -> _Record:
    candidate = next((row for row in rank["angles"] if row["id"] == idea), None)
    if candidate is None:
        raise ProjectionError("Select an angle ID from the ranked set")
    profile_note, angle_note, _ = rank["vault_paths"]

    def source(sid: str, note: str, anchor: str, excerpt: str) -> _Record:
        path = channels._safe_path(Path(note))
        return {
            "source_id": sid,
            "path": path.relative_to(vault).as_posix(),
            "sha256": channels._sha(path.read_bytes()),
            "anchor": anchor,
            "excerpt": excerpt,
            "excerpt_sha256": channels._sha(excerpt.encode()),
        }

    excerpt = audience._markdown(candidate["angle"])
    selection = {
        "kind": "ranked_provisional",
        "idea_id": idea,
        "title": candidate["angle"],
        "selected_text": excerpt,
        "selection_reason": candidate["relevance"],
        "attribution": "caller_supplied",
        "human_confirmation": False,
        "sources": [
            source("angle", angle_note, f"## {candidate['rank']}. {idea}: ", excerpt),
            source(
                "audience",
                profile_note,
                "## Profile",
                audience._markdown(rank["audience"]["audience"]["value"]),
            ),
        ],
    }
    channels._sources(channels._selection(selection), vault)
    return selection


def _drafts(
    folder: Path, brief: _Record, selection: _Record
) -> tuple[_ResponseFile, _Record, _ResponseFile]:
    idea = selection["idea_id"]
    channel = _response(folder, "channels", brief, idea)
    model = channel.pop("model_id")
    transport = {"endpoint": None, "timeout_seconds": None}
    adapter = _ResponseFile(
        {**transport, "kind": "host_response", "prompt_version": "i03.v1", "model_id": model},
        channels._canonical(channel),
    )
    if channel.get("angle") != selection["title"]:
        raise ProjectionError("Channel response does not match the selected angle")
    draft = channels._output(
        channel.get("response"), {"selection": selection, "profiles": channels._PROFILES}
    )
    spec = channels._exact(
        brief["outline_request"],
        {"hook_id", "format_id", "finished_length", "production_constraints"},
    )
    hook = next(
        (item for item in draft["adaptations"] if item["channel_id"] == spec["hook_id"]), None
    )
    result = _response(folder, "outlines", brief, idea)
    channels._exact(result, {"model_id", "idea_id", "hook", "done", "done_reason", "response"})
    if hook is None or hook["format_id"] != spec["format_id"] or result["hook"] != hook["hook"]:
        raise ProjectionError("Outline does not match the selected channel hook and format")
    request = {
        **spec,
        "idea_id": idea,
        "request_id": idea,
        "audience": brief["profile"]["audience"]["value"],
    }
    # V1 reserves its native transport for live Ollama. Files use its unverified injection contract.
    label = "host-file:" + result["model_id"]
    envelope = {
        "model": label,
        "done": result["done"],
        "done_reason": result["done_reason"],
        "response": channels._canonical(result["response"]).decode(),
    }
    outline_adapter = _ResponseFile(
        {
            **transport,
            "kind": "fixture",
            "transport": "injected_fixture",
            "model_id": label,
            "schema_version": "cairntir.outline-output.v1",
            "prompt_version": "i05.v1",
        },
        channels._canonical(envelope),
    )
    return adapter, request, outline_adapter


def _reopen(store: DrawerStore, vault: Path, ranked: _Record) -> _Record:
    rows = store.list_by(wing=ranked["wing"], room=_ROOM, limit=1)
    if not rows:
        return ranked
    receipt = channels._json(rows[0].content)
    if receipt["angle_revision"] != ranked["angle_revision"]:
        return ranked
    idea = receipt["selected_id"]
    ref = receipt["outline_ref"]
    if ref["wing"] != ranked["wing"] or rows[0].metadata.get("derived_from") != [ref["drawer_id"]]:
        raise ProjectionError("Workflow references an unrelated outline")
    graph = outlines._load(store, ref, vault)
    saved = graph["receipt"]
    selection = _selection(ranked, vault, idea)
    if saved["context"]["selection"] != selection:
        raise ProjectionError("Outline origin differs from the selected angle")
    channel_ref = saved["context"]["ref"]
    draft = channels.get_channel_set(
        store, channel_ref, source_root=vault, current_profiles=list(channels._PROFILES)
    )
    if draft["currentness"] != "current":
        raise ProjectionError("Channel profiles or source evidence have changed")
    channel_dir = vault / _VAULT / ranked["wing"] / "channels"
    paths = [
        channel_dir / "sources" / (draft["origin_ref"]["content_sha256"] + ".md"),
        channel_dir / "versions" / (channel_ref["content_sha256"] + ".md"),
    ]
    source, version, _ = channels._notes(channel_ref, channels._graph(store, channel_ref), draft)
    immutable, owned, projection = outlines._notes(graph)
    for path, expected in [
        (paths[0], source),
        (paths[1], version),
        *((vault / key, data) for key, data in immutable.items()),
    ]:
        if channels._safe_path(path).read_bytes() != expected:
            raise ProjectionError("Projected evidence has changed")
    for relative, body in owned.items():
        before = channels._safe_path(vault / relative).read_bytes()
        if outlines._owned(before, body) != before:
            raise ProjectionError("The generated outline has changed")
    paths.extend(vault / name for name in projection["paths"])
    (item,) = saved["outlines"]
    plan = item["outline"]
    return {
        **ranked,
        "status": "complete",
        "selected_id": idea,
        "selection_mode": receipt["selection_mode"],
        "channel_ref": channel_ref,
        "outline_ref": ref,
        "generation_provenance": {
            "channels": draft["generation_provenance"],
            "outline": saved["generation_provenance"],
        },
        "channels": [{**adaptation, "idea_id": idea} for adaptation in draft["adaptations"]],
        "assumptions": draft["assumptions"],
        "outline": {
            "idea_id": idea,
            "title": plan["title"],
            "hook": plan["opening"],
            "points": plan["key_points"],
            "transitions": plan["bridges"],
            "close": plan["close"],
            "action": plan["cta"],
            "length": plan["finished_length"],
            "production_notes": plan["production_notes"],
            "assumptions": plan["assumptions"],
        },
        "actions": item["actions"],
        "vault_paths": [*ranked["vault_paths"], *map(str, paths)],
    }


def _run(
    store: DrawerStore,
    path: Path,
    vault: Path,
    wing: str,
    brief_path: Path,
    folder: Path,
    select: str | None,
    use_provisional: bool,
) -> _Record:
    if select is not None and use_provisional:
        raise ProjectionError("Choose either --select or --use-provisional")
    brief = _read(brief_path, {"brief", "profile", "evidence", "objectives", "outline_request"})
    supplied = _response(folder, "angles", brief)
    bound = _bind_audience(path, vault, wing, brief)
    result = angles.generate_angle_set(
        path,
        vault,
        wing,
        brief=brief["brief"],
        objectives=brief["objectives"],
        idempotency_key="host-" + _digest([bound["revision"], supplied]),
        adapter=_AngleFile(supplied),
    )
    ranked = _ranked(path, vault, wing)
    if (
        result["revision"] != ranked["angle_revision"]
        or bound["revision"] != ranked["audience_revision"]
    ):
        raise ProjectionError("The requested ranking or audience has been superseded")
    if select is None and not use_provisional:
        return ranked
    idea = ranked["provisional_id"] if use_provisional else select
    if not isinstance(idea, str) or not idea:
        raise ProjectionError("The ranking does not identify a usable selection")
    selection = _selection(ranked, vault, idea)
    adapter, request, outline_adapter = _drafts(folder, brief, selection)
    profiles = list(channels._PROFILES)
    draft = channels.generate_channel_set(
        store,
        wing=wing,
        selection=selection,
        profiles=profiles,
        source_root=vault,
        idempotency_key=_digest([selection, adapter.identity, channels._sha(adapter.body)]),
        adapter=adapter,
    )
    saved = outlines.generate_outline_set(
        store,
        wing=wing,
        context={"kind": "i03", "ref": draft["ref"]},
        requests=[request],
        source_root=vault,
        adapter=outline_adapter,
        idempotency_key=_digest([draft["ref"], request, channels._sha(outline_adapter.body)]),
    )
    channel_notes = channels.project_channel_set(
        store, draft["ref"], vault_path=vault, source_root=vault, current_profiles=profiles
    )
    if channel_notes["projection_status"] != "ready":
        raise ProjectionError(f"Channel projection failed: {channel_notes['projection_error']}")
    outline_notes = outlines.project_outline_set(
        store, saved["ref"], vault_path=vault, source_root=vault
    )
    if outline_notes["projection_status"] != "ready":
        raise ProjectionError(f"Outline projection failed: {outline_notes['projection_error']}")
    if select is not None:
        angles.steer_angle_set(
            path,
            vault,
            wing,
            set_revision=result["revision"],
            candidate_id=select,
            reason="Caller selected this angle for production.",
            idempotency_key=_digest([result["revision"], select]),
        )
        angles.project_angle_set(path, vault, wing)
    current = _ranked(path, vault, wing)
    if current["angle_revision"] != result["revision"]:
        raise ProjectionError("Audience or angle set changed during draft preparation")
    receipt = {
        "angle_revision": current["angle_revision"],
        "selected_id": idea,
        "selection_mode": "provisional" if use_provisional else "caller_steering",
        "outline_ref": saved["ref"],
    }
    content = channels._canonical(receipt).decode()
    with store.transaction():
        rows = store.list_by(wing=wing, room=_ROOM, limit=1)
        if not rows or rows[0].content != content:
            store.add(
                Drawer(
                    wing=wing,
                    room=_ROOM,
                    content=content,
                    metadata={
                        "kind": "cairntir.ideation-workflow.v1",
                        "derived_from": [saved["ref"]["drawer_id"]],
                    },
                ),
                provenance=WriteProvenance.create(host="cli", capture_path="ideation_workflow"),
            )
        return _reopen(store, vault, current)


def _execute(
    path: Path,
    vault: Path,
    wing: str,
    offline_demo: bool,
    *,
    brief: Path | None = None,
    responses: Path | None = None,
    select: str | None = None,
    use_provisional: bool = False,
) -> None:
    try:
        channels._ident(wing, wing=True)
        channels._safe_path(vault, directory=True)
        path, vault = audience._paths(path, vault, wing)
        provider = HashEmbeddingProvider() if offline_demo else production_embedding_provider()
        with DrawerStore(path, provider, read_only=brief is None) as db:
            if brief is None or responses is None:
                receipt = _reopen(db, vault, _ranked(path, vault, wing))
            else:
                receipt = _run(db, path, vault, wing, brief, responses, select, use_provisional)
    except (CairntirError, OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        typer.echo(f"cairntir ideation: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(json.dumps(receipt, ensure_ascii=False, indent=2))


_Demo = Annotated[
    bool,
    typer.Option("--offline-demo", help="Use hash embeddings only in a disposable demo store."),
]


@app.command()
def run(
    store: Annotated[Path, typer.Option("--store")],
    vault: Annotated[Path, typer.Option("--vault")],
    wing: Annotated[str, typer.Option("--wing")],
    brief: Annotated[Path, typer.Option("--brief")],
    responses: Annotated[Path, typer.Option("--responses")],
    select: Annotated[
        str | None, typer.Option("--select", help="Choose a ranked angle ID.")
    ] = None,
    use_provisional: Annotated[
        bool, typer.Option("--use-provisional", help="Use the top-ranked angle.")
    ] = False,
    offline_demo: _Demo = False,
) -> None:
    """Rank host responses. Select an angle to save a channel and production plan."""
    _execute(
        store,
        vault,
        wing,
        offline_demo,
        brief=brief,
        responses=responses,
        select=select,
        use_provisional=use_provisional,
    )


@app.command()
def show(
    store: Annotated[Path, typer.Option("--store")],
    vault: Annotated[Path, typer.Option("--vault")],
    wing: Annotated[str, typer.Option("--wing")],
    offline_demo: _Demo = False,
) -> None:
    """Verify and reopen the saved ranking and latest production plan."""
    _execute(store, vault, wing, offline_demo)
