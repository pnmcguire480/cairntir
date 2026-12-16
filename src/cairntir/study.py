"""Deterministic local study snapshots with explicit export authority."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn
from uuid import UUID, uuid4

from cairntir.access import ScopedStore
from cairntir.errors import CairntirError
from cairntir.memory.store import DrawerStore
from cairntir.provenance import Sensitivity, WriteProvenance

_CATEGORIES = ("patterns", "rules", "walkthroughs", "projects")
_MARKDOWN_LIMIT = 8 * 1024 * 1024
_MANIFEST_LIMIT = 1024 * 1024


class StudyExportError(CairntirError):
    """A study source, snapshot or publication is unavailable or invalid."""


def _refuse(message: str) -> NoReturn:
    raise StudyExportError(message)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _uuid(value: Any) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise StudyExportError("study source requires a canonical portable UUID")
    return value


def _name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise StudyExportError("study export requires an explicit wing and notebook key")
    return value


def _selection(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict) or set(value) != set(_CATEGORIES):
        raise StudyExportError("study selection requires exactly four categories")
    selected: dict[str, list[str]] = {}
    seen: set[str] = set()
    for category in _CATEGORIES:
        entries = value[category]
        if not isinstance(entries, list) or len(entries) > 1000:
            raise StudyExportError("study category selection must be a UUID list")
        members = [_uuid(entry) for entry in entries]
        if len(set(members)) != len(members) or seen.intersection(members):
            raise StudyExportError("study sources cannot be assigned more than once")
        seen.update(members)
        if len(seen) > 1000:
            raise StudyExportError("study selection exceeds 1000 sources")
        selected[category] = sorted(members)
    return selected


def _safe(path: Path, *, missing: bool = False) -> None:
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if missing:
                continue
            raise StudyExportError("study snapshot path is missing") from None
        if (
            part.is_symlink()
            or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
        ):
            raise StudyExportError("study paths cannot use links or reparse redirects")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise StudyExportError("study path parent is not a directory")


def _bytes(path: Path, limit: int) -> bytes:
    _safe(path)
    if not path.is_file() or path.stat().st_size > limit:
        raise StudyExportError("study snapshot file is invalid or exceeds its bound")
    data = path.read_bytes()
    if len(data) > limit:
        raise StudyExportError("study snapshot file exceeds its bound")
    return data


def _json(path: Path) -> dict[str, Any]:
    raw = _bytes(path, _MANIFEST_LIMIT)
    value = json.loads(raw)
    if not isinstance(value, dict) or _canonical(value) != raw:
        raise StudyExportError("study snapshot JSON is not canonical")
    return value


def _source_id(notebook_key: str, wing: str, category: str) -> str:
    return _digest(_canonical(["cairntir.study-source.v1", notebook_key, wing, category]))


def _generation(root: Path, generation: str) -> dict[str, Any]:
    if not isinstance(generation, str) or re.fullmatch(r"[0-9a-f]{64}", generation) is None:
        raise StudyExportError("study generation identity is invalid")
    directory = root / "generations" / generation
    _safe(directory)
    if not directory.is_dir() or {p.name for p in directory.iterdir()} != {
        "manifest.json",
        *(f"{category}.md" for category in _CATEGORIES),
    }:
        raise StudyExportError("study generation must contain exactly five files")
    manifest = _json(directory / "manifest.json")
    if (
        set(manifest) != {"schema", "notebook_key", "wing", "sources"}
        or manifest["schema"] != "cairntir.study-sources.v1"
        or _digest(_canonical(manifest)) != generation
    ):
        raise StudyExportError("study generation manifest identity is invalid")
    wing = _name(manifest["wing"])
    notebook_key = _name(manifest["notebook_key"])
    sources = manifest["sources"]
    if not isinstance(sources, list) or len(sources) != 4:
        raise StudyExportError("study manifest requires four ordered sources")
    paths: dict[str, str] = {}
    selected: dict[str, list[str]] = {}
    total = 0
    for category, source in zip(_CATEGORIES, sources, strict=True):
        if not isinstance(source, dict) or set(source) != {
            "category",
            "source_id",
            "revision",
            "bytes",
            "path",
            "selected",
            "cited",
        }:
            raise StudyExportError("study source manifest entry is invalid")
        if (
            source["category"] != category
            or source["path"] != f"{category}.md"
            or source["source_id"] != _source_id(notebook_key, wing, category)
            or type(source["bytes"]) is not int
            or source["bytes"] < 0
        ):
            raise StudyExportError("study source identity or path is invalid")
        for key in ("selected", "cited"):
            entries = source[key]
            if not isinstance(entries, list) or entries != sorted({_uuid(v) for v in entries}):
                raise StudyExportError("study manifest UUIDs are not sorted and unique")
        if set(source["selected"]).intersection(source["cited"]):
            raise StudyExportError("selected evidence cannot also be cited history")
        selected[category] = source["selected"]
        path = directory / source["path"]
        body = _bytes(path, _MARKDOWN_LIMIT)
        total += len(body)
        if (
            len(body) != source["bytes"]
            or _digest(body) != source["revision"]
            or total > _MARKDOWN_LIMIT
        ):
            raise StudyExportError("study source revision or size is invalid")
        paths[category] = str(path)
    _selection(selected)
    if len({v for row in sources for v in (*row["selected"], *row["cited"])}) > 4000:
        raise StudyExportError("study closure exceeds 4000 records")
    return {"manifest": manifest, "paths": paths}


def _read(root: Path) -> dict[str, Any]:
    _safe(root)
    if not root.is_dir() or {p.name for p in root.iterdir()} - {
        "CURRENT.json",
        "generations",
        ".study.lock",
    }:
        raise StudyExportError("study output contains unowned contents")
    pointer = _json(root / "CURRENT.json")
    if set(pointer) != {"schema", "generation"} or pointer["schema"] != (
        "cairntir.study-current.v1"
    ):
        raise StudyExportError("study pointer is invalid")
    return _generation(root, pointer["generation"])


def read_study_sources(output: Path) -> dict[str, Any]:
    """Validate a stored snapshot, without claiming live store authority."""
    try:
        return _read(Path(output).absolute())
    except StudyExportError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise StudyExportError(f"study snapshot unavailable: {exc}") from exc


def _collect(
    store: DrawerStore | ScopedStore, wing: str, selection: dict[str, list[str]]
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    records: dict[str, dict[str, Any]] = {}
    local: dict[str, int] = {}
    cited: dict[str, list[str]] = {}

    def source(identity: str, drawer_id: int | None = None) -> dict[str, Any]:
        if identity in records:
            return records[identity]
        if len(records) >= 4000:
            raise StudyExportError("study closure exceeds 4000 records")
        key = store._portable_lookup(identity) if drawer_id is None else drawer_id
        if key is None or store.portable_identity(key) != identity:
            raise StudyExportError("study source unavailable")
        record: dict[str, Any] = json.loads(_canonical(store.portable_source(key)))
        if (
            record["identity"] != identity
            or record["drawer"]["wing"] != wing
            or not isinstance(record["drawer"]["content"], str)
        ):
            raise StudyExportError("study source identity or wing is invalid")
        provenance = WriteProvenance.from_json(json.dumps(record["provenance"]))
        if provenance.sensitivity is Sensitivity.SECRET:
            raise StudyExportError("study source unavailable")
        records[identity] = record
        local[identity] = key
        return record

    for category in _CATEGORIES:
        visited: set[str] = set()
        pending = list(selection[category])
        while pending:
            identity = pending.pop()
            if identity in visited:
                continue
            record = source(identity)
            visited.add(identity)
            relations = store.portable_relations(local[identity])
            if {v["target_identity"] for v in relations} != {
                v["target_identity"] for v in record["references"]
            }:
                raise StudyExportError("study source references changed")
            for relation in relations:
                target = _uuid(relation["target_identity"])
                source(target, relation["target_drawer_id"])
                pending.append(target)
        cited[category] = sorted(visited - set(selection[category]))
    now = datetime.now(UTC)
    for identity in (v for values in selection.values() for v in values):
        provenance = WriteProvenance.from_json(json.dumps(records[identity]["provenance"]))
        if (
            (provenance.valid_from is not None and provenance.valid_from > now)
            or (provenance.valid_until is not None and provenance.valid_until <= now)
            or store.has_export_successor(local[identity])
        ):
            raise StudyExportError("selected study source is not current")
    return records, cited


def _render(
    category: str,
    source_id: str,
    wing: str,
    selected: list[str],
    cited: list[str],
    records: dict[str, dict[str, Any]],
) -> bytes:
    parts = [f"# Study source: {category}\n\nSource ID: {source_id}\nWing: {wing}\n"]
    for label, identities in (("Selected current evidence", selected), ("Cited history", cited)):
        parts.append(f"\n## {label}\n")
        for identity in identities:
            record = records[identity]
            body = record["drawer"]["content"]
            fence = "`" * max(3, max((len(v) + 1 for v in re.findall(r"`+", body)), default=3))
            attribution = {
                "identity": identity,
                "source_store_id": record["source_store_id"],
                "source_drawer_id": record["source_drawer_id"],
                "created_at": record["drawer"]["created_at"],
                "provenance": record["provenance"],
                "references": record["references"],
            }
            parts.append(
                f"\n### {identity}\n\nAuthored date: unknown\n\n"
                f"Attribution: {_canonical(attribution).decode('utf-8')}\n\n"
                f"{fence}text\n{body}\n{fence}\n"
            )
    return "".join(parts).encode("utf-8")


def curate_study_source(
    store: DrawerStore | ScopedStore,
    *,
    action: str,
    drawer_id: int,
    category: str,
    wing: str,
    notebook_key: str,
    output: Path,
    expected_generation: str | None = None,
    source_identity: str | None = None,
    source_sha256: str | None = None,
    also_remove: list[str] | None = None,
) -> dict[str, Any]:
    """Edit one selection, optionally retiring superseded peers in the same publication."""
    if action not in {"add", "remove"} or category not in _CATEGORIES:
        _refuse("choose add or remove and one of patterns, rules, walkthroughs, projects")
    if type(drawer_id) is not int or not 0 < drawer_id < 2**63:
        _refuse("study curation requires a positive drawer ID")
    if also_remove and action != "remove":
        _refuse("--also-remove is only valid with remove")
    selected: dict[str, list[str]] = {name: [] for name in _CATEGORIES}
    if (output / "CURRENT.json").exists():
        prior = read_study_sources(output)["manifest"]
        if prior["wing"] != wing or prior["notebook_key"] != notebook_key:
            _refuse("study output belongs to another notebook or wing")
        if expected_generation != _digest(_canonical(prior)):
            _refuse("provide the current --expected-generation from CURRENT.json")
        selected = {row["category"]: row["selected"] for row in prior["sources"]}
    elif expected_generation is not None:
        _refuse("expected study generation is missing")
    members = selected[category]
    context = store._portable_export() if isinstance(store, ScopedStore) else nullcontext()
    with context:
        identity = store.portable_identity(drawer_id)
        record = store.portable_source(drawer_id)
        if (
            record["identity"] != identity
            or record["drawer"]["wing"] != wing
            or (source_identity is not None and source_identity != identity)
            or (
                source_sha256 is not None
                and source_sha256 != _digest(record["drawer"]["content"].encode("utf-8"))
            )
        ):
            _refuse("drawer no longer matches the source, refresh the workspace")
        if action == "remove":
            if identity not in members:
                _refuse("drawer is not selected in this category")
            members.remove(identity)
            for peer in also_remove or []:
                if peer not in members:
                    _refuse("--also-remove requires distinct selected UUIDs in this category")
                key = store._portable_lookup(peer)
                if key is None or not store.has_export_successor(key):
                    _refuse("--also-remove requires a superseded drawer")
                members.remove(peer)
        elif identity not in members:
            members.append(identity)
    return export_study_sources(
        store,
        wing=wing,
        notebook_key=notebook_key,
        selection=selected,
        output=output,
        expected_generation=expected_generation or "",
    )


def export_study_sources(
    store: DrawerStore | ScopedStore,
    *,
    wing: str,
    notebook_key: str,
    selection: dict[str, list[str]],
    output: Path,
    expected_generation: str | None = None,
) -> dict[str, Any]:
    """Publish local sources. An empty expected generation requires a new export."""
    lock: Path | None = None
    temporary: Path | None = None
    descriptor: int | None = None
    try:
        wing, notebook_key = _name(wing), _name(notebook_key)
        selected = _selection(selection)
        root = Path(output).absolute()
        _safe(root, missing=True)
        root.mkdir(parents=True, exist_ok=True)
        _safe(root)
        lock_path = root / ".study.lock"
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        lock = lock_path
        prior = _read(root) if any(item != lock for item in root.iterdir()) else None
        if prior is not None and (
            prior["manifest"]["wing"] != wing or prior["manifest"]["notebook_key"] != notebook_key
        ):
            _refuse("study output belongs to another notebook or wing")
        # A full export or another one-drawer edit could have won the race since selection.
        if expected_generation is not None:
            actual = _digest(_canonical(prior["manifest"])) if prior else ""
            if actual != expected_generation:
                _refuse("study generation changed before publication, refresh the selection")
        context = store._portable_export() if isinstance(store, ScopedStore) else nullcontext()
        with context:
            records, cited = _collect(store, wing, selected)
            sources: list[dict[str, Any]] = []
            payloads: dict[str, bytes] = {}
            total = 0
            for category in _CATEGORIES:
                source_id = _source_id(notebook_key, wing, category)
                body = _render(
                    category, source_id, wing, selected[category], cited[category], records
                )
                total += len(body)
                if total > _MARKDOWN_LIMIT:
                    _refuse("study Markdown exceeds 8MiB")
                filename = f"{category}.md"
                payloads[filename] = body
                sources.append(
                    {
                        "category": category,
                        "source_id": source_id,
                        "revision": _digest(body),
                        "bytes": len(body),
                        "path": filename,
                        "selected": selected[category],
                        "cited": cited[category],
                    }
                )
            manifest = {
                "schema": "cairntir.study-sources.v1",
                "notebook_key": notebook_key,
                "wing": wing,
                "sources": sources,
            }
            manifest_bytes = _canonical(manifest)
            if len(manifest_bytes) > _MANIFEST_LIMIT:
                _refuse("study manifest exceeds 1MiB")
            generation = _digest(manifest_bytes)
            directory = root / "generations" / generation
            _safe(directory, missing=True)
            if directory.exists():
                _generation(root, generation)
            else:
                directory.parent.mkdir(exist_ok=True)
                stage = directory.parent / f".stage-{uuid4()}"
                stage.mkdir()
                for filename, data in {**payloads, "manifest.json": manifest_bytes}.items():
                    with (stage / filename).open("xb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                os.rename(stage, directory)
                _generation(root, generation)
            if _collect(store, wing, selected) != (records, cited):
                _refuse("study sources changed before publication")
        _safe(root)
        current = _read(root) if prior is not None or (root / "CURRENT.json").exists() else None
        if current != prior:
            _refuse("study pointer changed during publication")
        unchanged = prior is not None and prior["manifest"] == manifest
        if not unchanged:
            temporary = root / f".current-{uuid4()}.json"
            temporary.write_bytes(
                _canonical({"schema": "cairntir.study-current.v1", "generation": generation})
            )
            os.replace(temporary, root / "CURRENT.json")
        paths = {category: str(directory / f"{category}.md") for category in _CATEGORIES}
        previous = (
            {row["category"]: row["revision"] for row in prior["manifest"]["sources"]}
            if prior is not None
            else {}
        )
        return {
            "schema": "cairntir.study-export-receipt.v1",
            "status": "UNCHANGED" if unchanged else "PUBLISHED",
            "generation": generation,
            "sources": [{**row, "path": paths[row["category"]]} for row in sources],
            "changes": {
                row["category"]: (
                    "added"
                    if row["category"] not in previous
                    else "unchanged"
                    if previous[row["category"]] == row["revision"]
                    else "updated"
                )
                for row in sources
            },
            "validated_at": datetime.now(UTC).isoformat(),
            "notebooklm": {"status": "UNVERIFIED"},
        }
    except StudyExportError:
        raise
    except (CairntirError, OSError, ValueError, TypeError, KeyError) as exc:
        raise StudyExportError(f"study export refused: {exc}") from exc
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
        if descriptor is not None:
            os.close(descriptor)
        if lock is not None:
            lock.unlink()


_DELIVERED = "DELIVERED.json"
_DELIVERED_SCHEMA = "cairntir.study-delivered.v1"


def _delivery_name(category: str, revision: str) -> str:
    return f"{category}-{revision[:12]}.md"


def reconcile_notebook(output: Path, observed: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare a separately observed inventory to CURRENT, without asserting remote access."""
    manifest = read_study_sources(output)["manifest"]
    remaining = {_delivery_name(s["category"], s["revision"]): s for s in manifest["sources"]}
    if not isinstance(observed, list) or len(observed) != len(remaining):
        raise StudyExportError("expected exactly four observed notebook sources")
    for item in observed:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "source_id", "selected"}
            or not isinstance(item["name"], str)
            or not isinstance(item["selected"], list)
            or not all(isinstance(value, str) for value in item["selected"])
        ):
            raise StudyExportError("invalid notebook observation")
        source = remaining.pop(item["name"], None)
        if (
            not source
            or source["source_id"] != item["source_id"]
            or source["selected"] != sorted(item["selected"])
        ):
            raise StudyExportError("duplicate, stale or mismatched notebook source")
    return {
        "status": "matched",
        "basis": "supplied_inventory",
        "generation": _digest(_canonical(manifest)),
        "notebook_key": manifest["notebook_key"],
    }


