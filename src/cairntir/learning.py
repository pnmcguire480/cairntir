"""Append-only Discovery Ledger and human-readable learning log.

Learning claims are memory, not hidden model state.  Every discovery is a
drawer with explicit novelty scope, lifecycle state, and evidence references.
Transitions append a superseding drawer so the complete reasoning trail
remains inspectable.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, cast

from cairntir.context import _exclusions
from cairntir.contracts import Store
from cairntir.errors import MemoryStoreError
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer, Layer
from cairntir.provenance import Sensitivity, TrustLevel

DiscoveryState = Literal[
    "signal",
    "candidate",
    "corroborated",
    "promoted",
    "rejected",
    "expired",
]
NoveltyScope = Literal["user", "cairntir", "general"]

DISCOVERY_STATES: Final[tuple[DiscoveryState, ...]] = (
    "signal",
    "candidate",
    "corroborated",
    "promoted",
    "rejected",
    "expired",
)
NOVELTY_SCOPES: Final[tuple[NoveltyScope, ...]] = ("user", "cairntir", "general")
DISCOVERY_ROOM: Final[str] = "discoveries"
_DISCOVERY_KIND: Final[str] = "cairntir.discovery"
_ACTIVE_STATES: Final[frozenset[DiscoveryState]] = frozenset(
    {"candidate", "corroborated", "promoted"}
)
_ALLOWED_TRANSITIONS: Final[dict[DiscoveryState, frozenset[DiscoveryState]]] = {
    "signal": frozenset({"candidate", "rejected", "expired"}),
    "candidate": frozenset({"corroborated", "rejected", "expired"}),
    "corroborated": frozenset({"promoted", "rejected", "expired"}),
    "promoted": frozenset({"rejected", "expired"}),
    "rejected": frozenset(),
    "expired": frozenset(),
}


def _registered_procedure(store: Store, drawer_id: int | None) -> bool:
    lookup = getattr(store, "is_registered_procedure", None)
    return drawer_id is not None and lookup is not None and bool(lookup(drawer_id))


@dataclass(frozen=True, slots=True)
class Discovery:
    """Structured projection of a Discovery Ledger drawer."""

    drawer_id: int
    wing: str
    title: str
    summary: str
    state: DiscoveryState
    novelty: NoveltyScope
    evidence_ids: tuple[int, ...]
    created_at: datetime
    supersedes_id: int | None
    confidence: float | None = None
    observation_count: int | None = None
    baseline: str | None = None
    counterexample_ids: tuple[int, ...] = ()
    next_test: str | None = None
    pattern_key: str | None = None
    evidence_fingerprint: str | None = None


def record_discovery(
    store: Store,
    *,
    wing: str,
    title: str,
    summary: str,
    novelty: NoveltyScope,
    evidence_ids: tuple[int, ...],
    state: DiscoveryState = "signal",
    supersedes_id: int | None = None,
    transition_note: str | None = None,
    confidence: float | None = None,
    observation_count: int | None = None,
    baseline: str | None = None,
    counterexample_ids: tuple[int, ...] = (),
    next_test: str | None = None,
    pattern_key: str | None = None,
    evidence_fingerprint: str | None = None,
) -> Discovery:
    """Append one evidence-backed discovery or lifecycle transition."""
    if _registered_procedure(store, supersedes_id):
        raise ValueError("registered procedures transition only through ProcedureBook")
    clean_title = title.strip()
    clean_summary = summary.strip()
    if not clean_title:
        raise ValueError("discovery title must be non-empty")
    if not clean_summary:
        raise ValueError("discovery summary must be non-empty")
    if state not in DISCOVERY_STATES:
        raise ValueError(f"invalid discovery state {state!r}")
    if novelty not in NOVELTY_SCOPES:
        raise ValueError(f"invalid novelty scope {novelty!r}")
    if not evidence_ids:
        raise ValueError("a discovery requires at least one evidence drawer id")
    if any(drawer_id < 1 for drawer_id in evidence_ids):
        raise ValueError("evidence drawer ids must be positive")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("discovery evidence drawer ids must be unique")
    if confidence is not None and not 0.0 <= confidence <= 1.0:
        raise ValueError("discovery confidence must be between 0 and 1")
    if observation_count is not None and observation_count < 1:
        raise ValueError("discovery observation_count must be positive")
    if any(drawer_id not in evidence_ids for drawer_id in counterexample_ids):
        raise ValueError("counterexamples must be included in evidence_ids")
    missing = [drawer_id for drawer_id in evidence_ids if store.get(drawer_id) is None]
    if missing:
        raise MemoryStoreError(f"discovery evidence drawer(s) do not exist: {missing}")

    if (
        novelty == "general"
        and state in {"corroborated", "promoted"}
        and (not transition_note or "external" not in transition_note.lower())
    ):
        raise ValueError(
            "general novelty cannot be corroborated/promoted without a "
            "transition note naming external research"
        )

    evidence_refs = ", ".join(f"cairntir://drawer/{item}" for item in evidence_ids)
    content_lines = [
        f"Discovery: {clean_title}",
        f"State: {state}",
        f"Novelty scope: {novelty}",
        "",
        clean_summary,
        "",
        f"Evidence: {evidence_refs}",
    ]
    if transition_note:
        content_lines.extend(("", f"Transition note: {transition_note.strip()}"))

    layer = Layer.ESSENTIAL if state in {"corroborated", "promoted"} else Layer.ON_DEMAND
    saved = store.add(
        Drawer(
            wing=wing,
            room=DISCOVERY_ROOM,
            content="\n".join(content_lines),
            layer=layer,
            metadata={
                "kind": _DISCOVERY_KIND,
                "discovery_title": clean_title,
                "discovery_summary": clean_summary,
                "discovery_state": state,
                "novelty_scope": novelty,
                "evidence_drawer_ids": list(evidence_ids),
                "transition_note": transition_note,
                "confidence": confidence,
                "observation_count": observation_count,
                "baseline": baseline,
                "counterexample_drawer_ids": list(counterexample_ids),
                "next_falsifying_test": next_test,
                "pattern_key": pattern_key,
                "evidence_fingerprint": evidence_fingerprint,
            },
            supersedes_id=supersedes_id,
        )
    )
    return _from_drawer(saved)


def transition_discovery(
    store: Store,
    *,
    drawer_id: int,
    state: DiscoveryState,
    note: str,
) -> Discovery:
    """Append a lifecycle transition that supersedes the current discovery."""
    if _registered_procedure(store, drawer_id):
        raise ValueError("registered procedures transition only through ProcedureBook")
    source = store.get(drawer_id)
    if source is None:
        raise MemoryStoreError(f"no drawer with id {drawer_id}")
    discovery = _from_drawer(source)
    clean_note = note.strip()
    if not clean_note:
        raise ValueError("a discovery transition requires a non-empty note")
    current_ids = {
        item.drawer_id for item in list_discoveries(store, wing=discovery.wing, limit=None)
    }
    if drawer_id not in current_ids:
        raise ValueError(
            f"discovery #{drawer_id} has already been superseded; transition its current leaf"
        )
    if state not in _ALLOWED_TRANSITIONS[discovery.state]:
        allowed = sorted(_ALLOWED_TRANSITIONS[discovery.state])
        raise ValueError(
            f"cannot transition discovery from {discovery.state!r} to {state!r}; "
            f"allowed: {allowed or '(terminal state)'}"
        )
    return record_discovery(
        store,
        wing=discovery.wing,
        title=discovery.title,
        summary=discovery.summary,
        novelty=discovery.novelty,
        evidence_ids=discovery.evidence_ids,
        state=state,
        supersedes_id=discovery.drawer_id,
        transition_note=clean_note,
        confidence=discovery.confidence,
        observation_count=discovery.observation_count,
        baseline=discovery.baseline,
        counterexample_ids=discovery.counterexample_ids,
        next_test=discovery.next_test,
        pattern_key=discovery.pattern_key,
        evidence_fingerprint=discovery.evidence_fingerprint,
    )


@dataclass(frozen=True, slots=True)
class SettlementPattern:
    """A read-only tally over independent MCP settlements, never a promoted rule."""

    status: Literal["held", "failed", "mixed"]
    held: int
    failed: int
    evidence_ids: tuple[int, ...]
    counterexample_ids: tuple[int, ...]


def _pattern_key(room: str, claim: str, *, mcp: bool) -> str:
    scoped_claim = json.dumps({"claim": claim, "room": room}, sort_keys=True, separators=(",", ":"))
    prefix = "mcp-claim-room:" if mcp else "claim-room:"
    return prefix + hashlib.sha256(scoped_claim.encode()).hexdigest()[:20]


def _mcp_claim(claim: str) -> str:
    # Preserve operators and non-ASCII text. “n < 5” and “n > 5” are different claims.
    return " ".join(claim.casefold().split())


def _settlements(
    store: DrawerStore,
    wing: str,
    *,
    room: str | None = None,
    claim: str | None = None,
    rows: list[Drawer] | None = None,
) -> list[Drawer]:
    # A correction can be recorded in another room in the same wing.
    if rows is None:
        rows = store.list_by(wing=wing, limit=None, include_expired=True)
    by_id = {d.id: d for d in rows}
    # Include unscored and expired successors when detecting contested evidence.
    successors = Counter(d.supersedes_id for d in rows if d.supersedes_id is not None)
    now = datetime.now(UTC)

    def eligible(drawer: Drawer) -> bool:
        if drawer.id is None or "derived_from" in drawer.metadata or drawer.layer is Layer.DEEP:
            return False
        receipt = store.get_provenance(drawer.id)
        return (
            receipt is not None
            and receipt.capture_path == "mcp"
            and receipt.trust is TrustLevel.AGENT_GENERATED
            and receipt.sensitivity is Sensitivity.NORMAL
            and not _exclusions((drawer, receipt), now)
        )

    observations = []
    for obs in rows:
        key = obs.supersedes_id
        if (
            key is None
            or (room is not None and obs.room != room)
            or type(obs.metadata.get("settles")) is not int
            or obs.metadata["settles"] != key
            or type(obs.metadata.get("success")) is not bool
            or not (obs.observed_outcome or "").strip()
            or not (obs.predicted_outcome or "").strip()
            or not (obs.claim or "").strip()
            or (claim is not None and _mcp_claim(obs.claim or "") != claim)
            or successors[key] != 1
            or obs.id in successors
        ):
            continue
        prediction = by_id.get(key)
        if (
            prediction is not None
            and prediction.observed_outcome is None
            and prediction.room == obs.room
            and prediction.claim == obs.claim
            and prediction.predicted_outcome == obs.predicted_outcome
            and eligible(prediction)
            and eligible(obs)
        ):
            observations.append(obs)
    return observations


def prior_outcomes(
    store: DrawerStore, wing: str, rows: list[Drawer], pending: set[int]
) -> dict[int, dict[str, Any]]:
    """Show the running score before each open prediction, using the existing wing scan."""
    if not pending or sum(1 for d in rows if "settles" in d.metadata) < 3:
        return {}
    blocked = {
        d.metadata["pattern_key"]
        for d in rows
        if is_discovery(d)
        and d.metadata.get("discovery_state") in ("rejected", "expired")
        and isinstance(d.metadata.get("pattern_key"), str)
    }
    observations = {obs.id: obs for obs in _settlements(store, wing, rows=rows)}
    held: Counter[str] = Counter()
    history: dict[str, list[int]] = defaultdict(list)
    scores = {}
    for drawer in sorted(rows, key=lambda d: d.id or 0):
        key = drawer.id
        if key is None or not drawer.claim or (key not in pending and key not in observations):
            continue
        group = _pattern_key(drawer.room, _mcp_claim(drawer.claim), mcp=True)
        if group in blocked:
            continue
        ids = history[group]
        if key in observations:
            ids.append(key)
            held[group] += int(drawer.metadata["success"])
        elif len(ids) >= 3:
            scores[key] = {
                "held": held[group],
                "failed": len(ids) - held[group],
                "recent_observation_ids": ids[-5:],
            }
    return scores


def settlement_pattern(
    store: DrawerStore, *, wing: str, room: str, claim: str, observation_id: int
) -> SettlementPattern | None:
    """Report a newly settled claim without changing memory or disclosing a partial grant."""
    if not isinstance(store, DrawerStore):
        return None
    normalized = _mcp_claim(claim)
    observations = _settlements(store, wing, room=room, claim=normalized)
    ids = tuple(sorted(d.id for d in observations if d.id is not None))
    if len(ids) < 3 or observation_id not in ids:
        return None
    key = _pattern_key(room, normalized, mcp=True)
    if any(
        d.pattern_key == key and d.state in {"rejected", "expired"}
        for d in list_discoveries(store, wing=wing, limit=None)
    ):
        return None
    held = sum(d.metadata["success"] for d in observations)
    failed = len(ids) - held
    status: Literal["held", "failed", "mixed"] = "mixed"
    if max(held, failed) / len(ids) >= 0.8:
        status = "held" if held > failed else "failed"
    # When evenly split, both sides contradict any proposed generalization.
    counters = tuple(
        sorted(
            d.id
            for d in observations
            if d.id is not None and (held == failed or d.metadata["success"] != (held > failed))
        )
    )
    return SettlementPattern(status, held, failed, ids, counters)


def propose_multi_episode_discoveries(
    store: Store,
    *,
    wing: str,
    min_observations: int = 3,
    confidence_threshold: float = 0.8,
    include_settlements: bool = False,
) -> list[Discovery]:
    """Propose conservative candidates from repeated prediction outcomes.

    Automatic analysis may create or refresh ``candidate`` records. Evidence
    must be a uniquely bound Reason prediction/observation pair. Explicit scans
    may also consider trusted MCP settlements separately. Claims remain
    separated by room. Automation never corroborates or promotes
    candidates; those transitions remain evidence- and human-governed.
    """
    if min_observations < 2:
        raise ValueError("min_observations must be at least 2")
    if not 0.5 < confidence_threshold <= 1.0:
        raise ValueError("confidence_threshold must be above 0.5 and at most 1.0")

    episodes: dict[tuple[str, str, bool], list[Drawer]] = defaultdict(list)
    for drawer in store.list_by(wing=wing, limit=None):
        if (
            drawer.id is not None
            and drawer.claim
            and drawer.observed_outcome is not None
            and isinstance(drawer.metadata.get("success"), bool)
            and _is_bound_reason_observation(store, drawer)
        ):
            episodes[(drawer.room, _normalize_claim(drawer.claim), False)].append(drawer)

    if include_settlements and isinstance(store, DrawerStore):
        for drawer in _settlements(store, wing):
            episodes[(drawer.room, _mcp_claim(drawer.claim or ""), True)].append(drawer)

    current_by_pattern = {
        item.pattern_key: item
        for item in list_discoveries(store, wing=wing, limit=None)
        if item.pattern_key is not None
    }
    proposed: list[Discovery] = []
    for (room, normalized_claim, mcp), observations in sorted(episodes.items()):
        by_prediction: dict[int, list[Drawer]] = defaultdict(list)
        for observation in observations:
            if observation.supersedes_id is not None:
                by_prediction[observation.supersedes_id].append(observation)
        observations = [items[0] for items in by_prediction.values() if len(items) == 1]
        if len(observations) < min_observations:
            continue
        successes = [item for item in observations if item.metadata["success"] is True]
        success_rate = len(successes) / len(observations)
        confidence = max(success_rate, 1.0 - success_rate)
        if confidence < confidence_threshold:
            continue

        evidence_ids = tuple(sorted(item.id for item in observations if item.id is not None))
        pattern_key = _pattern_key(room, normalized_claim, mcp=mcp)
        fingerprint = hashlib.sha256(
            json.dumps(evidence_ids, separators=(",", ":")).encode()
        ).hexdigest()
        previous = current_by_pattern.get(pattern_key)
        if previous is not None and previous.evidence_fingerprint == fingerprint:
            continue
        if previous is not None and previous.state in {
            "corroborated",
            "promoted",
            "rejected",
            "expired",
        }:
            continue

        reliable = success_rate >= confidence_threshold
        minority = (
            [item for item in observations if item.metadata["success"] is False]
            if reliable
            else successes
        )
        counterexamples = tuple(item.id for item in minority if item.id is not None)
        predicted = Counter(
            item.predicted_outcome for item in observations if item.predicted_outcome is not None
        )
        baseline = predicted.most_common(1)[0][0] if predicted else "no shared prediction"
        direction = "held" if reliable else "failed"
        title = f"Repeated claim {direction} in {room!r}: {observations[0].claim}"
        summary = (
            f"Within room {room!r}, across {len(observations)} recorded episodes, "
            "this claim held "
            f"{len(successes)} time(s) and failed {len(observations) - len(successes)} "
            f"time(s) (calibrated confidence {confidence:.0%}). This is an automatic "
            "candidate, not a promoted rule."
        )
        proposed.append(
            record_discovery(
                store,
                wing=wing,
                title=title,
                summary=summary,
                novelty="cairntir",
                evidence_ids=evidence_ids,
                state="candidate",
                supersedes_id=previous.drawer_id if previous is not None else None,
                confidence=confidence,
                observation_count=len(observations),
                baseline=baseline,
                counterexample_ids=counterexamples,
                next_test=(
                    "Record the next independent episode before using this pattern "
                    "as a reusable strategy."
                ),
                pattern_key=pattern_key,
                evidence_fingerprint=fingerprint,
            )
        )
    return proposed


def _live_settlement_ids(store: Store, wing: str) -> dict[str, tuple[int, ...]]:
    """Rebuild the evidence sets once per wing so old tallies stay historical."""
    from cairntir.access import AccessDenied, ScopedStore

    if isinstance(store, ScopedStore):
        try:
            store._authorize_complete_wing(wing)
        except AccessDenied:
            return {}
    elif not isinstance(store, DrawerStore):
        return {}
    grouped: dict[str, list[int]] = defaultdict(list)
    for obs in _settlements(cast(DrawerStore, store), wing):
        if obs.id is not None and obs.claim:
            key = _pattern_key(obs.room, _mcp_claim(obs.claim), mcp=True)
            grouped[key].append(obs.id)
    return {key: tuple(sorted(ids)) for key, ids in grouped.items()}


def list_discoveries(
    store: Store,
    *,
    wing: str | None = None,
    state: DiscoveryState | None = None,
    active_only: bool = False,
    limit: int | None = 100,
) -> list[Discovery]:
    """Return only the current leaf of each append-only discovery chain.

    ``limit=None`` walks every chain. Callers that need a complete picture —
    deduplicating pattern keys, projecting to a vault, validating that a
    drawer id is a live discovery — must not settle for the newest N, which
    is what passing ``10_000`` amounted to.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    if state is not None and state not in DISCOVERY_STATES:
        raise ValueError(f"invalid discovery state {state!r}")
    scan = None if limit is None else max(limit * 10, 100)
    drawers = store.list_by(wing=wing, room=DISCOVERY_ROOM, limit=scan)
    discovery_drawers = [
        drawer
        for drawer in drawers
        if drawer.metadata.get("kind") == _DISCOVERY_KIND
        and (
            not (
                "procedure_revision" in drawer.metadata
                or _registered_procedure(store, drawer.supersedes_id)
            )
            or _registered_procedure(store, drawer.id)
        )
    ]
    superseded = {
        drawer.supersedes_id for drawer in discovery_drawers if drawer.supersedes_id is not None
    }
    leaves = [
        _from_drawer(drawer)
        for drawer in discovery_drawers
        if drawer.id is not None and drawer.id not in superseded
    ]
    if state is not None:
        leaves = [item for item in leaves if item.state == state]
    if active_only:
        live: dict[str, dict[str, tuple[int, ...]]] = {}
        active = []
        for item in leaves:
            if item.state not in _ACTIVE_STATES:
                continue
            key = item.pattern_key
            if item.state == "candidate" and key and key.startswith("mcp-claim-room:"):
                if item.wing not in live:
                    live[item.wing] = _live_settlement_ids(store, item.wing)
                if item.evidence_ids != live[item.wing].get(key):
                    continue
            active.append(item)
        leaves = active
        if callable(getattr(store, "_procedure_records", None)):
            from cairntir.memory.store import DrawerStore
            from cairntir.procedures import ProcedureBook, practice_read_view

            book = ProcedureBook(practice_read_view(cast(DrawerStore, store)), {})
            wings = {wing} if wing is not None else {item.wing for item in leaves}
            selected_wings = getattr(store, "_discovery_practice_wings", None)
            if callable(selected_wings):
                wings = set(selected_wings(wing))
            active_ids = {target.drawer_id for scope in wings for target in book.list(wing=scope)}
            leaves = [
                item
                for item in leaves
                if not _registered_procedure(store, item.drawer_id)
                or book.get_lifecycle(item.drawer_id) is None
                or item.drawer_id in active_ids
            ]
    leaves.sort(key=lambda item: item.created_at, reverse=True)
    return leaves[:limit]


