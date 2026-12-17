"""MCP stdio server exposing Cairntir's host-neutral tools.

Run directly with ``python -m cairntir.mcp.server`` — see ``.mcp.json``. The
server holds a single :class:`~cairntir.mcp.backend.CairntirBackend`
instance backed by the store at :func:`cairntir.config.db_path`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any, Final, cast

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import ValidationError

from cairntir import __version__
from cairntir.config import db_path
from cairntir.diagnostics import trace as _trace
from cairntir.errors import CairntirError, EmbeddingError, MCPError
from cairntir.handoff import DEFAULT_BUDGET_CHARS
from cairntir.hosts import MCP_SERVER_INSTRUCTIONS, TRANSCRIPT_HOSTS
from cairntir.mcp import code_mode as plans
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import embedding_space_id, production_embedding_provider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import canonical_wing
from cairntir.provenance import TrustLevel, WriteProvenance
from cairntir.transcript import DEFAULT_RECOVERY_BUDGET_CHARS, RecoveryContext
from cairntir.update import maybe_check_in_background, pending_update_banner

_SERVER_NAME = "cairntir"


_WARMUP_ENABLE_ENV_VAR: Final[str] = "CAIRNTIR_ENABLE_EMBEDDER_WARMUP"
"""Set to a truthy value to opt INTO the post-handshake embedder warmup.

