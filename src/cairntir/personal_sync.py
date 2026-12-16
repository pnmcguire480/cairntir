"""Synchronize an explicitly selected generation into one dedicated personal notebook."""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from cairntir.backups import _file_lock
from cairntir.memory.store import DrawerStore
from cairntir.notebook_sync import _TITLE, _save
from cairntir.study import (
    _MARKDOWN_LIMIT,
    StudyExportError,
    _bytes,
    _canonical,
    _delivery_name,
    _digest,
    _generation,
    _json,
    _safe,
    _uuid,
    check_live_selection,
    read_study_sources,
)


class PersonalBrowser(Protocol):
    """A transport bound to the chosen notebook for every operation."""

    def inventory(self) -> list[dict[str, str]]:
        """Return every verified title, upload marker ID and revision, or raise."""
        ...

    def upload(self, name: str, data: bytes, token: str) -> str:
        """Add the token and original revision to the remote copy and verify its token."""
        ...

    def remove(self, source_id: str, name: str) -> None:
        """Remove only an exact source ID and title match."""
        ...


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _receipt(
    output: Path, path: Path, notebook_id: str, manifest: dict[str, Any]
) -> dict[str, Any]:
    binding = {
        "schema": "cairntir.personal-sync.v1",
        "notebook_id": notebook_id,
        "notebook_key": manifest["notebook_key"],
        "wing": manifest["wing"],
    }
    if not path.exists():
        return {**binding, "sources": {}}
    try:
        value = _json(path)
    except (ValueError, RecursionError) as exc:
        raise StudyExportError("invalid personal notebook receipt") from exc
    records = value.get("sources")
    if not isinstance(records, dict) or value != {**binding, "sources": records}:
        raise StudyExportError("personal notebook receipt does not match this export")
    history = {_digest(_canonical(manifest)): manifest}
    seen_ids = set()
    for title, item in records.items():
        if (
            not _TITLE.fullmatch(title)
            or not isinstance(item, dict)
            or set(item) != {"id", "state", "revision", "generation"}
            or not isinstance(item["generation"], str)
            or not isinstance(item["revision"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", item["revision"])
            or title != _delivery_name(title.split("-")[0], item["revision"])
            or item["state"] not in ("uploading", "owned", "retiring")
            or not _valid_id(item["id"])
            or item["id"] in seen_ids
        ):
            raise StudyExportError("invalid personal notebook source receipt")
        seen_ids.add(item["id"])
        generation = item["generation"]
        if generation not in history:
            history[generation] = _generation(output, generation)["manifest"]
        previous = history[generation]
        if (
            previous["wing"] != manifest["wing"]
            or previous["notebook_key"] != manifest["notebook_key"]
            or not any(
                source["revision"] == item["revision"]
                and _delivery_name(source["category"], source["revision"]) == title
                for source in previous["sources"]
            )
        ):
            raise StudyExportError("personal source does not match its archived study generation")
    return value


def _inventory(browser: PersonalBrowser, records: dict[str, Any]) -> dict[str, str]:
    rows = browser.inventory()
    if not isinstance(rows, list):
        raise StudyExportError("personal notebook inventory is missing")
    result: dict[str, str] = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"title", "id", "revision"}
            or not isinstance(row.get("title"), str)
            or not _valid_id(row.get("id"))
        ):
            raise StudyExportError("incomplete personal notebook inventory")
        name, identity = row["title"], row["id"]
        if name in result or identity in result.values():
            raise StudyExportError("duplicate personal notebook source title or ID")
        if name not in records:
            raise StudyExportError("unowned source found, use a dedicated personal notebook")
        if records[name]["id"] != identity or row["revision"] != records[name]["revision"]:
            raise StudyExportError("personal notebook source identity or revision changed")
        result[name] = identity
    for name, record in records.items():
        if name not in result and record["state"] != "retiring":
            raise StudyExportError(
                "pending or acknowledged source missing from personal inventory, "
                "inspect the notebook before retrying"
            )
    return result


