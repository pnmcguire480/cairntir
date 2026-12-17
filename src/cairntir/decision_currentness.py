"""Read-time decision and prediction evidence from explicit same-wing relationships."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cairntir.access import AccessDenied, ScopedStore
from cairntir.derivation import derivation_status, is_withheld
from cairntir.errors import RetrievalError
from cairntir.handoff import is_open_prediction
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.prompt_safety import assess_memory_content
from cairntir.provenance import TrustLevel

_DECISION = re.compile(r"^\s*decision(?:\s+reversed)?\s*:", re.IGNORECASE)
_DATASTORE = re.compile(r"\b(?:datastore|database)\b", re.IGNORECASE)


@dataclass(slots=True)
class CurrentnessIndex:
    """One fresh, wing-scoped classification with an explicit completeness signal."""

    _store: DrawerStore | ScopedStore
    wing: str
    _labels: dict[int, str]
    scan_complete: bool
    reason: str | None
    _predictions: dict[int, Drawer]
    _successors: dict[int, list[Drawer]]
    _prior_outcomes: dict[int, dict[str, Any]]
    corrections: dict[int, int]

    def _eligible(self, drawer: Drawer) -> bool:
        if drawer.id is None or assess_memory_content(drawer.content).suspicious:
            return False
        receipt = self._store.get_provenance(drawer.id)
        # derivation_status also checks validity and sensitivity of the drawer itself.
        return (
            receipt is not None
            and receipt.trust not in (TrustLevel.UNTRUSTED, TrustLevel.LEGACY_MIGRATED)
            and not is_withheld(derivation_status(self._store, drawer.id))
        )

    def _prediction_fields(self, drawer: Drawer) -> dict[str, Any]:
        if not self.scan_complete:
            return {}
        key = drawer.supersedes_id if (drawer.observed_outcome or "").strip() else drawer.id
        if key is None or key not in self._predictions:
            return {}
        prediction = self._predictions[key]
        observations = self._successors.get(key, [])
        # A correction, a retraction or an unsafe sibling invalidates the whole inference.
        if not self._eligible(prediction) or any(
            not (item.observed_outcome or "").strip()
            or item.room != prediction.room
            or item.claim != prediction.claim
            or item.predicted_outcome != prediction.predicted_outcome
            or item.metadata.get("settles", key) != key
            or item.id in self._successors
            or not self._eligible(item)
            for item in observations
        ):
            return {}
        if not observations:
            fields: dict[str, Any] = {"prediction_state": "open", "prediction_id": key}
            if key in self._prior_outcomes:
                fields["prior_outcomes"] = self._prior_outcomes[key]
            return fields
        if len(observations) > 1:
            return {"prediction_state": "disputed", "prediction_id": key}
        observation = observations[0]
        verdict = observation.metadata.get("success")
        state = "held" if verdict is True else "failed" if verdict is False else "unscored"
        return {"prediction_state": state, "prediction_id": key, "observation_id": observation.id}

    def fields(self, drawer: Drawer) -> dict[str, Any]:
        """Add stable identity, saved date and a conservative currentness label."""
        if drawer.id is None or drawer.wing != self.wing:
            raise RetrievalError("decision evidence is outside the currentness index")
        correction = {}
        if drawer.id in self.corrections:
            correction["correction_state"] = (
                "latest" if self.corrections[drawer.id] == drawer.id else "superseded"
            )
        return {
            "saved_at": drawer.created_at.isoformat(),
            **correction,
            "portable_identity": self._store.portable_identity(drawer.id),
            "currentness": self._labels.get(drawer.id, "unresolved"),
            "supersedes_id": drawer.supersedes_id,
            **self._prediction_fields(drawer),
        }


def _corrections(index: CurrentnessIndex, rows: dict[int, Drawer]) -> None:
    """Certify a latest revision within one explicit chain, never across unrelated facts."""
    successors = Counter(row.supersedes_id for row in rows.values())
    for key, leaf in rows.items():
        if key in successors or "agent_correction" not in leaf.metadata:
            continue
        chain = [key]
        child = leaf
        while (parent := child.supersedes_id) is not None:
            source = rows.get(parent)
            if source is None or successors[parent] != 1 or child.room != source.room:
                break
            provenance = index._store.get_provenance(chain[-1])
            if (
                provenance is None
                or provenance.capture_path != "mcp.correct"
                or not index._eligible(child)
                or child.metadata.get("agent_correction")
                != {
                    "source_sha256": hashlib.sha256(source.content.encode()).hexdigest(),
                    "source_identity": index._store.portable_identity(parent),
                }
            ):
                break
            chain.append(parent)
            child = source
        else:
            if len(chain) > 1 and index._eligible(child):
                index.corrections.update(dict.fromkeys(chain, key))


def currentness_index(
    store: DrawerStore | ScopedStore, *, wing: str, allow_current: bool = True
) -> CurrentnessIndex:
    """Index decision history and prediction links in one wing scan."""
    complete = allow_current
    reason = None if allow_current else "incomplete currentness scan: candidate limit"
    if isinstance(store, ScopedStore):
        try:
            store._authorize_complete_wing(wing)
        except AccessDenied:
            complete = False
            reason = "incomplete currentness scan: wing is not fully visible"

    drawers = store.list_by(wing=wing, limit=None, include_expired=True)
    by_id = {drawer.id: drawer for drawer in drawers if drawer.id is not None}
    predictions = {key: drawer for key, drawer in by_id.items() if is_open_prediction(drawer)}
    descendants: dict[int, list[Drawer]] = {}
    for drawer in drawers:
        if drawer.supersedes_id is not None and drawer.supersedes_id in by_id:
            children = descendants.setdefault(drawer.supersedes_id, [])
            if drawer.supersedes_id in predictions:
                children.append(drawer)
    labels = {key: "historical" for key in descendants if _DECISION.match(by_id[key].content)}
    datastore_leaves = [
        drawer.id
        for drawer in drawers
        if drawer.id is not None
        and drawer.id not in descendants
        and _DECISION.match(drawer.content)
        and _DATASTORE.search(drawer.content)
    ]
    if complete and len(datastore_leaves) == 1:
        leaf = datastore_leaves[0]
        provenance = store.get_provenance(leaf)
        now = datetime.now(UTC)
        if (
            provenance is not None
            and (provenance.valid_from is None or provenance.valid_from <= now)
            and (provenance.valid_until is None or provenance.valid_until > now)
        ):
            labels[leaf] = "current"
    history = {}
    if complete and isinstance(store, DrawerStore) and predictions:
        from cairntir.learning import prior_outcomes

        history = prior_outcomes(store, wing, drawers, predictions.keys() - descendants.keys())
    index = CurrentnessIndex(
        store, wing, labels, complete, reason, predictions, descendants, history, {}
    )
    if complete:
        _corrections(index, by_id)
    return index
