"""Release guards for canonical channel evidence through outline generation and export."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from cairntir import ideation_channels as channels
from cairntir import ideation_outlines as outlines
from cairntir.access import AccessDenied, bind_grant, issue_grant, revoke_grant
from cairntir.durability import WorkflowState
from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.provenance import WriteProvenance


@pytest.fixture
def case(tmp_path, monkeypatch):
    # Reuse the audited synthetic exchanges. Only copied inputs are modified.
    monkeypatch.syspath_prepend(str(Path.cwd() / "tests" / "acceptance"))
    from ideation_assembler_unit import fixtures as nodes
    from ideation_outlines_unit import i03_factory as source
    from ideation_outlines_unit import provider_fixture as whole

    root = tmp_path / "sources"
    shutil.copytree(source.HERE / "sources", root)
    vault = tmp_path / "vault"
    vault.mkdir()
    with DrawerStore(tmp_path / "drafts.db", HashEmbeddingProvider(dimension=32)) as db:
        yield SimpleNamespace(
            db=db,
            root=root,
            vault=vault,
            wing="juniper",
            source=source,
            nodes=nodes,
            whole=whole,
            selection=json.loads((source.HERE / "selection.json").read_bytes()),
            profiles=json.loads((source.HERE / "profiles.json").read_bytes()),
        )


def channel_args(c):
    return {
        "wing": c.wing,
        "selection": c.selection,
        "profiles": c.profiles,
        "source_root": c.root,
        "idempotency_key": "catalog",
        "adapter": c.source.FixtureAdapter(),
    }


def outline_args(c, strategy):
    channel = channels.generate_channel_set(c.db, **channel_args(c))
    demo = c.nodes.demo()
    request = dict(
        demo["requests"][0],
        request_id="discussion",
        idea_id=c.selection["idea_id"],
        hook_id="community-discussion",
        format_id="catalog-workshop",
    )
    plan = None
    if strategy == "staged_v2":
        row = c.nodes.canonical_plan(request, c.selection, c.root)
        plan = {"schema": demo["assembly_plan"]["schema"], "requests": [row["assembly_plan_entry"]]}
        adapter = c.nodes.FixtureAdapter([row])
    else:
        output = c.whole.output_for(request, source_ids=("SYN-SELECT", "SYN-DETAIL"))
        adapter = c.whole.FixtureAdapter([output])
    return {
        "wing": c.wing,
        "context": {"kind": "i03", "ref": channel["ref"]},
        "requests": [request],
        "source_root": c.root,
        "adapter": adapter,
        "idempotency_key": "draft",
        "strategy": strategy,
        "assembly_plan": plan,
    }


@pytest.fixture(params=["monolithic_v1", "staged_v2"])
def draft(case, request):
    return outline_args(case, request.param)


def test_graph_reopens_from_retained_evidence_and_requires_both_rooms_for_export(case, draft):
    result = outlines.generate_outline_set(case.db, **draft)
    ref = result["ref"]
    scope = [{"wing": case.wing}]
    token = issue_grant(case.db, scopes=scope, capabilities=["read", "export"])
    reader = bind_grant(case.db, token)
    assert outlines.get_outline_set(reader, ref)["outlines"] == result["outlines"]
    partial = issue_grant(
        case.db,
        scopes=[{"wing": case.wing, "rooms": [ref["room"]]}],
        capabilities=["read", "export"],
    )
    with pytest.raises(AccessDenied):
        outlines.project_outline_set(
            bind_grant(case.db, partial), ref, vault_path=case.vault, source_root=case.root
        )
    assert not list(case.vault.iterdir())
    receipt = outlines.project_outline_set(
        reader, ref, vault_path=case.vault, source_root=case.root
    )
    assert receipt["projection_status"] == "ready"
    revoke_grant(case.db, token)
    with pytest.raises(AccessDenied):
        outlines.get_outline_set(reader, ref)


def _set(obj, path, value):
    *parents, name = path.split(".")
    for key in parents:
        obj = obj[int(key) if key.isdigit() else key]
    obj[int(name) if name.isdigit() else name] = value


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("selection.attribution", "confirmed"),
        ("selection.sources", []),
        ("selection.idea_id", "bad id"),
        ("selection.title", "\ud800"),
        ("selection.sources.0.sha256", "x" * 64),
        ("profiles", []),
        ("profiles.0.audience", "  "),
        ("cancel", True),
        ("idempotency_key", " catalog"),
        ("adapter", None),
    ],
)
def test_invalid_editorial_input_never_starts_a_channel_attempt(case, path, value):
    args = channel_args(case)
    adapter = args["adapter"]
    _set(args, path, value)
    with pytest.raises(channels.ChannelError) as error:
        channels.generate_channel_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    assert adapter.calls == 0
    assert not case.db.list_by(wing=case.wing, limit=None)


@pytest.mark.parametrize("fault", ["nested heading", "oversize", "directory", "file as root"])
def test_even_an_exact_digest_needs_a_bounded_regular_source_and_owned_section(case, fault):
    source = case.selection["sources"][0]
    path = case.root / source["path"]
    args = channel_args(case)
    if fault == "directory":
        path.unlink()
        path.mkdir()
    elif fault == "file as root":
        args["source_root"] = path
    else:
        replacement = b"## Other workshop\n" if fault == "nested heading" else b"x" * 16385
        excerpt = source["excerpt"].encode()
        data = path.read_bytes().replace(excerpt, replacement + excerpt)
        path.write_bytes(data)
        source["sha256"] = hashlib.sha256(data).hexdigest()
    with pytest.raises(channels.ChannelError) as error:
        channels.generate_channel_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    assert args["adapter"].calls == 0
    assert not case.db.list_by(wing=case.wing, limit=None)


@pytest.mark.parametrize(
    "identity",
    [
        {"kind": "ollama"},
        {"prompt_version": "old"},
        {"endpoint": "http://127.0.0.1:11434"},
    ],
)
def test_injected_channel_generator_cannot_claim_transport_or_change_prompt(case, identity):
    args = channel_args(case)
    adapter = args["adapter"]
    adapter.identity = {**adapter.identity, **identity}
    with pytest.raises(channels.ChannelError) as error:
        channels.generate_channel_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    assert adapter.calls == 0


def test_channel_generation_refuses_open_transaction_and_wrong_wire(case):
    args = channel_args(case)
    with case.db.transaction(), pytest.raises(channels.ChannelError) as error:
        channels.generate_channel_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    args["adapter"].prepare = lambda *_: b'{"different":true}'
    with pytest.raises(channels.ChannelError) as error:
        channels.generate_channel_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    assert args["adapter"].calls == 0
    assert not case.db.list_by(wing=case.wing, limit=None)


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("wrong selection", "INVALID_RESPONSE"),
        ("schema", "INVALID_RESPONSE"),
        ("counter", "INVALID_RESPONSE"),
        ("empty sources", "INVALID_RESPONSE"),
        ("assumptions", "INVALID_RESPONSE"),
        ("duplicate", "INVALID_RESPONSE"),
        ("forbidden claim", "CONSTRAINT_VIOLATION"),
        ("oversize", "CONSTRAINT_VIOLATION"),
        ("NaN", "INVALID_RESPONSE"),
        ("1e999", "INVALID_RESPONSE"),
        ("{}", "INVALID_RESPONSE"),
        ("parsed", "INVALID_RESPONSE"),
    ],
)
def test_invalid_channel_response_is_durable_and_never_publishes(case, fault, code):
    args = channel_args(case)
    adapter = args["adapter"]
    original = adapter.generate
    if fault == "wrong selection":
        adapter.identity = {**adapter.identity, "kind": "host_response"}

    def bad_response(raw, *, cancel=None):
        envelope = json.loads(original(raw, cancel=cancel))
        body = json.loads(envelope["response"])
        if fault == "wrong selection":
            return case.source.canonical(
                {"angle": case.selection["title"], "idea_id": "other", "response": body}
            )
        if fault == "counter":
            envelope["eval_count"] = -1
        elif fault == "schema":
            body["schema"] = "unknown.version"
        elif fault == "forbidden claim":
            body["adaptations"][1]["content"]["body"] = "This is GUARANTEED."
        elif fault == "duplicate":
            body["assumptions"] *= 2
        elif fault == "empty sources":
            body["adaptations"][2]["source_ids"] = []
        elif fault == "assumptions":
            body["assumptions"] = None
        elif fault == "oversize":
            return b"x" * 131073
        elif fault == "parsed":
            return envelope
        else:
            return fault.encode()
        envelope["response"] = json.dumps(body)
        return case.source.canonical(envelope)

    adapter.generate = bad_response
    for _ in range(2):
        with pytest.raises(channels.ChannelError) as error:
            channels.generate_channel_set(case.db, **args)
        assert error.value.code == code
    assert adapter.calls == 1
    kinds = [d.metadata["kind"] for d in case.db.list_by(wing=case.wing, limit=None)]
    assert kinds.count("cairntir.channel-failure.v1") == 1
    assert "cairntir.channel-result.v1" not in kinds


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("wing", "other"),
        ("wing", "invalid wing"),
        ("cancel", "stop"),
        ("requests.0.idea_id", "unrelated"),
        ("requests.0.finished_length.unit", "hours"),
        ("requests.0.format_id", "\ud800"),
        ("idempotency_key", "draft "),
        ("adapter", None),
    ],
)
def test_outline_preflight_rejects_unbound_requests_before_any_write(case, draft, path, value):
    adapter = draft["adapter"]
    _set(draft, path, value)
    with pytest.raises(outlines.OutlineError) as error:
        outlines.generate_outline_set(case.db, **draft)
    assert error.value.code == "INVALID_INPUT"
    assert adapter.calls == 0
    assert not case.db.list_by(room="ideation-outlines", limit=None)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "ollama"},
        {"prompt_version": "unrecognized"},
        {"timeout_seconds": 30.0},
    ],
)
def test_outline_adapter_cannot_falsify_attestation(case, draft, changes):
    adapter = draft["adapter"]
    adapter.identity = {**adapter.identity, **changes}
    with pytest.raises(outlines.OutlineError) as error:
        outlines.generate_outline_set(case.db, **draft)
    assert error.value.code == "INVALID_INPUT"
    assert adapter.calls == 0


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("assembly_plan", None),
        ("assembly_plan.schema", "unknown"),
        ("assembly_plan.requests.0.request_id", "crossed"),
        ("assembly_plan.requests.0.spans.0.span_sha256", "abc"),
        ("assembly_plan.requests.0.component_bindings.1.slot", "opening"),
        ("assembly_plan.requests.0.actions.1.key", "verify"),
        ("assembly_plan.requests.0.actions.1.kind", "verification"),
    ],
)
def test_stitching_contract_is_checked_before_first_node(case, path, value):
    args = outline_args(case, "staged_v2")
    _set(args, path, value)
    with pytest.raises(outlines.OutlineError) as error:
        outlines.generate_outline_set(case.db, **args)
    assert error.value.code == "INVALID_INPUT"
    assert args["adapter"].calls == 0
    assert not case.db.list_by(wing=case.wing, room="ideation-outlines", limit=None)


def assert_failed_attempt(c, args, code, calls):
    refs = []
    for _ in range(2):
        with pytest.raises(outlines.OutlineError) as error:
            outlines.generate_outline_set(c.db, **args)
        assert error.value.code == code
        refs.append(error.value.attempt_ref)
    assert refs[0] and refs[0] == refs[1]
    assert args["adapter"].calls == calls
    evidence = json.loads(c.db.get(refs[0]["drawer_id"]).content)
    assert evidence["code"] == code
    kinds = [
        d.metadata["kind"] for d in c.db.list_by(wing=c.wing, room="ideation-outlines", limit=None)
    ]
    assert kinds.count(evidence["schema"]) == 1
    assert not any(
        k.startswith(("cairntir.outline-set.", "cairntir.outline-action.", "cairntir.outline.v"))
        for k in kinds
    )
    return refs[0]


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("disconnect", "PROVIDER_UNAVAILABLE"),
        ("oversize", "CONSTRAINT_VIOLATION"),
        ("decoded", "INVALID_RESPONSE"),
        ("partial", "INVALID_RESPONSE"),
        ("cancelled stream", "INVALID_RESPONSE"),
        ("surrogate", "INVALID_RESPONSE"),
    ],
)
def test_recorded_provider_failure_does_not_redispatch_or_publish_partial_outline(
    case, draft, fault, code
):
    adapter = draft["adapter"]
    original = adapter.generate

    def interrupted(wire, *, cancel=None):
        response = original(wire, cancel=cancel)
        if fault == "disconnect":
            raise ConnectionResetError("interrupted synthetic exchange")
        if fault == "oversize":
            return b"x" * 131073
        envelope = json.loads(response)
        if fault == "decoded":
            return envelope
        if fault == "partial":
            del envelope["done_reason"]
        elif fault == "cancelled stream":
            envelope["done"] = False
        else:
            envelope["response"] = "\ud800"
        return json.dumps(envelope).encode()

    adapter.generate = interrupted
    ref = assert_failed_attempt(case, draft, code, 1)
    evidence = json.loads(case.db.get(ref["drawer_id"]).content)
    if fault in {"disconnect", "oversize", "decoded"}:
        assert evidence["raw_availability"] == "unavailable"
        assert evidence["raw_response_base64"] is None
    else:
        assert evidence["raw_availability"] == "returned"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("request_id", "other-request"),
        ("outline.key_points.1.point.id", "opening"),
        ("outline.key_points.1.example.attribution", "generated_planning"),
        ("outline.bridges.1.from_component_id", "opening"),
        ("outline.cta.text", "    writeabridgehere    "),
        ("outline.actions.1.id", "check-claims"),
        ("outline.actions.0.component_ids", ["opening"]),
        ("outline.assumptions.0.verification_action_id", "make-draft"),
    ],
)
def test_whole_response_must_join_to_the_same_request_components_and_verifier(case, path, value):
    args = outline_args(case, "monolithic_v1")
    output = args["adapter"].outputs[0]
    _set(output, path, value)
    assert_failed_attempt(case, args, "INVALID_RESPONSE", 1)


@pytest.mark.parametrize("fault", ["repeated assumption", "verification only"])
def test_whole_outline_needs_unique_assumptions_and_production_work(case, fault):
    args = outline_args(case, "monolithic_v1")
    result = args["adapter"].outputs[0]["outline"]
    if fault == "repeated assumption":
        result["assumptions"] *= 2
    else:
        for action in result["actions"]:
            action["kind"] = "verification"
    assert_failed_attempt(case, args, "INVALID_RESPONSE", 1)


@pytest.mark.parametrize("fault", ["reused example", "verification gap", "too many assumptions"])
def test_complete_node_set_can_still_fail_cross_node_validation(case, fault):
    args = outline_args(case, "staged_v2")
    outputs = args["adapter"].outputs
    if fault == "reused example":
        outputs[3]["example"] = outputs[1]["example"].swapcase()
    elif fault == "verification gap":
        args["assembly_plan"]["requests"][0]["actions"][0]["component_slots"] = ["opening"]
    else:
        for i, output in enumerate(outputs):
            output["assumptions"] = [f"Workshop observation {i} needs a new catalog check."]
        outputs[0]["assumptions"].append("The mock counts may repeat one older observation.")
    ref = assert_failed_attempt(case, args, "INVALID_RESPONSE", len(outputs))
    evidence = json.loads(case.db.get(ref["drawer_id"]).content)
    assert evidence["operation_stage"] == "before_commit"
    assert len(evidence["exchange_refs"]) == len(outputs)


def test_staged_placeholder_fails_at_the_first_unusable_node(case):
    args = outline_args(case, "staged_v2")
    args["adapter"].outputs[-2]["bridges"][0] = "    writeabridgehere    "
    assert_failed_attempt(case, args, "INVALID_RESPONSE", 7)


def test_channel_source_disappears_then_changes_without_rewriting_history(case):
    args = channel_args(case)
    result = channels.generate_channel_set(case.db, **args)
    path = case.root / case.selection["sources"][0]["path"]
    before = path.read_bytes()
    path.unlink()
    for status in ("unverified", "historical", "current"):
        replay = channels.generate_channel_set(case.db, **args)
        assert replay["replayed"] and replay["currentness"] == status
        assert replay["ref"] == result["ref"] and replay["adaptations"] == result["adaptations"]
        if status == "unverified":
            path.write_bytes(before + b"\nUpdated catalog.")
        elif status == "historical":
            path.write_bytes(before)
    assert args["adapter"].calls == 1


def forged_copy(c, ref, path, value):
    """Rehash a separate immutable graph so a stale outer digest cannot explain refusal."""
    original = c.db.get(ref["drawer_id"])
    core = json.loads(original.content)
    metadata = original.metadata
    if "/" in path:
        child_path, rest = path.split("/", 1)
        child = core
        for key in child_path.split("."):
            child = child[int(key) if key.isdigit() else key]
        replacement = forged_copy(c, child, rest, value)
        metadata["derived_from"] = [
            replacement["drawer_id"] if i == child["drawer_id"] else i
            for i in metadata["derived_from"]
        ]
        _set(core, child_path, replacement)
    elif path == "metadata":
        metadata["derived_from"] = value
    elif path != "encoding":
        _set(core, path, value)
    body = json.dumps(core, indent=2).encode() if path == "encoding" else c.source.canonical(core)
    clone = c.db.add(
        Drawer(wing=original.wing, room=original.room, content=body.decode(), metadata=metadata),
        provenance=WriteProvenance.create(host="library", capture_path="release_fixture"),
    )
    return {
        **ref,
        "drawer_id": clone.id,
        "portable_identity": c.db.portable_identity(clone.id),
        "content_sha256": hashlib.sha256(body).hexdigest(),
    }


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("metadata", []),
        ("encoding", None),
        ("schema", "cairntir.channel-prepared.v1"),
        ("prepared_ref/state", "COMMITTED"),
        ("prepared_ref/origin_ref/schema", "unrecorded"),
        ("prepared_ref/input.selection.title", "Substituted idea"),
        ("prepared_ref/input.profiles", []),
        ("prepared_ref/request_sha256", "a" * 64),
        ("origin_ref.content_sha256", "b" * 64),
        ("output.adaptations.0.hook", "A replacement never returned by the provider."),
        ("raw_response_base64", "%"),
        ("generation_provenance.kind", "builtin_ollama_transport"),
    ],
)
def test_rehashed_channel_fork_cannot_replace_the_origin_or_retained_exchange(case, path, value):
    result = channels.generate_channel_set(case.db, **channel_args(case))
    fork = forged_copy(case, result["ref"], path, value)
    with pytest.raises(channels.ChannelError) as error:
        channels.project_channel_set(case.db, fork, vault_path=case.vault)
    assert error.value.code == "CORRUPT_ARTIFACT"
    assert not list(case.vault.iterdir())
    assert channels.get_channel_set(case.db, result["ref"])["adaptations"] == result["adaptations"]


def assert_rejected_fork(c, ref, path, value):
    fork = forged_copy(c, ref, path, value)
    with pytest.raises(outlines.OutlineError) as error:
        outlines.project_outline_set(c.db, fork, vault_path=c.vault, source_root=c.root)
    assert error.value.code == "CORRUPT_ARTIFACT", path
    assert not list(c.vault.iterdir())


def test_rehashed_outline_forks_do_not_override_retained_exchanges_or_action_links(case, draft):
    receipt = outlines.generate_outline_set(case.db, **draft)
    ref = receipt["ref"]
    for path, value in [
        ("metadata", []),
        ("encoding", None),
        ("schema", "cairntir.outline-set.v999"),
        ("items.0.request_id", "stale"),
        ("items.0.outline_ref.wing", "foreign"),
        ("items.0.outline_ref/outline.title", "Replacement never drafted"),
        ("items.0.action_refs.0/status", "completed"),
        ("items.0.action_refs", []),
    ]:
        assert_rejected_fork(case, ref, path, value)
    if draft["strategy"] == "staged_v2":
        for path, value in [
            ("master_ref/prompt_prefix", "Unreviewed prefix"),
            ("master_ref/context.kind", "different"),
            ("master_ref/quotes.0.0.source_byte_end", 1),
            ("master_ref/quotes.0", []),
            ("nodes.1.prepared_ref/wire.request_sha256", "f" * 64),
            ("nodes.1.exchange_ref/node_index", 0),
            ("operator_approved", True),
        ]:
            assert_rejected_fork(case, ref, path, value)
        exchange = "nodes.0.exchange_ref/"
    else:
        for path, value in [
            ("prepared_ref/wires.0.request_sha256", "f" * 64),
            ("context_ref.content_sha256", "a" * 64),
            ("items.0.outline_ref/exchange_ref/request_index", 2),
        ]:
            assert_rejected_fork(case, ref, path, value)
        exchange = "items.0.outline_ref/exchange_ref/"
    assert_rejected_fork(case, ref, exchange + "raw_response_base64", "!")
    assert_rejected_fork(case, ref, exchange + "raw_response_sha256", "f" * 64)
    assert outlines.get_outline_set(case.db, ref)["outlines"] == receipt["outlines"]


def test_channel_and_outline_refs_require_exact_portable_identity_even_for_real_row_ids(
    case, draft
):
    receipt = outlines.generate_outline_set(case.db, **draft)
    for read, ref, expected in [
        (channels.get_channel_set, draft["context"]["ref"], channels.ChannelError),
        (outlines.get_outline_set, receipt["ref"], outlines.OutlineError),
    ]:
        for change in [
            {"room": "other-room"},
            {"portable_identity": None},
            {"portable_identity": "invalid"},
            {"portable_identity": "{" + ref["portable_identity"] + "}"},
        ]:
            with pytest.raises(expected) as error:
                read(case.db, {**ref, **change})
            assert error.value.code == "CORRUPT_ARTIFACT"
    grant = issue_grant(case.db, scopes=[{"wing": "other"}], capabilities=["read"])
    with pytest.raises(AccessDenied):
        outlines.get_outline_set(bind_grant(case.db, grant), receipt["ref"])


def test_channel_current_note_recovers_failed_sync_and_preserves_operator_edits(case, monkeypatch):
    receipt = channels.generate_channel_set(case.db, **channel_args(case))
    grant = issue_grant(case.db, scopes=[{"wing": case.wing}], capabilities=["read", "export"])
    reader = bind_grant(case.db, grant)

    def export():
        return channels.project_channel_set(
            reader,
            receipt["ref"],
            vault_path=case.vault,
            source_root=case.root,
            current_profiles=case.profiles,
        )

    saved = export()
    assert saved["currentness"] == "current"
    current = Path(saved["projection"]["current_note"])
    original = current.read_bytes() + b"\nMy private working note.\n"
    current.write_bytes(original)
    case.profiles[0]["revision"] += 1
    fsync = channels.os.fsync
    calls = []

    def disk_full(fd):
        calls.append(fd)
        # First sync writes the temporary file, the second updates the in-place note.
        if len(calls) == 2:
            raise OSError("synthetic disk full")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(channels.os, "fsync", disk_full)
        failed = export()
    assert failed["projection_status"] == "failed"
    assert "synthetic disk full" in failed["projection_error"]
    assert current.read_bytes() == original
    assert not list(case.vault.rglob(".channels-*"))
    recovered = export()
    assert recovered["projection_status"] == "ready"
    assert current.read_bytes() == original.replace(
        b"currentness: current", b"currentness: historical"
    )
    tampered = current.read_bytes().replace(b"Channel drafts:", b"Published:")
    current.write_bytes(tampered)
    assert export()["projection_status"] == "conflict"
    assert current.read_bytes() == tampered
    revoke_grant(case.db, grant)
    with pytest.raises(AccessDenied):
        export()


def test_outline_vault_preflight_preserves_foreign_notes_and_refuses_bad_roots(case, draft):
    ref = outlines.generate_outline_set(case.db, **draft)["ref"]

    def export(root):
        return outlines.project_outline_set(case.db, ref, vault_path=root, source_root=case.root)

    with case.db.transaction(), pytest.raises(outlines.OutlineError) as error:
        export(case.vault)
    assert error.value.code == "INVALID_INPUT"
    for bad_root in [case.root / "catalog-selection.md", case.vault / "missing"]:
        with pytest.raises(outlines.OutlineError) as error:
            export(bad_root)
        assert error.value.code == "CONFLICT"
    assert not list(case.vault.iterdir())
    saved = export(case.vault)["projection"]
    for relative in [saved["set_path"], saved["outline_paths"][0]]:
        path = case.vault / relative
        previous = path.read_bytes()
        path.write_bytes(b"Operator-owned text")
        with pytest.raises(outlines.OutlineError) as error:
            export(case.vault)
        assert error.value.code == "CONFLICT"
        assert path.read_bytes() == b"Operator-owned text"
        path.write_bytes(previous)
    target = case.vault / saved["set_path"]
    target.unlink()
    target.mkdir()
    with pytest.raises(outlines.OutlineError) as error:
        export(case.vault)
    assert error.value.code == "CONFLICT"
    assert target.is_dir()


def test_outline_export_handles_disk_failure_then_concurrent_creation_without_overwrite(
    case, draft, monkeypatch
):
    ref = outlines.generate_outline_set(case.db, **draft)["ref"]

    def export():
        return outlines.project_outline_set(
            case.db, ref, vault_path=case.vault, source_root=case.root
        )

    def no_sync(fd):
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(channels.os, "fsync", no_sync)
        receipt = export()
    assert receipt["projection_status"] == "failed"
    assert "synthetic disk failure" in receipt["projection_error"]
    assert not [p for p in case.vault.rglob("*") if p.is_file()]
    link = channels.os.link
    written = []

    def competing_writer(source, target):
        target.write_bytes(b"Written by a competing editor")
        written.append(target)
        link(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(channels.os, "link", competing_writer)
        with pytest.raises(outlines.OutlineError) as error:
            export()
    assert error.value.code == "CONFLICT"
    assert len(written) == 1 and written[0].read_bytes() == b"Written by a competing editor"
    assert not list(case.vault.rglob(".channels-*"))
    written[0].unlink()
    retry = export()
    assert retry["ref"] == ref and retry["projection_status"] == "ready"
    assert all((case.vault / path).is_file() for path in retry["projection"]["paths"])


def test_damaged_failure_receipts_are_not_replayed_as_genuine_outcomes(case, draft, monkeypatch):
    adapter = draft["adapter"]
    adapter.changes[0] = b"{}"
    failure = assert_failed_attempt(case, draft, "INVALID_RESPONSE", 1)
    original = case.db.workflow_receipt
    staged = draft["strategy"] == "staged_v2"
    index = "node_index" if staged else "request_index"
    for path, value in [
        ("operation_stage", "published"),
        ("request_id", "crossed"),
        (index, None),
        ("raw_availability", "unavailable"),
        ("exchange_refs.0/request_sha256", "c" * 64),
    ]:
        fork = forged_copy(case, failure, path, value)

        def damaged(key, ref=fork):
            record = original(key)
            if key.endswith(":failure") and record is not None:
                return replace(record, result={"ref": ref})
            return record

        with monkeypatch.context() as patch:
            patch.setattr(case.db, "workflow_receipt", damaged)
            with pytest.raises(outlines.OutlineError) as error:
                outlines.generate_outline_set(case.db, **draft)
        assert error.value.code == "CORRUPT_ARTIFACT", path
    assert adapter.calls == 1


def test_missing_or_contradictory_receipts_cannot_authorize_a_second_provider_call(
    case, draft, monkeypatch
):
    result = outlines.generate_outline_set(case.db, **draft)
    calls = draft["adapter"].calls
    original = case.db.workflow_receipt
    for fault, code in [("incomplete", "INDETERMINATE"), ("contradictory", "CORRUPT_ARTIFACT")]:

        def damaged(key, mode=fault):
            record = original(key)
            if mode == "incomplete" and record and key.endswith((":prepare", ":commit")):
                return replace(record, state=WorkflowState.STARTED, result=None)
            if mode == "contradictory" and key.endswith(":failure"):
                committed = original(key.removesuffix("failure") + "commit")
                if committed:
                    return replace(
                        committed,
                        idempotency_key=key,
                        operation=committed.operation.replace(".commit.", ".failure."),
                    )
            return record

        with monkeypatch.context() as patch:
            patch.setattr(case.db, "workflow_receipt", damaged)
            with pytest.raises(outlines.OutlineError) as error:
                outlines.generate_outline_set(case.db, **draft)
        assert error.value.code == code
    assert outlines.generate_outline_set(case.db, **draft)["ref"] == result["ref"]
    assert draft["adapter"].calls == calls


def test_channel_replay_requires_the_matching_preparation_and_unique_terminal_receipt(
    case, monkeypatch
):
    args = channel_args(case)
    first = channels.generate_channel_set(case.db, **args)
    second = channels.generate_channel_set(
        case.db, **{**channel_args(case), "idempotency_key": "other"}
    )
    original = case.db.workflow_receipt
    for fault, code in [
        ("swapped", "CORRUPT_ARTIFACT"),
        ("contradictory", "CORRUPT_ARTIFACT"),
        ("missing", "INDETERMINATE"),
        ("stale origin", "CONFLICT"),
    ]:

        def damaged(key, mode=fault):
            record = original(key)
            if mode == "swapped" and key.endswith(":commit"):
                return replace(record, result={"ref": second["ref"]})
            if mode == "contradictory" and key.endswith(":failure"):
                committed = original(key.removesuffix("failure") + "commit")
                return replace(committed, idempotency_key=key, operation="i03.failure.v1")
            if key.endswith(":prepare"):
                if mode == "missing":
                    return None
                if mode == "stale origin":
                    return replace(
                        record, result={**record.result, "origin_ref": second["origin_ref"]}
                    )
            return record

        with monkeypatch.context() as patch:
            patch.setattr(case.db, "workflow_receipt", damaged)
            with pytest.raises(channels.ChannelError) as error:
                channels.generate_channel_set(case.db, **args)
        assert error.value.code == code
    assert channels.generate_channel_set(case.db, **args)["ref"] == first["ref"]
    assert args["adapter"].calls == 1