The warmup is disabled by default because the legacy model provider once
raced a background load against a synchronous semantic request and wedged
the MCP transport. FastEmbed is now the production provider, but background
model initialization stays opt-in until concurrency is proven across every
supported platform. ``cairntir setup`` performs a safe foreground pre-warm.
"""

_WARMUP_PROBE: Final[str] = "cairntir embedder warmup"
"""The text the warmup thread embeds. Content is irrelevant — only the
side effect (loading the model) matters."""


def _hotfix_tool_spec() -> types.Tool:
    """Return the discriminated schema for the bounded hotfix interface."""
    text = {"type": "string", "minLength": 1}
    sha256 = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    string_list = {
        "type": "array",
        "items": text,
        "uniqueItems": True,
    }
    nonempty_strings = {**string_list, "minItems": 1}
    evidence = {
        "type": "array",
        "items": {"type": "integer", "minimum": 1},
        "minItems": 1,
        "uniqueItems": True,
    }

    def obj(
        properties: dict[str, Any],
        required: tuple[str, ...] = (),
        *,
        additional: bool | dict[str, Any] = False,
    ) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "additionalProperties": additional,
        }
        if required:
            schema["required"] = list(required)
        return schema

    check = obj(
        {
            "passed": {"const": True},
            "detail": text,
            "evidence_ids": evidence,
        },
        ("passed", "detail", "evidence_ids"),
    )
    verdict = obj(
        {
            "verdict": {"type": "string", "enum": ["pass", "fail", "inconclusive"]},
            "detail": text,
            "evidence_ids": evidence,
        },
        ("verdict", "detail", "evidence_ids"),
    )
    payloads: dict[str, dict[str, Any]] = {
        "open": obj(
            {
                "title": text,
                "stage": text,
                "symptom": text,
                "acceptance": nonempty_strings,
                "non_goals": string_list,
                "evidence_ids": {**evidence, "minItems": 0},
                "failure_class": text,
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 2},
            },
            ("title", "stage", "symptom", "acceptance"),
        ),
        "recommend": obj(
            {
                "candidates": {
                    "type": "array",
                    "minItems": 1,
                    "items": obj(
                        {
                            "id": text,
                            "summary": text,
                            "evidence_ids": evidence,
                            "precedent_case_ids": string_list,
                            "state_change": text,
                            "reversible": {"type": "boolean"},
                            "risk": {"type": "string", "enum": ["low", "medium", "high"]},
                        },
                        (
                            "id",
                            "summary",
                            "evidence_ids",
                            "state_change",
                            "reversible",
                            "risk",
                        ),
                    ),
                }
            },
            ("candidates",),
        ),
        "authorize": obj(
            {
                "authority_id": text,
                "sequence": {"type": "integer", "minimum": 1},
                "previous_sequence": {"type": ["integer", "null"], "minimum": 0},
                "candidate_id": text,
                "candidate_hash": sha256,
                "plan_hash": sha256,
                "toolchain_hash": sha256,
                "target": text,
                "executor": text,
                "capabilities": nonempty_strings,
                "allowed_actions": nonempty_strings,
                "prohibited_actions": string_list,
                "required_checks": nonempty_strings,
                "evidence_ids": evidence,
            },
            (
                "authority_id",
                "sequence",
                "candidate_id",
                "candidate_hash",
                "plan_hash",
                "toolchain_hash",
                "target",
                "executor",
                "capabilities",
                "allowed_actions",
                "required_checks",
                "evidence_ids",
            ),
        ),
        "preflight": obj(
            {
                "authority_hash": sha256,
                "inspector": text,
                "observed_bindings": obj(
                    {
                        "candidate_hash": sha256,
                        "plan_hash": sha256,
                        "toolchain_hash": sha256,
                        "target": text,
                    },
                    ("candidate_hash", "plan_hash", "toolchain_hash", "target"),
                ),
                "capabilities": nonempty_strings,
                "observed_state_hash": sha256,
                "checks": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": check,
                },
            },
            (
                "authority_hash",
                "inspector",
                "observed_bindings",
                "capabilities",
                "observed_state_hash",
                "checks",
            ),
        ),
        "record_attempt": obj(
            {
                "authority_hash": sha256,
                "executor": text,
                "executed_actions": nonempty_strings,
                "state_hash_before": sha256,
                "state_hash_after": sha256,
                "outcome": {"type": "string", "enum": ["pass", "fail", "inconclusive"]},
                "summary": text,
                "evidence_ids": evidence,
                "artifacts": {
                    "type": "array",
                    "items": obj({"name": text, "sha256": sha256}, ("name", "sha256")),
                },
                "rollback_ref": text,
            },
            (
                "authority_hash",
                "executor",
                "executed_actions",
                "state_hash_before",
                "state_hash_after",
                "outcome",
                "summary",
                "evidence_ids",
                "rollback_ref",
            ),
        ),
        "rollback": obj(
            {
                "authority_hash": sha256,
                "rollback_executor": text,
                "verifier": text,
                "rollback_ref": text,
                "observed_state_hash": sha256,
                "summary": text,
                "evidence_ids": evidence,
            },
            (
                "authority_hash",
                "rollback_executor",
                "verifier",
                "rollback_ref",
                "observed_state_hash",
                "summary",
                "evidence_ids",
            ),
        ),
        "verify": obj(
            {
                "authority_hash": sha256,
                "verifier": text,
                "observed_state_hash": sha256,
                "results": {
                    "type": "object",
                    "minProperties": 1,
                    "additionalProperties": verdict,
                },
            },
            ("authority_hash", "verifier", "observed_state_hash", "results"),
        ),
        "settle": obj(
            {
                "disposition": {
                    "type": "string",
                    "enum": ["complete", "blocked", "exhausted"],
                },
                "observed_outcome": text,
                "resolution": text,
                "delta": text,
                "blocker": text,
                "smallest_unblock": text,
                "budget_exhausted": text,
                "evidence_ids": evidence,
            },
            ("disposition", "observed_outcome", "evidence_ids"),
        ),
        "status": obj({}),
    }
    variants: list[dict[str, Any]] = []
    for action, payload in payloads.items():
        properties = {
            "action": {"const": action},
            "wing": text,
            "case_id": text,
            "idempotency_key": text,
            "payload": payload,
        }
        required = ["action", "wing"]
        if action != "open":
            required.append("case_id")
        if action != "status":
            required.extend(("payload", "idempotency_key"))
        variants.append(
            {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            }
        )
    return types.Tool(
        name="cairntir_hotfix",
        description=(
            "Run the append-only bounded hotfix protocol. Start with action=open; "
            "then follow legal_actions in each receipt. Cairntir records and validates "
            "evidence, authority, ordering, attempts, rollback, and settlement but never "
            "executes the repair itself."
        ),
        inputSchema={"type": "object", "oneOf": variants},
    )


def _tool_specs() -> list[types.Tool]:
    specs = [
        types.Tool(
            name="cairntir_remember",
            description=(
                "Store a verbatim memory drawer in a wing/room. When the memory is "
                "about specific code, add metadata.anchors so cairntir_recall_for_change "
                "can surface it later from a diff alone. Always pass 'model' with your "
                "own model id -- Cairntir cannot discover it any other way. "
                "Pass checkpoint to start or save a resumable task: revision 0 creates "
                "a task from the exact request in content; subsequent revisions use "
                "content for progress. Save the returned task_id and revision. "
                "Retry identical writes with the same idempotency_key."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing", "room", "content"],
                "properties": {
                    "wing": {"type": "string"},
                    "room": {"type": "string"},
                    "content": {"type": "string"},
                    "reference_origin": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "Originating physical store UUID for copied references. "
                            "Known-foreign numeric drawer references require "
                            "portable bundle import."
                        ),
                    },
                    "checkpoint": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "expected_revision",
                            "idempotency_key",
                            "status",
                            "completed",
                            "outstanding",
                            "next_action",
                            "evidence_ids",
                        ],
                        "properties": {
                            "task_id": {"type": "string", "minLength": 1},
                            "expected_revision": {"type": "integer", "minimum": 0},
                            "idempotency_key": {"type": "string", "minLength": 1},
                            "status": {"enum": ["active", "completed", "cancelled"]},
                            "completed": {
                                "type": "array",
                                "items": {"type": "string", "minLength": 1},
                            },
                            "outstanding": {
                                "type": "array",
                                "items": {"type": "string", "minLength": 1},
                            },
                            "next_action": {"type": "string"},
                            "evidence_ids": {
                                "type": "array",
                                "uniqueItems": True,
                                "items": {"type": "integer", "minimum": 1},
                            },
                        },
                    },
                    "layer": {
                        "type": "string",
                        "enum": ["identity", "essential", "on_demand", "deep"],
                        "default": "on_demand",
                    },
                    "metadata": {
                        "type": "object",
                        "description": (
                            "Free-form JSON. 'anchors' is the one reserved key; it is "
                            "validated on write and the write is rejected if malformed."
                        ),
                        "properties": {
                            "anchors": {
                                "type": "array",
                                "description": (
                                    "Code locations this drawer is about. A list of "
                                    "OBJECTS, not a list of path strings."
                                ),
                                "items": {
                                    "type": "object",
                                    "required": ["path"],
                                    "properties": {
                                        "path": {
                                            "type": "string",
                                            "description": (
                                                "Repo-relative path, e.g. "
                                                "'src/cairntir/memory/store.py'."
                                            ),
                                        },
                                        "symbol": {
                                            "type": "string",
                                            "description": (
                                                "Optional function or class name the "
                                                "drawer is about."
                                            ),
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "model": {
                        "type": "string",
                        "description": (
                            "The model id YOU are running as, e.g. 'claude-opus-5' or "
                            "'gpt-5'. Always pass it. No host discloses this to Cairntir, "
                            "so you are the only party who knows; leaving it out records "
                            "'unknown' forever and that drawer can never be attributed. "
                            "State your own id, never guess another agent's."
                        ),
                    },
                    "anchors": {
                        "type": "array",
                        "description": (
                            "Code this drawer is about. PASS THIS whenever the drawer "
                            "mentions a file -- it is the only retrieval path that works "
                            "without anyone asking the right question, because it fires "
                            "from the files a later change touches. Repo-relative paths "
                            "you have actually seen; never guess a path, a wrong anchor "
                            "is worse than none. Equivalent to metadata.anchors; pass one "
                            "or the other, not both."
                        ),
                        "items": {
                            "type": "object",
                            "required": ["path"],
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": (
                                        "Repo-relative path, e.g. 'src/cairntir/cli.py'."
                                    ),
                                },
                                "symbol": {
                                    "type": "string",
                                    "description": (
                                        "Optional function or class name the drawer is about."
                                    ),
                                },
                            },
                        },
                    },
                    "claim": {
                        "type": "string",
                        "description": (
                            "The load-bearing assertion this drawer makes, in one line. "
                            "Pair it with predicted_outcome so the store can later be "
                            "checked against reality."
                        ),
                    },
                    "predicted_outcome": {
                        "type": "string",
                        "description": (
                            "A FALSIFIABLE prediction: what you expect to observe if the "
                            "claim is true, specific enough that a later session can tell "
                            "whether it happened. Write one on any drawer recording a "
                            "decision. Settle it later with cairntir_settle."
                        ),
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_settle",
            description=(
                "Close an open prediction by recording what actually happened. Settles by "
                "APPENDING an observation drawer that supersedes the prediction -- the "
                "original is never rewritten, because a store that edits its own "
                "predictions cannot be used to check whether it was right."
            ),
            inputSchema={
                "type": "object",
                "required": ["drawer_id", "observed_outcome"],
                "properties": {
                    "drawer_id": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "The drawer carrying the predicted_outcome to settle.",
                    },
                    "observed_outcome": {
                        "type": "string",
                        "description": "What actually happened. Be concrete and verifiable.",
                    },
                    "held": {
                        "type": "boolean",
                        "description": (
                            "THE VERDICT: did the prediction come true? Pass it explicitly "
                            "whenever you also write a delta. held and delta answer DIFFERENT "
                            "questions -- a prediction can land exactly while the route to it "
                            "surprises you, and that is the case most worth a delta. Omitted "
                            "with no delta means it held; omitted WITH a delta means the "
                            "verdict is unknown and calibration will skip this settlement "
                            "rather than guess."
                        ),
                    },
                    "delta": {
                        "type": "string",
                        "description": (
                            "The surprise: how reality differed from the prediction, including "
                            "when the outcome was right but the path was not. This is the "
                            "signal that lets the store learn. Writing one NEVER counts against "
                            "your calibration by itself -- pass held to say what the verdict was."
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": "The model id YOU are running as. Always pass it.",
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_recall",
            description=(
                "Semantic search across stored drawers. By default hits come back "
                "as snippets — enough to route, not enough to answer. Pass "
                "full_content=N to get the top N hits with COMPLETE content, and "
                "skip the cairntir_get round trip for the drawer that actually "
                "answers. Pass budget_chars for a structured response whose complete "
                "serialized MCP result fits that character ceiling. Whole evidence "
                "includes provenance and hashes; omitted hits have bounded routing "
                "receipts. With a budget, full_content=0 returns IDs without snippets. "
                "Omit budget_chars to retain the legacy text response."
            ),
            inputSchema={
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string"},
                    "wing": {"type": "string"},
                    "room": {"type": "string"},
                    "limit": {"type": "integer", "default": 10, "minimum": 1},
                    "budget_chars": {
                        "type": "integer",
                        "minimum": 1024,
                        "maximum": 262144,
                        "description": (
                            "Optional complete serialized MCP result ceiling in characters, "
                            "including JSON escaping and omission receipts. Whole evidence "
                            "or explicit omissions; excludes outer JSON-RPC framing."
                        ),
                    },
                    "full_content": {
                        "type": "integer",
                        "default": 0,
                        "minimum": 0,
                        "description": (
                            "Deliver the top N hits with complete content instead "
                            "of snippets. 0 (default) keeps snippet-only output. "
                            "A large N cannot flood the context — delivery stops "
                            "when the budget is spent and the rest come back as "
                            "named snippets."
                        ),
                    },
                    # No `budget_chars` property here on purpose. The ceiling is
                    # enforced (see CairntirBackend.recall), but exposing a new
                    # tunable would make this a MINOR under
                    # docs/release-cadence.md's tiebreak, and 1.4.1 is a
                    # fixes-only patch. The knob rides the next MINOR, alongside
                    # the matching parameters handoff and session_start expose.
                },
            },
        ),
        types.Tool(
            name="cairntir_get",
            description=(
                "Fetch one complete, verbatim drawer by id as structured JSON. "
                "Numeric ids are local to the connected store. Pass origin expectations "
                "when following a transferred reference."
            ),
            inputSchema={
                "type": "object",
                "required": ["drawer_id"],
                "properties": {
                    "drawer_id": {"type": "integer", "minimum": 1},
                    "expected_identity": {"type": "string", "format": "uuid"},
                    "expected_source_store_id": {"type": "string", "format": "uuid"},
                    "expected_content_sha256": {
                        "type": "string",
                        "pattern": "^[0-9a-f]{64}$",
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_cross_recall",
            description=(
                "Semantic search across EVERY wing. Use when a question might find "
                "its answer in a different project than the active one."
            ),
            inputSchema={
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "default": 10, "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_recall_for_change",
            description=(
                "Structural recall: given the files a change touches, return the "
                "drawers anchored to them. Answers the question the caller did NOT "
                "think to ask. Only drawers carrying metadata.anchors participate, "
                "so an empty result means nothing was ever written about those "
                "files. Does not flag staleness."
            ),
            inputSchema={
                "type": "object",
                "required": ["files"],
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": (
                            "Changed file paths. Absolute or repo-relative, either separator style."
                        ),
                    },
                    "wing": {"type": "string"},
                    "rooms": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional narrowing to known code-facing rooms.",
                    },
                    "limit": {"type": "integer", "default": 20, "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_handoff",
            description=(
                "START HERE. One call returning one composed brief for a wing: the "
                "operating protocol, the most recent session deltas, open questions, "
                "and — when you pass files — the memory anchored to the code you are "
                "about to touch. Prefer this over cairntir_session_start when you are "
                "resuming work; session_start lists what exists, handoff gives you "
                "what you need to start. Drawers come back WHOLE, never truncated. "
                "Anything that did not fit the budget is listed by id and size so you "
                "can spend one cairntir_get on exactly what you want instead of a "
                "blind recall. The default drawer-only path is deterministic and "
                "prompt-cache friendly; opt-in transcript recovery reflects host changes. "
                "Pass task for read-only relevant current evidence as JSON under a full "
                "response budget, with exclusions, conflicts and abstention receipts. "
                "Task mode requires cached local embeddings and separate transcript recovery. "
                "Pass resume=true to discover an active saved task, or task_id to resume "
                "a specific task without repeating its request. Resume returns the exact "
                "request and checkpoint as inert evidence, needs no embeddings, and is "
                "mutually exclusive with task search, files and transcript recovery."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing"],
                "properties": {
                    "wing": {"type": "string"},
                    "task": {
                        "type": "string",
                        "description": "Task for relevant, current evidence as bounded JSON.",
                    },
                    "resume": {
                        "type": "boolean",
                        "default": False,
                        "description": "Discover an active task; ambiguity requires selection.",
                    },
                    "task_id": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Resume this saved task; no request text is required.",
                    },
                    "candidate_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Task scan ceiling; incompleteness is disclosed.",
                    },
                    "budget_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "default": DEFAULT_BUDGET_CHARS,
                        "description": (
                            "Character ceiling on drawer content normally; with task, "
                            "on complete JSON text and serialized MCP CallToolResult. "
                            "Outer JSON-RPC framing is excluded. Whole evidence only; "
                            "token counts are estimates, not billing measurements."
                        ),
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Optional paths you are about to change. Adds the drawers "
                            "structurally anchored to them — the memory you would not "
                            "have known to ask for."
                        ),
                    },
                    "max_deltas": {
                        "type": "integer",
                        "minimum": 1,
                        "default": 8,
                        "description": "How many recent session drawers to consider.",
                    },
                    "recover_transcripts": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Opt in to bounded recovery from the configured host's most "
                            "recent non-live transcript. Read-only; never stores messages."
                        ),
                    },
                    "recovery_budget_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "default": DEFAULT_RECOVERY_BUDGET_CHARS,
                        "description": (
                            "Separate hard ceiling for recovered transcript message content. "
                            "Whole messages are returned or named, never truncated."
                        ),
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_session_start",
            description=(
                "Load 4-layer context plus active discoveries for a wing. "
                "Pure SQL — never triggers the embedder. Use cairntir_recall "
                "for semantic search after the session is loaded. NOTE: this "
                "returns a truncated stub per drawer, which is a routing index "
                "rather than an answer. If you are resuming work, cairntir_handoff "
                "gives you whole drawers under a budget and is usually the better "
                "first call."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing"],
                "properties": {
                    "wing": {"type": "string"},
                    "budget_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Optional hard ceiling on returned drawer content, in "
                            "characters (roughly 4 chars per token). Whole drawers are "
                            "dropped to stay under it and listed by id; none is ever cut "
                            "in half. Unset means no ceiling, which is the expensive path."
                        ),
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_discover",
            description=(
                "Record an evidence-backed emergent pattern or positive capability gain. "
                "Tell the user after recording it. Use novelty=user when it is new to "
                "the user, cairntir when Cairntir's behavior differs from its baseline, "
                "and general only when external research supports broader novelty."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing", "title", "summary", "novelty", "evidence_ids"],
                "properties": {
                    "wing": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "novelty": {
                        "type": "string",
                        "enum": ["user", "cairntir", "general"],
                    },
                    "evidence_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                    },
                    "state": {
                        "type": "string",
                        "enum": [
                            "signal",
                            "candidate",
                            "corroborated",
                            "promoted",
                            "rejected",
                            "expired",
                        ],
                        "default": "signal",
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_discovery_transition",
            description=(
                "Append a reviewed lifecycle transition for a discovery. "
                "Never rewrites or deletes the earlier learning record."
            ),
            inputSchema={
                "type": "object",
                "required": ["drawer_id", "state", "note"],
                "properties": {
                    "drawer_id": {"type": "integer", "minimum": 1},
                    "state": {
                        "type": "string",
                        "enum": [
                            "signal",
                            "candidate",
                            "corroborated",
                            "promoted",
                            "rejected",
                            "expired",
                        ],
                    },
                    "note": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="cairntir_discoveries",
            description="List the current leaves of the append-only Discovery Ledger.",
            inputSchema={
                "type": "object",
                "properties": {
                    "wing": {"type": "string"},
                    "state": {
                        "type": "string",
                        "enum": [
                            "signal",
                            "candidate",
                            "corroborated",
                            "promoted",
                            "rejected",
                            "expired",
                        ],
                    },
                    "limit": {"type": "integer", "default": 100, "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_learning_log",
            description=(
                "Read the easy-to-access Human Learning Log of candidate, "
                "corroborated, and promoted discoveries."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "wing": {"type": "string"},
                    "include_candidates": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "default": 100, "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_discover_scan",
            description=(
                "Propose conservative discovery candidates from repeated "
                "prediction/observation episodes. Never auto-promotes."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing"],
                "properties": {
                    "wing": {"type": "string"},
                    "min_observations": {
                        "type": "integer",
                        "default": 3,
                        "minimum": 2,
                    },
                    "confidence_threshold": {
                        "type": "number",
                        "default": 0.8,
                        "exclusiveMinimum": 0.5,
                        "maximum": 1.0,
                    },
                },
            },
        ),
        types.Tool(
            name="cairntir_calibration",
            description=(
                "Show empirical prediction success, uncertainty, unresolved "
                "predictions, belief mass, and contradictions for a wing."
            ),
            inputSchema={
                "type": "object",
                "required": ["wing"],
                "properties": {"wing": {"type": "string"}},
            },
        ),
        types.Tool(
            name="cairntir_codeglass_record",
            description=(
                "Store an evidence-cited WHAT/HOW/WHERE/WHEN/WHY walkthrough. "
                "Each non-unknown section must contain a [source:...] citation."
            ),
            inputSchema={
                "type": "object",
                "required": [
                    "wing",
                    "target",
                    "reader_level",
                    "what",
                    "how",
                    "where",
                    "when",
                    "why",
                    "evidence_ids",
                    "glossary",
                    "danger_zones",
                ],
                "properties": {
                    "wing": {"type": "string"},
                    "target": {"type": "string"},
                    "reader_level": {
                        "type": "string",
                        "enum": ["novice", "intermediate", "expert"],
                    },
                    "what": {"type": "string"},
                    "how": {"type": "string"},
                    "where": {"type": "string"},
                    "when": {"type": "string"},
                    "why": {"type": "string"},
                    "evidence_ids": {
                        "type": "array",
                        "items": {"type": "integer", "minimum": 1},
                        "minItems": 1,
                    },
                    "glossary": {"type": "string"},
                    "danger_zones": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="cairntir_codeglass_teachback",
            description=(
                "Record two or three reviewed teach-back answers. Use phase=immediate "
                "after the walkthrough and phase=delayed later to measure retention."
            ),
            inputSchema={
                "type": "object",
                "required": ["walkthrough_id", "phase", "responses"],
                "properties": {
                    "walkthrough_id": {"type": "integer", "minimum": 1},
                    "phase": {
                        "type": "string",
                        "enum": ["immediate", "delayed"],
                    },
                    "responses": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "required": ["question", "answer", "score"],
                            "properties": {
                                "question": {"type": "string"},
                                "answer": {"type": "string"},
                                "score": {
                                    "type": "number",
                                    "minimum": 0.0,
                                    "maximum": 1.0,
                                },
                            },
                        },
                    },
                    "mastered_concepts": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "misunderstood_concepts": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "idempotency_key": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="cairntir_codeglass_retention",
            description=(
                "Compare immediate and delayed CodeGlass teach-back scores and "
                "show mastered concepts and concepts to revisit."
            ),
            inputSchema={
                "type": "object",
                "required": ["walkthrough_id"],
                "properties": {
                    "walkthrough_id": {"type": "integer", "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_timeline",
            description="Chronological view of drawers in a wing mentioning an entity.",
            inputSchema={
                "type": "object",
                "required": ["wing", "entity"],
                "properties": {
                    "wing": {"type": "string"},
                    "entity": {"type": "string"},
                    "limit": {"type": "integer", "default": 50, "minimum": 1},
                },
            },
        ),
        types.Tool(
            name="cairntir_audit",
            description="Run the Quality skill over a wing.",
            inputSchema={
                "type": "object",
                "required": ["wing"],
                "properties": {"wing": {"type": "string"}},
            },
        ),
        types.Tool(
            name="cairntir_crucible",
            description="Stress-test a claim with the Crucible skill.",
            inputSchema={
                "type": "object",
                "required": ["claim"],
                "properties": {"claim": {"type": "string"}},
            },
        ),
    ]
    specs.append(_hotfix_tool_spec())
    specs.append(
        types.Tool(
            name="cairntir_correct",
            description=(
                "Append an explicit correction to a drawer read with cairntir_get. "
                "Supply that drawer's portable_identity and exact content hash; "
                "the original remains verbatim and linked as historical evidence. "
                "Retry an uncertain result with the same idempotency_key."
            ),
            inputSchema={
                "type": "object",
                "required": [
                    "wing",
                    "source_drawer_id",
                    "source_identity",
                    "source_sha256",
                    "content",
                    "idempotency_key",
                ],
                "properties": {
                    "wing": {"type": "string"},
                    "source_drawer_id": {"type": "integer", "minimum": 1},
                    "source_identity": {
                        "type": "string",
                        "minLength": 1,
                        "description": "The drawer's portable_identity from cairntir_get.",
                    },
                    "source_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
                    "content": {"type": "string", "minLength": 1},
                    "idempotency_key": {
                        "type": "string",
                        "minLength": 1,
                        "description": "A canonical UUID you generate; reuse it to retry.",
                    },
                    "model": {"type": "string"},
                },
            },
        )
    )
    return specs


_WING_READ_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "cairntir_handoff",
        "cairntir_session_start",
        "cairntir_recall",
        "cairntir_recall_for_change",
        "cairntir_timeline",
        "cairntir_discoveries",
        "cairntir_learning_log",
        "cairntir_calibration",
    }
)
"""Tools that only read. They accept a folder-style wing name and say how it was read.