def check_live_selection(store: DrawerStore, manifest: dict[str, Any]) -> list[int]:
    """Bind a validated snapshot back to its current exportable evidence."""
    selection = {s["category"]: s["selected"] for s in manifest["sources"]}
    wing = manifest["wing"]
    records, cited = _collect(store, wing, selection)
    for source in manifest["sources"]:
        category = source["category"]
        body = _render(
            category, source["source_id"], wing, selection[category], cited[category], records
        )
        if _digest(body) != source["revision"]:
            raise StudyExportError("live study evidence has changed")
    result = []
    for values in selection.values():
        for identity in values:
            key = store._portable_lookup(identity)
            if key is None:
                raise StudyExportError("study identity is no longer accessible")
            result.append(key)
    return sorted(set(result))


def _delivered(root: Path, notebook_key: str, wing: str) -> dict[str, str]:
    """Return category -> file name the last delivery plan said the notebook holds."""
    path = root / _DELIVERED
    if not path.exists():
        return {}
    value = _json(path)
    names = value.get("sources")
    if (
        set(value) != {"schema", "notebook_key", "wing", "sources"}
        or value["schema"] != _DELIVERED_SCHEMA
        or not isinstance(names, dict)
        or set(names) - set(_CATEGORIES)
        or any(
            not isinstance(name, str)
            or re.fullmatch(rf"{category}-[0-9a-f]{{12}}\.md", name) is None
            for category, name in names.items()
        )
    ):
        raise StudyExportError("study delivery record is invalid")
    if value["notebook_key"] != notebook_key or value["wing"] != wing:
        raise StudyExportError("study delivery folder belongs to another notebook or wing")
    return dict(names)


