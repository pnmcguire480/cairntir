"""Local Code Mode selection, shared by explicit plans and ordinary recall."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from cairntir.decision_currentness import CurrentnessIndex, currentness_index
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer

# Match a request for records, not arbitrary mentions of their attributes.
_PREFIX = (
    r"(?:(?:please )?(?:show(?: me)?|find|list|recall|fetch|get|give me|what are|"
    r"which are|what were|which were) )?(?:(?:all|only) )?(?:(?:the|our|my) )?"
)
_TOPIC = r"(?: (?:about|on|for|in|from|related to) [\w ./-]+)?"
_LAYER = re.compile(
    _PREFIX + r"(essential|identity|deep|on[- ]demand) (?:memories|drawers)" + _TOPIC
)
# CurrentnessIndex certifies a unique current decision only for the datastore.
_CURRENT = re.compile(
    r"(?:(?:what|which) is (?:the |our )?|" + _PREFIX + r")current "
    r"(?:(?:database|datastore) decision|decision (?:about|on|for) "
    r"(?:the |our )?(?:database|datastore))"
)
_HISTORY = re.compile(_PREFIX + r"(?:superseded|historical) decisions" + _TOPIC)
_STATE = r"(open|held|failed|disputed|unscored|unsettled)"
_PREDICTIONS = r"(?:predictions|forecasts)"
_BEFORE = re.compile(_PREFIX + _STATE + " " + _PREDICTIONS + _TOPIC)
_AFTER = re.compile(
    r"(?:(?:which|what) (?:(?:of )?(?:our|my|the) )?(?:[\w-]+ ){0,3})?"
    + _PREDICTIONS
    + r" (?:(?:are|were|remain|have|have been|are still) )?"
    + _STATE
)
_AMBIGUOUS = re.compile(
    r"\b(?:and|or|not|no|never|none|except|without|excluding|exclude|neither|nor|"
    r"versus|vs|compare|between|both|including|all but)\b|['\u2019]"
)


def infer_selection(query: str) -> dict[str, str] | None:
    """Recognize one positive, unambiguous request. Never inspect stored content."""
    if len(query) > 512:
        return None
    text = " ".join(query.casefold().split()).rstrip("?.!")
    if _AMBIGUOUS.search(text):
        return None
    if match := _LAYER.fullmatch(text):
        return {"layer": re.sub("[- ]", "_", match[1])}
    if _CURRENT.fullmatch(text):
        return {"currentness": "current"}
    if _HISTORY.fullmatch(text):
        return {"currentness": "historical"}
    match = _BEFORE.fullmatch(text) or _AFTER.fullmatch(text)
    if match and len(re.findall(r"\b" + _STATE + r"\b", text)) == 1:
        return {"prediction_state": "open" if match[1] == "unsettled" else match[1]}
    return None


def prefer_latest_corrections(
    store: DrawerStore,
    query: str,
    hits: list[tuple[Drawer, float]],
    indices: dict[str, CurrentnessIndex],
) -> None:
    """Swap only related, already returned hits when asked for the latest version."""
    if not re.search(r"\b(?:current|latest)\b", query, re.I) or re.search(
        r"\b(?:previous|old|history|historical|superseded|not|before)\b", query, re.I
    ):
        return
    positions = {row.id: n for n, (row, _) in enumerate(hits)}
    for n, (row, _) in enumerate(hits):
        if row.id is None:
            continue
        if row.wing not in indices:
            indices[row.wing] = currentness_index(store, wing=row.wing)
        latest = indices[row.wing].corrections.get(row.id)
        if latest is not None and (position := positions.get(latest, -1)) > n:
            hits[n], hits[position] = hits[position], hits[n]
            positions[latest], positions[row.id] = n, position


@dataclass(frozen=True)
class RecallSelection:
    """Push a validated 'where' into recall before choosing full bodies or spending budget."""

    where: dict[str, Any]

    def matches(self, fields: dict[str, Any]) -> bool:
        """Apply exact AND semantics. An unavailable verdict never matches."""
        return all(fields.get(key) == value for key, value in self.where.items())

    def select(
        self,
        store: DrawerStore,
        hits: list[tuple[Drawer, float]],
        indices: dict[str, CurrentnessIndex],
    ) -> list[tuple[Drawer, float]]:
        """Use the same authorized records and currentness index as the final receipt."""
        selected = []
        for drawer, distance in hits:
            fields: dict[str, Any] = {"layer": drawer.layer.value}
            if "prediction_state" in self.where or "currentness" in self.where:
                if drawer.wing not in indices:
                    indices[drawer.wing] = currentness_index(store, wing=drawer.wing)
                fields.update(indices[drawer.wing].fields(drawer))
            if self.matches(fields):
                selected.append((drawer, distance))
        return selected