def sync_personal(
    output: Path,
    *,
    browser: PersonalBrowser,
    open_store: Callable[[], AbstractContextManager[DrawerStore]],
    notebook_id: str,
    expected_generation: str,
    verify_only: bool = False,
) -> dict[str, Any]:
    """Check or apply one generation using title, per-upload marker and revision evidence."""
    try:
        _uuid(notebook_id)
    except ValueError as exc:
        raise StudyExportError("personal notebook ID must be a canonical UUID") from exc
    output = output.absolute()
    path = output.with_name(f".{output.name}.personal-{notebook_id}.json")
    lock = path.with_suffix(".lock")
    _safe(lock, missing=True)
    with _file_lock(lock, create=True) as acquired:
        if not acquired:
            raise StudyExportError("another personal notebook sync is running")
        _safe(path, missing=True)
        snapshot = read_study_sources(output)
        manifest = snapshot["manifest"]
        if expected_generation != _digest(_canonical(manifest)):
            raise StudyExportError("personal notebook sync requires the current generation")
        desired = {
            _delivery_name(source["category"], source["revision"]): source
            for source in manifest["sources"]
        }
        receipt = _receipt(output, path, notebook_id, manifest)
        records = receipt["sources"]

        def current() -> None:
            # read_only=True opens a frozen SQLite snapshot. Reopen for every change.
            with open_store() as store:
                check_live_selection(store, manifest)
            if read_study_sources(output)["manifest"] != manifest:
                raise StudyExportError("study export changed during personal sync")

        live = _inventory(browser, records)
        recovered = False
        for name in list(records):
            # An outstanding upload requires its exact marker, even after a lost response.
            if name not in live:
                del records[name]
                recovered = True
                continue
            if records[name]["state"] == "uploading":
                records[name]["state"] = "owned"
                recovered = True
            if name in desired and (
                records[name]["state"] != "owned"
                or records[name]["revision"] != desired[name]["revision"]
            ):
                raise StudyExportError("ambiguous personal notebook source revision")
        created = retired = 0

        def report() -> dict[str, Any]:
            current()
            return {
                "status": "matched" if live.keys() == desired.keys() else "changes_needed",
                "basis": "personal_browser_inventory",
                "notebook_id": notebook_id,
                "generation": expected_generation,
                "created": created,
                "retired": retired,
                "kept": len(desired.keys() & live.keys()) - created,
                "missing": len(desired.keys() - live.keys()),
                "obsolete": len(live.keys() - desired.keys()),
                "receipt": str(path) if path.exists() else None,
            }

        if verify_only:
            return report()
        if recovered:
            _save(path, receipt)

        for name, source in desired.items():
            if name in live:
                continue
            body = _bytes(Path(snapshot["paths"][source["category"]]), _MARKDOWN_LIMIT)
            if _digest(body) != source["revision"]:
                raise StudyExportError("study source changed before personal upload")
            current()
            token = uuid4().hex
            records[name] = {
                "state": "uploading",
                "revision": source["revision"],
                "generation": expected_generation,
                "id": token,
            }
            _save(path, receipt)
            identity = browser.upload(name, body, token)
            if identity != token:
                raise StudyExportError("personal notebook did not confirm a unique upload ID")
            records[name]["state"] = "owned"
            _save(path, receipt)
            live = _inventory(browser, records)
            created += 1

        for name in sorted(live.keys() - desired.keys()):
            if not desired.keys() <= live.keys() or name not in live:
                raise StudyExportError("personal notebook replacement is incomplete")
            current()
            records[name]["state"] = "retiring"
            _save(path, receipt)
            browser.remove(live[name], name)
            live = _inventory(browser, records)
            if name in live:
                raise StudyExportError("obsolete personal notebook source still present")
            del records[name]
            _save(path, receipt)
            retired += 1

        live = _inventory(browser, records)
        if live.keys() != desired.keys():
            raise StudyExportError("personal notebook inventory did not converge")
        return report()