def format_discoveries(discoveries: list[Discovery], *, heading: str) -> str:
    """Render discoveries with stable drawer and evidence references."""
    lines = [f"# {heading}", ""]
    if not discoveries:
        lines.append("(none)")
        return "\n".join(lines) + "\n"
    for item in discoveries:
        evidence = ", ".join(f"#{drawer_id}" for drawer_id in item.evidence_ids)
        lines.extend(
            (
                f"## [{item.state}] {item.title}",
                f"- drawer: cairntir://drawer/{item.drawer_id}",
                f"- wing: {item.wing}",
                f"- novelty: {item.novelty}",
                f"- evidence: {evidence}",
                f"- learned: {item.created_at.isoformat()}",
                f"- confidence: {_format_confidence(item.confidence)}",
                f"- observations: {item.observation_count or 'not calibrated'}",
                f"- baseline: {item.baseline or 'not recorded'}",
                "- counterexamples: "
                + (
                    ", ".join(f"#{drawer_id}" for drawer_id in item.counterexample_ids)
                    or "none recorded"
                ),
                f"- next falsifying test: {item.next_test or 'not recorded'}",
                "",
                item.summary,
                "",
            )
        )
    return "\n".join(lines).rstrip() + "\n"


def human_learning_log(
    store: Store,
    *,
    wing: str | None = None,
    include_candidates: bool = True,
    limit: int = 100,
) -> str:
    """Render the easy-to-read log of current learning outcomes."""
    discoveries = list_discoveries(store, wing=wing, limit=limit)
    visible_states = (
        {"candidate", "corroborated", "promoted"}
        if include_candidates
        else {"corroborated", "promoted"}
    )
    visible = [item for item in discoveries if item.state in visible_states]
    visible.sort(key=lambda item: item.created_at)
    return format_discoveries(visible, heading="Cairntir Human Learning Log")