A tool that writes keeps refusing such a name, and the refusal suggests the
hyphenated spelling: a write lands under the name the caller actually chose.
"""


def _dispatch(backend: CairntirBackend, name: str, args: dict[str, Any]) -> str:
    match name:
        case "cairntir_remember":
            return backend.remember(**args)
        case "cairntir_correct":
            return backend.correct(**args)
        case "cairntir_settle":
            return backend.settle(**args)
        case "cairntir_recall":
            if "budget_chars" in args:
                return backend.recall_bounded(**args)
            return backend.recall(**args)
        case "cairntir_get":
            return backend.get(**args)
        case "cairntir_cross_recall":
            return backend.cross_recall(**args)
        case "cairntir_recall_for_change":
            return backend.recall_for_change(**args)
        case "cairntir_handoff":
            return backend.handoff(**args)
        case "cairntir_session_start":
            return backend.session_start(**args)
        case "cairntir_discover":
            return backend.discover(**args)
        case "cairntir_discovery_transition":
            return backend.transition_discovery(**args)
        case "cairntir_discoveries":
            return backend.discoveries(**args)
        case "cairntir_learning_log":
            return backend.learning_log(**args)
        case "cairntir_discover_scan":
            return backend.discover_scan(**args)
        case "cairntir_calibration":
            return backend.calibration(**args)
        case "cairntir_codeglass_record":
            return backend.codeglass_record(**args)
        case "cairntir_codeglass_teachback":
            return backend.codeglass_teachback(**args)
        case "cairntir_codeglass_retention":
            return backend.codeglass_retention(**args)
        case "cairntir_timeline":
            return backend.timeline(**args)
        case "cairntir_audit":
            return backend.audit(**args)
        case "cairntir_crucible":
            return backend.crucible(**args)
        case "cairntir_hotfix":
            return backend.hotfix(**args)
        case _:
            raise CairntirError(f"unknown tool {name!r}")


def _code_server(source: plans.BackendSource) -> Server[Any, Any]:
    server: Server[Any, Any] = Server(
        _SERVER_NAME, version=__version__, instructions=plans.INSTRUCTIONS
    )
    mode = plans.CodeMode(_tool_specs(), _dispatch)

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return plans.tool_specs()

    # Validate both layers together without echoing raw input in SDK errors.
    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        try:
            text = mode.call(name, arguments, source)
        except (CairntirError, ValueError, RecursionError) as exc:
            message = str(exc) if isinstance(exc, MCPError) else type(exc).__name__
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"[cairntir error] {message}")],
                isError=True,
            )
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)])

    return server


def build_server(backend: CairntirBackend, *, code_mode: bool = False) -> Server[Any, Any]:
    """Build a :class:`Server` wired to ``backend``.

    The first eligible tool call appends a separate update content block if
    a newer Cairntir is on PyPI. The banner is opt-out via the
    ``CAIRNTIR_DISABLE_UPDATE_CHECK`` environment variable. Subsequent
    calls in the same session do not repeat the banner — repetition is
    noise, not signal.

    The handshake carries :data:`~cairntir.hosts.MCP_SERVER_INSTRUCTIONS`, so a
    host that registered the server without installing a policy file is still
    told that nothing is saved unless it calls ``cairntir_remember``.
    """
    if code_mode:
        return _code_server(lambda: nullcontext(backend))
    server: Server[Any, Any] = Server(_SERVER_NAME, version=__version__)
    # Set after construction so the constructor call keeps the exact text the
    # report-sdk-version mutation in scripts/verify_mutations.py targets.
    server.instructions = MCP_SERVER_INSTRUCTIONS
    mode = plans.CodeMode(_tool_specs(), _dispatch)
    update_banner_shown = False

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return _tool_specs()

    @server.call_tool()
    async def _call(
        name: str, arguments: dict[str, Any]
    ) -> list[types.TextContent] | types.CallToolResult:
        from cairntir.access import ScopedStore

        nonlocal update_banner_shown
        wing_note = None
        wing_hint = ""
        given_wing = arguments.get("wing")
        if isinstance(given_wing, str) and canonical_wing(given_wing) != given_wing:
            intended = canonical_wing(given_wing)
            if name in _WING_READ_TOOLS:
                arguments = {**arguments, "wing": intended}
                wing_note = (
                    f"[cairntir note] wing {given_wing!r} was read as {intended!r}. "
                    "Use that spelling from now on."
                )
            else:
                wing_hint = f" Did you mean wing {intended!r}?"
        checkpoint_mode = name == "cairntir_remember" and arguments.get("checkpoint") is not None
        resume_mode = name == "cairntir_handoff" and (
            arguments.get("resume", False) or arguments.get("task_id") is not None
        )
        task_mode = (
            isinstance(backend._store, ScopedStore)
            or name == "cairntir_correct"
            or (name == "cairntir_recall" and "budget_chars" in arguments)
            or checkpoint_mode
            or resume_mode
            or (name == "cairntir_handoff" and arguments.get("task") is not None)
        )
        if not task_mode:
            _trace(f"_call enter name={name!r} args_keys={sorted(arguments.keys())}")
        try:
            text = mode.route(backend, name, arguments)
            if not task_mode:
                _trace(f"_call dispatch ok name={name!r} text_len={len(text)}")
        except CairntirError as exc:
            if not task_mode:
                _trace(f"_call CairntirError name={name!r} msg={exc}")
            text = f"[cairntir error] {exc}{wing_hint}"
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=text)], isError=True
            )
        except ValidationError as exc:
            # Pydantic ValidationError is raised by Drawer construction when
            # the caller's arguments fail wing/room/content validation. It
            # does NOT inherit from ValueError or CairntirError in pydantic
            # v2, so the previous CairntirError-only catch let it crash the
            # tool call as a raw framework error. Surface it as a clean
            # message — the caller (an LLM) can read the field path and
            # retry with a corrected argument.
            text = f"[cairntir error] invalid argument: {_format_validation_error(exc)}{wing_hint}"
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=text)], isError=True
            )

        content = [types.TextContent(type="text", text=text)]
        if wing_note is not None and not task_mode:
            content.append(types.TextContent(type="text", text=wing_note))
        if not task_mode and not update_banner_shown:
            banner = pending_update_banner()
            if banner is not None:
                content.append(types.TextContent(type="text", text=banner))
            update_banner_shown = True

        if not task_mode:
            _trace(f"_call returning name={name!r} final_len={len(text)}")
        return content

    return server


def build_unavailable_server(reason: str) -> Server[Any, Any]:
    """Build a server that completes the handshake and reports why memory is unavailable.

    A new store needs the embedding model before it can be created. When the
    model is missing or fails validation, exiting before the handshake leaves
    the host with a closed connection and no cause. This server lists the same
    tools and answers every call with the cause and the command that fixes it.
    It opens no store and saves nothing.
    """
    guidance = (
        "Cairntir memory is not available. No memories were read or saved. "
        "Run `cairntir setup` in a terminal, then restart this host's Cairntir server."
    )
    notice = f"{guidance} Cause: {reason}"
    # Keyword form: scripts/verify_mutations.py targets the positional
    # construction in build_server and requires it to occur exactly once.
    server: Server[Any, Any] = Server(name=_SERVER_NAME, version=__version__)
    # Filenames and registry metadata in the exception are untrusted. Return
    # those details as tool errors, never as instructions to the host model.
    server.instructions = guidance

    @server.list_tools()
    async def _list() -> list[types.Tool]:
        return _tool_specs()

    # Arguments are not validated: no schema error may hide the cause.
    @server.call_tool(validate_input=False)
    async def _call(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"[cairntir error] {notice}")],
            isError=True,
        )

    return server


def _format_validation_error(exc: ValidationError) -> str:
    """Render a pydantic ValidationError as one short user-facing line.

    Pydantic's default repr is multi-line and includes a URL, which is
    noisy in a tool-response context. We pick the first error and
    summarize it: ``field: message`` is enough for the LLM caller to
    self-correct.
    """
    errors = exc.errors()
    if not errors:
        return str(exc)
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ())) or "<root>"
    message = first.get("msg", "validation failed")
    return f"{location}: {message}"


def _warmup_enabled() -> bool:
    raw = os.environ.get(_WARMUP_ENABLE_ENV_VAR, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def warm_embedder_in_background(store: DrawerStore) -> threading.Thread | None:
    """Spawn a daemon thread that loads the embedder model (opt-in).

    Returns ``None`` unless ``CAIRNTIR_ENABLE_EMBEDDER_WARMUP=1`` is set
    in the environment. It remains default-off because model providers may
    not make concurrent first-load guarantees.

    When enabled, the helper kicks off a single throwaway ``embed()``
    call in a daemon thread so the model loads in parallel with the
    MCP handshake. First-write latency drops from ~25s to ~0s in the
    happy case. Normal installations should use ``cairntir setup`` to
    pre-warm in the foreground instead.

    Failures are intentionally swallowed: a warmup miss simply means
    the next real ``embed()`` call surfaces the actual error to the
    user; crashing a background thread for a best-effort optimization
    would defeat the point.
    """
    if not _warmup_enabled():
        return None

    def _warm() -> None:
        try:
            store._embedder.embed([_WARMUP_PROBE])
        except (EmbeddingError, OSError):
            # Best-effort. The next real embed() call will surface the
            # real error path to the user; don't crash the daemon for a
            # warmup miss.
            return

    thread = threading.Thread(
        target=_warm,
        name="cairntir-embedder-warmup",
        daemon=True,
    )
    thread.start()
    return thread


async def _amain(*, host: str = "unknown", model: str = "unknown", code_mode: bool = False) -> None:
    from cairntir.access import bind_grant, startup_token, validate_startup

    token = startup_token()
    if token is not None:
        validate_startup(db_path(create=False), token)
    # Force HuggingFace Hub fully offline so local model providers never
    # try to revalidate cached assets against the network during load.
    # The model files are cached locally after first download; phoning
    # home on every server start adds latency and, on flaky/blocked
    # networks, can wedge the load indefinitely. Users who genuinely
    # need to download a new model should run a one-time download
    # outside the MCP server.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

    if code_mode:
        embedder = production_embedding_provider()

        @contextmanager
        def snapshot() -> Iterator[CairntirBackend]:
            # One fresh view per execution. Discovery never opens the database.
            store = DrawerStore(db_path(create=False), embedder, read_only=True)
            try:
                if token is not None:
                    store = cast(DrawerStore, bind_grant(store, token))
                yield CairntirBackend(store)
            finally:
                store.close()

        server = _code_server(snapshot)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
        return

    if token is None:
        _trace("amain start")
    # Kick off the background PyPI check so the *next* tool call (or
    # the one after) sees the latest-version cache. The check runs in
    # a daemon thread, fail-silent on network or permission errors.
    if token is None:
        maybe_check_in_background()
        _trace("update check spawned")

    try:
        database = db_path()
        provider = production_embedding_provider()
        if token is None and os.environ.get("HF_HUB_OFFLINE") == "1" and not database.exists():
            # New databases need an embedding space. Check the cache before
            # creating a database or starting FastEmbed's download retries.
            # Existing databases must retain read-by-ID access without a model.
            embedding_space_id(provider)
        store = DrawerStore(
            database,
            provider,
            automatic_backups=token is None,
            provenance=WriteProvenance.create(
                host=host,
                capture_path="mcp",
                trust=TrustLevel.AGENT_GENERATED,
                model=model,
            ),
        )
    except EmbeddingError as exc:
        # A scoped session keeps failing closed: its grant was validated
        # against a store this process could not open.
        if token is not None:
            raise
        _trace(f"store unavailable; serving the reason instead: {exc}")
        unavailable = build_unavailable_server(str(exc))
        async with stdio_server() as (read, write):
            await unavailable.run(read, write, unavailable.create_initialization_options())
        return
    if token is not None:
        try:
            # The facade implements permitted store operations and denies every other access.
            store = cast(DrawerStore, bind_grant(store, token))
        except BaseException:
            store.close()
            raise
    if token is None:
        _trace("DrawerStore opened")
    recovery_context = (
        RecoveryContext.current(host, live_session=True) if host in TRANSCRIPT_HOSTS else None
    )
    backend = CairntirBackend(store, recovery_context=recovery_context)

    # Warm the embedder while the asyncio handshake completes. The MCP
    # initialize JSON-RPC is mostly I/O-bound and releases the GIL often,
    # so the ONNX session can load in parallel. With fastembed as the
    # default provider, cold start is already ~5s instead of the 1-12 min
    # torch took, so this warmup is now an optional polish rather than a
    # survival mechanism — kept opt-in via CAIRNTIR_ENABLE_EMBEDDER_WARMUP
    # for the same race-safety reasons documented on
    # warm_embedder_in_background().
    if token is None:
        warm_embedder_in_background(store)
        _trace("warmup considered")

    server = build_server(backend)
    if token is None:
        _trace("server built; entering stdio_server")
    try:
        async with stdio_server() as (read, write):
            if token is None:
                _trace("stdio_server entered; starting server.run")
            await server.run(read, write, server.create_initialization_options())
    finally:
        store.close()


def main() -> None:
    """Entry point for the ``cairntir-mcp`` console script.

    Also reachable as ``python -m cairntir.mcp.server``. The console
    script is the registered command — see ``cairntir.cli._mcp_spec``
    and the ``[project.scripts]`` entry in ``pyproject.toml``.
    """
    parser = argparse.ArgumentParser(description="Run the Cairntir MCP stdio server")
    parser.add_argument("--host", default="unknown")
    parser.add_argument(
        "--code-mode", action="store_true", help="Expose only search and bounded read-only plans"
    )
    parser.add_argument("--model", default=os.environ.get("CAIRNTIR_MODEL", "unknown"))
    args = parser.parse_args()
    asyncio.run(_amain(host=args.host, model=args.model, code_mode=args.code_mode))


if __name__ == "__main__":
    main()
