"""Reconcile curated study sources offline or through Google's licensed notebooks API."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from uuid import uuid4

from cairntir.backups import _file_lock
from cairntir.memory.store import DrawerStore
from cairntir.study import (
    _MARKDOWN_LIMIT,
    StudyExportError,
    _bytes,
    _canonical,
    _delivery_name,
    _digest,
    _json,
    _safe,
    _uuid,
    check_live_selection,
    read_study_sources,
    reconcile_notebook,
    stage_notebook_delivery,
)

_RESOURCE = re.compile(r"projects/[0-9]+/locations/(us|eu|global)/notebooks/[A-Za-z0-9_-]+")
_TITLE = re.compile(r"(patterns|rules|walkthroughs|projects)-[a-f0-9]{12}\.md")
_COMPLETE = "SOURCE_STATUS_COMPLETE"
_LIMIT = 4 * 1024 * 1024


def _observations(sources: list[dict[str, Any]], observed: list[dict[str, Any]]) -> dict[str, str]:
    remaining = {item["source_id"]: item for item in sources}
    result = {}
    for row in observed:
        if (
            not isinstance(row, dict)
            or set(row) != {"source_id", "name", "selected"}
            or not isinstance(row["source_id"], str)
            or not isinstance(row["name"], str)
            or not isinstance(row["selected"], list)
        ):
            raise StudyExportError("invalid notebook observation")
        source = remaining.pop(row["source_id"], None)
        match = _TITLE.fullmatch(row["name"])
        if not source or not match or match[1] != source["category"]:
            raise StudyExportError("duplicate or mismatched notebook source")
        selected = sorted(_uuid(item) for item in row["selected"])
        current = _delivery_name(source["category"], source["revision"])
        if len(set(selected)) != len(selected) or (
            row["name"] == current and selected != source["selected"]
        ):
            raise StudyExportError("mismatched notebook selection")
        result[source["category"]] = row["name"]
    return result


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise StudyExportError("ambiguous Enterprise response with duplicate fields")
    return result


def _request(
    resource: str, operation: str = "", body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Use only the regional Google endpoint with redirects and retries disabled."""
    match = _RESOURCE.fullmatch(resource)
    if match is None:
        raise StudyExportError("invalid Enterprise notebook resource")
    token = os.environ.get("CAIRNTIR_NOTEBOOKLM_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise StudyExportError("set CAIRNTIR_NOTEBOOKLM_TOKEN to a Google OAuth access token")
    connection = HTTPSConnection(f"{match[1]}-discoveryengine.googleapis.com", timeout=30)
    try:
        connection.request(
            "POST" if body is not None else "GET",
            f"/v1alpha/{resource}{operation}",
            body=_canonical(body) if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise StudyExportError(f"Enterprise notebook request failed (HTTP {response.status})")
        data = response.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise StudyExportError("Enterprise notebook response exceeded 4 MiB")
        result = json.loads(data, object_pairs_hook=_unique_object)
        if not isinstance(result, dict):
            raise StudyExportError("invalid Enterprise notebook response")
    except (HTTPException, OSError, ValueError, RecursionError):
        # An exception, redirect or error payload may contain credentials or study text.
        raise StudyExportError("Enterprise notebook request or response failed") from None
    finally:
        connection.close()
    return result


def _valid_id(resource: str, name: Any) -> bool:
    return isinstance(name, str) and bool(
        re.fullmatch(re.escape(resource) + r"/sources/[a-zA-Z0-9_-]+", name)
    )


def _inventory(resource: str, owned: dict[str, str], retiring: list[str]) -> dict[str, str]:
    """Require an explicit inventory and all acknowledged sources except pending removals.

    Google's notebooks.get guide omits sources for an empty notebook. That wire
    shape is indistinguishable from an incomplete response. Only an explicit
    empty array can establish emptiness for automatic uploads.
    """
    notebook = _request(resource)
    if "sources" not in notebook:
        raise StudyExportError(
            "Enterprise notebook omitted its sources inventory. If empty, add a titled "
            "non-study source manually and retry."
        )
    sources = notebook["sources"]
    notebook_id = resource.rsplit("/", 1)[1]
    if (
        notebook.get("name") != resource
        or notebook.get("notebookId", notebook_id) != notebook_id
        or not isinstance(sources, list)
        or notebook.get("nextPageToken")
        or notebook.get("unreachable")
        or notebook.get("partialFailure")
    ):
        raise StudyExportError("unexpected Enterprise notebook identity or inventory")
    statuses: dict[str, str] = {}
    seen = set()
    for item in sources:
        if not isinstance(item, dict) or not _valid_id(resource, item.get("name")):
            raise StudyExportError("invalid notebook source resource")
        name = item["name"]
        if name in seen:
            raise StudyExportError("duplicate notebook source resource")
        seen.add(name)
        if "sourceId" in item and item["sourceId"] != {"id": name.rsplit("/", 1)[1]}:
            raise StudyExportError("inconsistent notebook source identifier")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise StudyExportError("invalid notebook source title")
        if not _TITLE.fullmatch(title) and item["name"] not in owned.values():
            continue
        if title in statuses or owned.get(title) != item["name"]:
            raise StudyExportError(
                "duplicate, renamed or unowned study source in Enterprise notebook"
            )
        settings = item.get("settings", {})
        if not isinstance(settings, dict) or not isinstance(settings.get("status"), str):
            raise StudyExportError("missing Enterprise source status")
        statuses[title] = settings["status"]
    if owned.keys() - statuses.keys() - set(retiring):
        raise StudyExportError(
            "acknowledged source missing from notebook, check inventory and retry"
        )
    return statuses


def _save(path: Path, receipt: dict[str, Any]) -> None:
    temporary = path.with_suffix(f".{uuid4()}.tmp")
    with temporary.open("xb") as handle:
        handle.write(_canonical(receipt))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _apply(
    open_store: Callable[[], AbstractContextManager[DrawerStore]],
    output: Path,
    manifest: dict[str, Any],
    plan: list[dict[str, Any]],
    ledger: Path,
) -> dict[str, Any]:
    resource = manifest["notebook_key"]
    binding = {
        "schema": "cairntir.study-sync-receipt.v1",
        "notebook": resource,
        "wing": manifest["wing"],
    }
    receipt = _json(ledger) if ledger.exists() else {**binding, "owned": {}}
    owned = receipt.get("owned")
    retiring = receipt.get("retiring", [])
    if (
        not isinstance(owned, dict)
        or {k: v for k, v in receipt.items() if k != "retiring"} != {**binding, "owned": owned}
        or not isinstance(retiring, list)
        or any(not isinstance(title, str) or title not in owned for title in retiring)
        or any(not _TITLE.fullmatch(k) or not _valid_id(resource, v) for k, v in owned.items())
        or len(set(owned.values())) != len(owned)
    ):
        raise StudyExportError("invalid or mismatched Enterprise receipt")

    def check_current() -> None:
        if read_study_sources(output)["manifest"] != manifest:
            raise StudyExportError("study export changed during sync")
        # A read-only store is a snapshot. Reopen it after network calls so
        # a concurrent correction blocks subsequent transfers and retirement.
        with open_store() as store:
            check_live_selection(store, manifest)

    check_current()
    statuses = _inventory(resource, owned, retiring)
    desired = {row["name"] for row in plan}
    missing = desired - statuses.keys()
    if desired.intersection(retiring):
        raise StudyExportError("selected notebook revision is being retired, inspect before retry")
    for row in plan:
        title = row["name"]
        if title not in missing:
            continue
        check_current()
        data = _bytes(Path(row["path"]), _MARKDOWN_LIMIT)
        if _digest(data) != row["revision"]:
            raise StudyExportError("staged file changed during sync")
        reply = _request(
            resource,
            "/sources:batchCreate",
            {"userContents": [{"textContent": {"sourceName": title, "content": data.decode()}}]},
        )
        created = reply.get("sources")
        if (
            not isinstance(created, list)
            or len(created) != 1
            or not isinstance(created[0], dict)
            or created[0].get("title") != title
            or not _valid_id(resource, created[0].get("name"))
            or created[0]["name"] in owned.values()
        ):
            raise StudyExportError("invalid source creation receipt, inspect notebook before retry")
        owned[title] = created[0]["name"]
        _save(ledger, receipt)

    def require_complete(inventory: dict[str, str]) -> None:
        if any(inventory.get(name) != _COMPLETE for name in desired):
            raise StudyExportError(
                "incomplete notebook sources, inspect processing status and retry"
            )

    if missing:
        statuses = _inventory(resource, owned, retiring)
    require_complete(statuses)
    obsolete = sorted(statuses.keys() - desired)
    if obsolete:
        if any(statuses[k] == "SOURCE_STATUS_PENDING_DELETION" for k in obsolete):
            raise StudyExportError("notebook deletion still processing, retry later")
        # Only retire exact IDs from local create receipts, after all replacement
        # titles and IDs are independently observed as complete in this notebook.
        check_current()
        # An interrupted final GET must not look like an unexplained omission on retry.
        receipt["retiring"] = obsolete
        _save(ledger, receipt)
        _request(resource, "/sources:batchDelete", {"names": [owned[k] for k in obsolete]})
        statuses = _inventory(resource, owned, obsolete)
        require_complete(statuses)
        if statuses.keys() != desired:
            raise StudyExportError("stale notebook sources remain, inspect notebook and retry")
    check_current()
    if owned.keys() != desired or "retiring" in receipt:
        receipt.pop("retiring", None)
        receipt["owned"] = {k: owned[k] for k in desired}
        _save(ledger, receipt)
    return {
        "status": "matched",
        "basis": "enterprise_inventory",
        "created": sorted(missing),
        "retired": obsolete,
        "receipt": str(ledger),
    }


def sync_notebook(
    output: Path,
    destination: Path,
    *,
    observed: list[dict[str, Any]] | None = None,
    enterprise: str | None = None,
    apply: bool = False,
    open_store: Callable[[], AbstractContextManager[DrawerStore]] | None = None,
) -> dict[str, Any]:
    """Stage current sources, with optional inventory comparison or explicit cloud sync."""
    output = output.absolute()
    if destination.resolve().is_relative_to(output.resolve()):
        raise StudyExportError("stage notebook files outside the study export")
    manifest = read_study_sources(output)["manifest"]
    if enterprise is not None and (
        observed is not None
        or not _RESOURCE.fullmatch(enterprise)
        or enterprise != manifest["notebook_key"]
    ):
        raise StudyExportError("Enterprise resource must match the export's notebook key")
    if apply and (enterprise is None or open_store is None):
        raise StudyExportError("apply requires an Enterprise notebook and a live store")
    sources = manifest["sources"]
    actual = _observations(sources, observed) if observed is not None else {}
    staged = stage_notebook_delivery(output, destination)
    if staged["generation"] != _digest(_canonical(manifest)):
        raise StudyExportError("study export changed during staging")
    staged.update(
        schema="cairntir.study-sync.v1",
        notebook_key=manifest["notebook_key"],
        wing=manifest["wing"],
    )
    for row, source in zip(staged["plan"], sources, strict=True):
        current = actual.get(row["category"])
        if observed is None:
            action = "inspect"
        elif current is None:
            action = "add"
        else:
            action = "keep" if row["name"] == current else "replace"
        row.update(
            source_id=source["source_id"],
            selected=source["selected"],
            action=action,
            upload=row["name"] if action in {"add", "replace"} else None,
            remove=current if action == "replace" else None,
        )
    if observed is not None:
        if all(row["action"] == "keep" for row in staged["plan"]):
            matched = reconcile_notebook(output, observed)
            if matched["generation"] != staged["generation"]:
                raise StudyExportError("study export changed during comparison")
            staged["notebooklm"] = matched
        else:
            staged["notebooklm"] = {"status": "changes_needed", "basis": "supplied_inventory"}
    if apply and open_store is not None:
        ledger = output.with_name(f".{output.name}.notebook-sync.json")
        lock = ledger.with_suffix(".lock")
        _safe(ledger, missing=True)
        _safe(lock, missing=True)
        with _file_lock(lock, create=True) as acquired:
            if not acquired:
                raise StudyExportError("another notebook sync is running")
            result = _apply(open_store, output, manifest, staged["plan"], ledger)
        staged["notebooklm"] = result
        for row in staged["plan"]:
            row["action"] = "created" if row["name"] in result["created"] else "kept"
    return staged