def _from_drawer(drawer: Drawer) -> Discovery:
    if drawer.metadata.get("kind") != _DISCOVERY_KIND:
        raise ValueError(f"drawer #{drawer.id} is not a Cairntir discovery")
    if drawer.id is None:
        raise MemoryStoreError("persisted discovery drawer has no id")
    state_raw = drawer.metadata.get("discovery_state")
    novelty_raw = drawer.metadata.get("novelty_scope")
    if state_raw not in DISCOVERY_STATES:
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery state {state_raw!r}")
    if novelty_raw not in NOVELTY_SCOPES:
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid novelty scope {novelty_raw!r}")
    evidence_raw = drawer.metadata.get("evidence_drawer_ids")
    if not isinstance(evidence_raw, list) or not all(
        isinstance(item, int) and item > 0 for item in evidence_raw
    ):
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery evidence")
    title = drawer.metadata.get("discovery_title")
    summary = drawer.metadata.get("discovery_summary")
    if not isinstance(title, str) or not title.strip():
        raise MemoryStoreError(f"drawer #{drawer.id} has no discovery title")
    if not isinstance(summary, str) or not summary.strip():
        raise MemoryStoreError(f"drawer #{drawer.id} has no discovery summary")
    return Discovery(
        drawer_id=drawer.id,
        wing=drawer.wing,
        title=title,
        summary=summary,
        state=cast(DiscoveryState, state_raw),
        novelty=cast(NoveltyScope, novelty_raw),
        evidence_ids=tuple(evidence_raw),
        created_at=drawer.created_at,
        supersedes_id=drawer.supersedes_id,
        confidence=_optional_confidence(drawer),
        observation_count=_optional_positive_int(drawer, "observation_count"),
        baseline=_optional_metadata_text(drawer, "baseline"),
        counterexample_ids=_counterexample_ids(drawer),
        next_test=_optional_metadata_text(drawer, "next_falsifying_test"),
        pattern_key=_optional_metadata_text(drawer, "pattern_key"),
        evidence_fingerprint=_optional_metadata_text(drawer, "evidence_fingerprint"),
    )


