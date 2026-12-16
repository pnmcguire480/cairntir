"""Read-only briefs must respect the visible history of each discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cairntir.access import AccessDenied, bind_grant, issue_grant, revoke_grant
from cairntir.learning import record_discovery, transition_discovery
from cairntir.mcp.backend import CairntirBackend
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer

_WING = "juniper"
_GOOD = "Cache repair by key isolation"
_OLD = "Cache repair by global reset"
_PRIVATE = "Cache repair using confidential data"
_NOTE = "hidden-withdrawal-d42e"
_SOURCE = "private-evidence-3a25"


def _candidate(owner: DrawerStore, title: str, key: int) -> int:
    return record_discovery(
        owner,
        wing=_WING,
        title=title,
        summary="Inspect cache repair results before a retry.",
        novelty="user",
        evidence_ids=(key,),
        state="candidate",
    ).drawer_id


@pytest.mark.parametrize("surface", ["session_start", "handoff", "task"])
def test_visible_lesson_survives_a_hidden_withdrawal_of_another_lesson(
    tmp_path: Path, surface: str
) -> None:
    with DrawerStore(tmp_path / "brief.db", HashEmbeddingProvider(32)) as owner:
        public = owner.add(Drawer(wing=_WING, room="logs", content="Repeated test runs"))
        private = owner.add(Drawer(wing=_WING, room="private", content=_SOURCE))
        assert public.id is not None and private.id is not None
        keep = _candidate(owner, _GOOD, public.id)
        drop = _candidate(owner, _OLD, public.id)
        blocked = _candidate(owner, _PRIVATE, private.id)
        token = issue_grant(
            owner,
            scopes=[{"wing": _WING, "drawer_ids": [public.id, keep, drop, blocked]}],
            capabilities=["read"],
        )
        backend = CairntirBackend(bind_grant(owner, token))

        def render() -> str:
            if surface == "session_start":
                return backend.session_start(wing=_WING, query="cache repair")
            return backend.handoff(wing=_WING, task="cache repair" if surface == "task" else None)

        before = owner._conn.total_changes
        initial = render()
        assert _GOOD in initial and _OLD in initial
        assert _PRIVATE not in initial and _SOURCE not in initial
        assert owner._conn.total_changes == before

        withdrawal = transition_discovery(owner, drawer_id=drop, state="rejected", note=_NOTE)
        before = owner._conn.total_changes
        current = render()
        assert _GOOD in current
        assert all(text not in current for text in (_OLD, _PRIVATE, _NOTE, _SOURCE))
        if surface == "task":
            selected = {item["drawer_id"] for item in json.loads(current)["evidence"]}
            assert keep in selected
            assert not selected.intersection({drop, blocked, withdrawal.drawer_id, private.id})
        assert owner._conn.total_changes == before
        revoke_grant(owner, token)
        with pytest.raises(AccessDenied):
            render()