def stage_notebook_delivery(output: Path, destination: Path) -> dict[str, Any]:
    """Stage the current export as uniquely named files and plan the notebook change.

    The plan compares the current export with what the previous plan in this
    destination said the notebook holds. It never contacts NotebookLM. A person
    applies each plan to the notebook before staging the next one.
    """
    try:
        snapshot = _read(Path(output).absolute())
        manifest = snapshot["manifest"]
        wing, notebook_key = manifest["wing"], manifest["notebook_key"]
        root = Path(destination).absolute()
        _safe(root, missing=True)
        if root.exists() and not root.is_dir():
            _refuse("study delivery destination is not a directory")
        known = _delivered(root, notebook_key, wing) if root.exists() else {}
        if root.exists():
            allowed = {_DELIVERED, *known.values()}
            if any(p.name not in allowed for p in root.iterdir()):
                _refuse("study delivery folder contains files this exporter does not own")
        root.mkdir(parents=True, exist_ok=True)
        _safe(root)
        current: dict[str, str] = {}
        plan: list[dict[str, Any]] = []
        for row in manifest["sources"]:
            category = row["category"]
            name = _delivery_name(category, row["revision"])
            data = _bytes(Path(snapshot["paths"][category]), _MARKDOWN_LIMIT)
            if _digest(data) != row["revision"]:
                _refuse("study source revision changed after validation")
            target = root / name
            if not target.exists() or target.read_bytes() != data:
                _safe(target, missing=True)
                temporary = root / f".stage-{uuid4()}.tmp"
                try:
                    temporary.write_bytes(data)
                    os.replace(temporary, target)
                finally:
                    if temporary.exists():
                        temporary.unlink()
            current[category] = name
            previous = known.get(category)
            action = "add" if previous is None else "keep" if previous == name else "replace"
            plan.append(
                {
                    "category": category,
                    "action": action,
                    "upload": name if action != "keep" else None,
                    "remove": previous if action == "replace" else None,
                    "name": name,
                    "path": str(target),
                    "revision": row["revision"],
                }
            )
        record = _canonical(
            {
                "schema": _DELIVERED_SCHEMA,
                "notebook_key": notebook_key,
                "wing": wing,
                "sources": current,
            }
        )
        if not (root / _DELIVERED).exists() or (root / _DELIVERED).read_bytes() != record:
            temporary = root / f".delivered-{uuid4()}.tmp"
            try:
                temporary.write_bytes(record)
                os.replace(temporary, root / _DELIVERED)
            finally:
                if temporary.exists():
                    temporary.unlink()
        for stale in set(known.values()) - set(current.values()):
            (root / stale).unlink(missing_ok=True)
        return {
            "schema": "cairntir.study-delivery-plan.v1",
            "generation": hashlib.sha256(_canonical(manifest)).hexdigest(),
            "destination": str(root),
            "plan": plan,
            "notebooklm": {"status": "UNVERIFIED"},
        }
    except StudyExportError:
        raise
    except (CairntirError, OSError, ValueError, TypeError, KeyError) as exc:
        raise StudyExportError(f"study delivery refused: {exc}") from exc