def _normalize_claim(claim: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", claim.lower()))


def _is_bound_reason_observation(store: Store, drawer: Drawer) -> bool:
    if drawer.metadata.get("source") != "reason.observe" or drawer.supersedes_id is None:
        return False
    prediction = store.get(drawer.supersedes_id)
    return bool(
        prediction is not None
        and prediction.metadata.get("source") == "reason.predict"
        and prediction.wing == drawer.wing
        and prediction.room == drawer.room
        and prediction.claim == drawer.claim
        and prediction.predicted_outcome == drawer.predicted_outcome
    )


def _format_confidence(value: float | None) -> str:
    return f"{value:.0%}" if value is not None else "not calibrated"


def _optional_confidence(drawer: Drawer) -> float | None:
    value = drawer.metadata.get("confidence")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery confidence")
    result = float(value)
    if not 0.0 <= result <= 1.0:
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery confidence")
    return result


def _optional_positive_int(drawer: Drawer, key: str) -> int | None:
    value = drawer.metadata.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery {key}")
    return int(value)


def _optional_metadata_text(drawer: Drawer, key: str) -> str | None:
    value = drawer.metadata.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery {key}")
    return value


def _counterexample_ids(drawer: Drawer) -> tuple[int, ...]:
    value = drawer.metadata.get("counterexample_drawer_ids", [])
    if not isinstance(value, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) and item > 0 for item in value
    ):
        raise MemoryStoreError(f"drawer #{drawer.id} has invalid discovery counterexamples")
    return tuple(value)


def is_discovery(drawer: Drawer) -> bool:
    """Recognize a ledger revision before rendering ordinary memory."""
    return drawer.room == DISCOVERY_ROOM and drawer.metadata.get("kind") == _DISCOVERY_KIND


def brief_discoveries(
    store: DrawerStore, wing: str, *, limit: int | None = 5
) -> tuple[list[Drawer], str | None]:
    """Select current evidence for automatic context, never an old approval."""
    from cairntir.access import AccessDenied
    from cairntir.derivation import derivation_status, is_withheld

    if not store.list_by(wing=wing, room=DISCOVERY_ROOM, limit=1):
        return [], None
    now = datetime.now(UTC)

    def usable(key: int, *, cited: tuple[int, ...] = ()) -> Drawer | None:
        # A filtered scan can hide a withdrawal. Ask for the whole family of
        # this particular record, including expired and out-of-scope successors.
        try:
            family = store.reference_family(key)
        except AccessDenied:
            return None
        # A lesson may deliberately compare a source and its successor (e.g.
        # immediate and delayed teach-backs). Both must pass every check below.
        if len(family) > 2 or any(row.id != key and row.id not in cited for row, _ in family):
            return None
        source = next((record for record in family if record[0].id == key), None)
        if source is None:
            return None
        drawer, receipt = source
        if drawer.wing != wing or drawer.layer is Layer.DEEP:
            return None
        if _exclusions((drawer, receipt), now):
            return None
        return None if is_withheld(derivation_status(store, key)) else drawer

    try:
        selected: list[Drawer] = []
        for item in list_discoveries(store, wing=wing, active_only=True, limit=None):
            leaf = usable(item.drawer_id)
            if (
                leaf is not None
                and item.evidence_ids
                and all(usable(key, cited=item.evidence_ids) for key in item.evidence_ids)
            ):
                selected.append(leaf)
                if len(selected) == limit:
                    break
    except AccessDenied:
        return [], "Discoveries withheld because the full revision history is unavailable."
    except (MemoryStoreError, ValueError) as exc:
        return [], f"Discoveries withheld pending a ledger check ({type(exc).__name__})."
    return selected, None
