"""Run the full LongMemEval retrieval benchmark through Cairntir's public store API.

Each question gets a fresh, isolated store. Every haystack session becomes one
drawer holding all of its turns as ``role: content`` lines, the question is the
query, and ``DrawerStore.search`` ranks with its default settings. A question is
a hit at k when an evidence session (``answer_session_ids``) appears in the top
k. Abstention questions (ids ending in ``_abs``) have no evidence session and
are skipped, as in the LongMemEval paper's retrieval evaluation.

The script imports only ``cairntir`` and the standard library, so it runs
against a published wheel installed from PyPI as well as a source checkout.

Run (one line):

    python scripts/longmemeval_bench.py --dataset longmemeval_s_cleaned.json
        --home <empty folder> --out <results folder>

Results are appended to ``<out>/results.jsonl`` one question per line, so an
interrupted run continues where it stopped. ``<out>/summary.json`` is rewritten
at the end. ``--summarize <results.jsonl>`` recomputes the numbers from the
per-question file alone. Verify full receipts with --verify <out> --dataset
<dataset>, optionally --against <another out>. This checks retrieval arithmetic,
not external custody or reader/judge QA.

To run a separate distribution replay, first use --export-calibration <new.json>
--store <owner snapshot> --wing <project>. Pass that artifact as --calibration
<new.json> with a fresh --out. The profile only contains aggregates from
unique scored settlements. It is sampled deterministically by session text,
independent of answers and identifiers. This measures sensitivity to real
masses, not learned relevance for individual benchmark sessions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RANKS = (5, 10)
SEARCH_LIMIT = max(RANKS)


def sha256_file(path: Path) -> str:
    """Return the SHA-256 of ``path`` as lowercase hex."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def session_text(turns: Sequence[dict[str, Any]]) -> str:
    """Render one haystack session as the verbatim drawer content."""
    return "\n".join(f"{turn['role']}: {turn['content']}" for turn in turns)


def is_abstention(question: dict[str, Any]) -> bool:
    """Return whether LongMemEval marks this question as an abstention case."""
    return str(question["question_id"]).endswith("_abs")


def score_ranking(ranked: Sequence[str], evidence: Sequence[str]) -> dict[str, bool]:
    """Session-level hits for one question: any/all evidence in the top k."""
    wanted = set(evidence)
    scores: dict[str, bool] = {}
    for k in RANKS:
        top = set(ranked[:k])
        scores[f"any@{k}"] = bool(wanted & top)
        scores[f"all@{k}"] = wanted <= top
    return scores


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-question rows into recall figures and counts."""
    evaluated = [row for row in rows if not row["skipped"]]
    summary: dict[str, Any] = {
        "questions_total": len(rows),
        "questions_evaluated": len(evaluated),
        "questions_skipped": len(rows) - len(evaluated),
        "skip_reasons": sorted({str(row["skip_reason"]) for row in rows if row["skipped"]}),
        "embedding_seconds_sum": round(sum(float(row["seconds"]) for row in rows), 3),
    }
    for k in RANKS:
        for kind in ("any", "all"):
            key = f"{kind}@{k}"
            hits = sum(1 for row in evaluated if row["scores"][key])
            summary[f"recall_{kind}_at_{k}"] = (
                round(hits / len(evaluated), 6) if evaluated else None
            )
            summary[f"hits_{kind}_at_{k}"] = hits
    by_type: dict[str, dict[str, int]] = {}
    for row in evaluated:
        bucket = by_type.setdefault(str(row["question_type"]), {"n": 0, "any@5": 0})
        bucket["n"] += 1
        bucket["any@5"] += int(bool(row["scores"]["any@5"]))
    summary["recall_any_at_5_by_type"] = {
        name: {"n": b["n"], "recall": round(b["any@5"] / b["n"], 6)}
        for name, b in sorted(by_type.items())
    }
    return summary


def read_rows(path: Path) -> list[dict[str, Any]]:
    """Read the per-question JSON-lines file."""
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _embedder(kind: str) -> Any:
    from cairntir.memory.embeddings import HashEmbeddingProvider, production_embedding_provider

    if kind == "hash":
        return HashEmbeddingProvider()
    return production_embedding_provider()


def _identity(embedder: Any) -> dict[str, Any]:
    import cairntir
    from cairntir.memory.embeddings import embedding_space_id

    identity: dict[str, Any] = {
        "cairntir_version": cairntir.__version__,
        "cairntir_location": str(Path(cairntir.__file__).resolve().parent),
        "embedding_space_id": embedding_space_id(embedder),
        "embedder_class": type(embedder).__name__,
        "model": getattr(embedder, "_model_name", None),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
    }
    manifest = getattr(embedder, "artifact_manifest", None)
    if callable(manifest):
        identity["model_artifacts"] = manifest()
    return identity


def run_question(
    question: dict[str, Any],
    embedder: Any,
    scratch: Path,
    *,
    distribution: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Build one fresh store for ``question``, search it, and score the ranking."""
    from cairntir.memory.store import DrawerStore
    from cairntir.memory.taxonomy import Drawer

    base = {
        "question_id": question["question_id"],
        "question_type": question["question_type"],
        "evidence": list(question["answer_session_ids"]),
        "sessions": len(question["haystack_sessions"]),
    }
    if is_abstention(question):
        return {**base, "skipped": True, "skip_reason": "abstention", "seconds": 0.0}
    scratch.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    session_by_drawer: dict[int, str] = {}
    with (
        tempfile.TemporaryDirectory(dir=scratch.parent, prefix="longmemeval-") as temp,
        DrawerStore(Path(temp) / "question.db", embedder) as store,
    ):
        for session_id, turns in zip(
            question["haystack_session_ids"], question["haystack_sessions"], strict=True
        ):
            content = session_text(turns)
            stored = store.add(
                Drawer(
                    wing="longmemeval",
                    room="haystack",
                    content=content,
                    belief_mass=_sample_mass(content, distribution),
                )
            )
            if stored.id is None:
                raise RuntimeError(f"store returned no id for session {session_id}")
            session_by_drawer[stored.id] = str(session_id)
        search_started = time.perf_counter()
        results = store.search(question["question"], wing="longmemeval", limit=SEARCH_LIMIT)
        search_seconds = time.perf_counter() - search_started
    seconds = time.perf_counter() - started
    ranked = [session_by_drawer[int(drawer.id)] for drawer, _ in results if drawer.id is not None]
    return {
        **base,
        "skipped": False,
        "skip_reason": None,
        "ranked": ranked,
        "scores": score_ranking(ranked, base["evidence"]),
        "seconds": round(seconds, 3),
        "search_seconds": round(search_seconds, 6),
    }


_S_HASH = "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442"
_M_HASH = "9d79e5524794a2e6900a3aa9cb7d9152c5a3e8319c9a87c25494ba1eacee495f"
_S_SPACE = (
    "fastembed/text-embedding-v2/sha256="
    "ec062705e326bcb995eb8eb7b4ab5f3e128482809c05a58d595081ef0e9a5372"
)
_PROFILE = "cairntir.longmemeval.mass-distribution.v1"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _distribution(profile: dict[str, Any]) -> list[list[float]]:
    _require(
        set(profile) == {"schema", "source_sha256", "space", "held", "failed", "distribution"}
        and profile["schema"] == _PROFILE
        and re.fullmatch("[0-9a-f]{64}", profile["source_sha256"]) is not None
        and isinstance(profile["space"], str)
        and all(type(profile[k]) is int and profile[k] >= 0 for k in ("held", "failed")),
        "invalid calibration provenance",
    )
    rows = profile["distribution"]
    total = 0
    previous = -1.0
    for mass, count in rows:
        _require(
            type(mass) in (int, float)
            and math.isfinite(mass)
            and mass >= 0
            and mass > previous
            and type(count) is int
            and count > 0,
            "invalid calibration distribution",
        )
        total += count
        previous = mass
    _require(
        len(rows) >= 2 and total == profile["held"] + profile["failed"],
        "calibration requires distinct observed masses and matching settlement counts",
    )
    return rows


def export_calibration(source: Path, wing: str, target: Path | None) -> None:
    """Export aggregate masses for trusted, uniquely settled predictions on an owner snapshot."""
    from cairntir.access import startup_token
    from cairntir.decision_currentness import currentness_index
    from cairntir.errors import EmbeddingSpaceError
    from cairntir.handoff import is_open_prediction
    from cairntir.memory.embeddings import embedding_space_id
    from cairntir.memory.store import DrawerStore

    _require(startup_token() is None, "calibration export requires the snapshot owner")
    _require(wing != "longmemeval", "benchmark memories cannot supply calibration")
    provider = _embedder("hash")
    try:
        store = DrawerStore(source, provider, read_only=True)
    except EmbeddingSpaceError:
        provider = _embedder("production")
        store = DrawerStore(source, provider, read_only=True)
    counts: Counter[float] = Counter()
    outcomes: Counter[str] = Counter()
    with store:
        index = currentness_index(store, wing=wing)
        for drawer in store.list_by(wing=wing, limit=None):
            if is_open_prediction(drawer):
                state = index.fields(drawer).get("prediction_state")
                if state in ("held", "failed"):
                    counts[drawer.belief_mass] += 1
                    outcomes[state] += 1
    profile = {
        "schema": _PROFILE,
        "space": embedding_space_id(provider),
        "source_sha256": sha256_file(source),
        "held": outcomes["held"],
        "failed": outcomes["failed"],
        "distribution": sorted(counts.items()),
    }
    if target is None:
        print(json.dumps({key: profile[key] for key in ("held", "failed", "distribution")}))
        return
    _distribution(profile)
    with target.open("x", encoding="utf-8") as handle:
        json.dump(profile, handle, sort_keys=True)


def _sample_mass(content: str, distribution: list[list[float]] | None) -> float:
    """Replay a measured distribution blindly. Never inspect query, answers or session IDs."""
    if distribution is None:
        return 1.0
    digest = hashlib.sha256(content.encode("utf-8")).digest()
    slot = int.from_bytes(digest) % sum(count for _, count in distribution)
    for mass, count in distribution:
        if slot < count:
            return mass
        slot -= count
    raise ValueError("empty mass distribution")


def _questions(dataset: Path, limit: int | None) -> Iterator[dict[str, Any]]:
    """Decode one question at a time, including on the 2.7 GB M split."""
    decoder = json.JSONDecoder()
    with dataset.open(encoding="utf-8") as stream:
        pending = ""
        eof = False

        def refill() -> str:
            nonlocal eof
            chunk = stream.read(max(len(pending), 1 << 16))
            eof = not chunk
            return chunk

        def skip_space() -> None:
            nonlocal pending
            pending = pending.lstrip()
            while not pending and not eof:
                pending = refill().lstrip()

        skip_space()
        _require(pending.startswith("["), "dataset must be a JSON array")
        pending = pending[1:]
        skip_space()
        count = 0
        while not pending.startswith("]"):
            if count:
                _require(pending.startswith(","), "missing question separator")
                pending = pending[1:]
                skip_space()
            _require(pending.startswith("{"), "missing question")
            while True:
                try:
                    question, end = decoder.raw_decode(pending)
                    break
                except json.JSONDecodeError:
                    if eof:
                        raise
                    pending += refill()
            pending = pending[end:]
            yield question
            count += 1
            if limit is not None and count >= limit:
                return
            skip_space()
        pending = pending[1:]
        skip_space()
        _require(not pending, "trailing JSON after dataset")


def _check_row(question: dict[str, Any], row: dict[str, Any]) -> None:
    key = question["question_id"]
    abstain = is_abstention(question)
    allowed = question["haystack_session_ids"]
    gold = question["answer_session_ids"]
    _require(
        row["question_id"] == key
        and row["question_type"] == question["question_type"]
        and row["skipped"] is abstain
        and row["skip_reason"] == ("abstention" if abstain else None)
        and row["sessions"] == len(allowed) == len(question["haystack_sessions"])
        and row["evidence"] == gold,
        f"question identity, evidence or denominator mismatch at {key}",
    )
    for field in ("seconds", "search_seconds"):
        elapsed = row.get(field, 0) if field == "search_seconds" else row[field]
        _require(
            type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= 0,
            f"invalid timing at {key}",
        )
    if abstain:
        _require("ranked" not in row and "scores" not in row, f"abstention scored at {key}")
        return
    ranked = row["ranked"]
    _require(
        isinstance(ranked, list)
        and len(ranked) == min(SEARCH_LIMIT, len(allowed))
        # Some official questions repeat a session id. Preserve its actual multiplicity.
        and Counter(ranked) <= Counter(allowed)
        and bool(gold)
        and set(gold) <= set(allowed),
        f"invalid ranking at {key}",
    )
    expected = score_ranking(ranked, gold)
    _require(
        row["scores"] == expected and all(type(x) is bool for x in row["scores"].values()),
        f"incorrect scores at {key}",
    )


def _latencies(rows: list[dict[str, Any]]) -> dict[str, float]:
    samples = sorted(row["search_seconds"] for row in rows if not row["skipped"])
    if not samples:
        return {}
    return {
        f"search_seconds_p{p}": samples[math.ceil(len(samples) * p / 100) - 1] for p in (50, 95)
    }


def _checked_run(out: Path, dataset: Path, digest: str) -> dict[str, Any]:
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    _require(
        summary["dataset_sha256"] == digest and summary["limit"] is None,
        "partial run or wrong dataset",
    )
    _require(
        summary["search"] == {"limit": SEARCH_LIMIT, "ranking": "DrawerStore.search defaults"}
        and summary["embedder"] in ("production", "hash")
        and all(
            summary[k]
            for k in (
                "cairntir_version",
                "embedder_class",
                "embedding_space_id",
                "python",
                "platform",
                "command",
            )
        ),
        "missing or incompatible run settings",
    )
    path = out / "results.jsonl"
    rows = read_rows(path)
    expected = summarize(rows)
    _require(
        rows and len(rows) == len({r["question_id"] for r in rows}), "missing or duplicate rows"
    )
    if digest in {_S_HASH, _M_HASH}:
        _require(len(rows) == 500 and expected["questions_evaluated"] == 470, "wrong denominator")
    if "results_sha256" in summary:
        _require(summary["results_sha256"] == sha256_file(path), "results checksum mismatch")
        config = json.loads((out / "configuration.json").read_text(encoding="utf-8"))
        _require(
            all(
                k in config
                for k in (
                    "script_sha256",
                    "dataset_sha256",
                    "embedder",
                    "cairntir_version",
                    "embedding_space_id",
                    "calibration_sha256",
                    "belief_method",
                    "search",
                )
            )
            and all(summary[k] == v for k, v in config.items()),
            "configuration mismatch",
        )
        if config["calibration_sha256"]:
            _require(
                sha256_file(out / "calibration.json") == config["calibration_sha256"],
                "calibration checksum mismatch",
            )
        expected.update(_latencies(rows))
    else:
        _require(
            "calibration_sha256" not in summary
            and "script_sha256" not in summary
            and not (out / "configuration.json").exists(),
            "missing configuration binding",
        )
    _require(all(summary[k] == v for k, v in expected.items()), "summary does not match results")
    for question, row in zip(_questions(dataset, None), rows, strict=True):
        _check_row(question, row)
    return {**summary, **expected}


def verify(out: Path, dataset: Path, against: Path | None = None) -> dict[str, Any]:
    """Check recorded rankings and metrics. Numerical agreement cannot certify custody."""
    digest = sha256_file(dataset)
    run = _checked_run(out, dataset, digest)
    historical = (
        digest == _S_HASH
        and run["cairntir_version"] == "1.13.0"
        and run["embedder"] == "production"
        and run["embedding_space_id"] == _S_SPACE
        and not run.get("calibration_sha256")
    )
    within = abs(run["hits_any_at_5"] - 453) <= 5 if historical else None
    _require(within is not False, "outside the predeclared historical tolerance")
    report = {
        "status": "verified",
        "independent_custody": "unverified",
        "historical_tolerance": within,
        "qa": "unmeasured",
        "split": {_S_HASH: "S", _M_HASH: "M"}.get(digest, "other"),
        "dataset_sha256": digest,
        "results_sha256": sha256_file(out / "results.jsonl"),
        **{
            k: v
            for k, v in run.items()
            if k.startswith(("questions_", "hits_", "recall_", "search_seconds_p"))
        },
    }
    if against is not None:
        reference = _checked_run(against, dataset, digest)
        _require(
            sha256_file(against / "results.jsonl") != report["results_sha256"],
            "identical results cannot show a separate run",
        )
        keys = (
            "cairntir_version",
            "embedding_space_id",
            "model",
            "embedder",
            "embedder_class",
            "model_artifacts",
            "search",
            "drawer_unit",
            "calibration_sha256",
            "script_sha256",
        )
        _require(
            all(run.get(k) == reference.get(k) for k in keys), "incompatible run configuration"
        )
        difference = run["hits_any_at_5"] - reference["hits_any_at_5"]
        _require(abs(difference) <= (5 if historical else 0), "run disagreement")
        report["hits_any_at_5_difference"] = difference
    return report


def run(args: argparse.Namespace, command: str) -> dict[str, Any]:
    """Run (or continue) the benchmark and write the summary."""
    home: Path = args.home.resolve()
    if (home / "cairntir.db").exists():
        raise SystemExit(f"--home already holds a memory database: {home}")
    home.mkdir(parents=True, exist_ok=True)
    os.environ["CAIRNTIR_HOME"] = str(home)
    out: Path = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    previous = read_rows(results_path)
    dataset_sha256 = sha256_file(args.dataset)
    embedder = _embedder(args.embedder)
    identity = _identity(embedder)
    calibration = args.calibration
    distribution = None
    profile_bytes = calibration.read_bytes() if calibration else None
    if profile_bytes is not None:
        profile = json.loads(profile_bytes)
        distribution = _distribution(profile)
        _require(
            profile["space"] == identity["embedding_space_id"],
            "calibration embedding space mismatch",
        )
    config = {
        "dataset_sha256": dataset_sha256,
        "script_sha256": sha256_file(Path(__file__)),
        "embedder": args.embedder,
        "calibration_sha256": hashlib.sha256(profile_bytes).hexdigest() if profile_bytes else None,
        "belief_method": "content-sha256-empirical-sampling-v1" if calibration else "default",
        "search": {"limit": SEARCH_LIMIT, "ranking": "DrawerStore.search defaults"},
        **identity,
    }
    manifest = out / "configuration.json"
    if manifest.exists():
        _require(
            json.loads(manifest.read_text(encoding="utf-8")) == config,
            "incompatible configuration for resume",
        )
    else:
        _require(
            not previous and not (out / "summary.json").exists(),
            "unbound prior results; use fresh output",
        )
        if profile_bytes is not None:
            with (out / "calibration.json").open("xb") as handle:
                handle.write(profile_bytes)
        with manifest.open("x", encoding="utf-8") as handle:
            json.dump(config, handle, sort_keys=True)
    started_at = datetime.now(UTC).isoformat()
    started = time.perf_counter()
    count = 0
    seen = set()
    with results_path.open("a", encoding="utf-8") as sink:
        for question in _questions(args.dataset, args.limit):
            count += 1
            key = question["question_id"]
            _require(key not in seen, "duplicate dataset question")
            seen.add(key)
            if count <= len(previous):
                _check_row(question, previous[count - 1])
                continue
            row = run_question(question, embedder, home / "scratch", distribution=distribution)
            _check_row(question, row)
            sink.write(json.dumps(row, sort_keys=True) + "\n")
            sink.flush()
            if not row["skipped"]:
                print(
                    f"[{count}] {row['question_id']} any@5={row['scores']['any@5']} "
                    f"{row['seconds']}s",
                    flush=True,
                )
    rows = read_rows(results_path)
    _require(
        len(rows) == count and count > 0, "results exceed requested question range or empty dataset"
    )
    summary = {
        "command": command,
        "dataset": str(args.dataset.resolve()),
        "results_sha256": sha256_file(results_path),
        "limit": args.limit,
        "drawer_unit": "one drawer per haystack session, turns as 'role: content' lines",
        "this_invocation_started_at": started_at,
        "this_invocation_wall_seconds": round(time.perf_counter() - started, 3),
        **config,
        **_latencies(rows),
        **summarize(rows),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--dataset", type=Path, help="LongMemEval JSON file")
    parser.add_argument("--home", type=Path, help="empty folder used as CAIRNTIR_HOME")
    parser.add_argument("--out", type=Path, help="folder for results.jsonl and summary.json")
    parser.add_argument("--limit", type=int, default=None, help="only the first N questions")
    parser.add_argument("--embedder", choices=("production", "hash"), default="production")
    parser.add_argument("--summarize", type=Path, help="recompute numbers from results.jsonl")
    parser.add_argument("--calibration", type=Path, help="measured mass profile for blind sampling")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export-calibration", type=Path, help="new aggregate profile file")
    mode.add_argument(
        "--inspect-calibration", action="store_true", help="only print outcome and mass counts"
    )
    parser.add_argument(
        "--store", type=Path, help="explicit owner snapshot for calibration export only"
    )
    parser.add_argument("--wing", help="source project with genuine settled predictions")
    parser.add_argument(
        "--verify", type=Path, help="check a complete output directory against its dataset"
    )
    parser.add_argument("--against", type=Path, help="second result directory for comparison")
    args = parser.parse_args(argv)
    if args.verify:
        if not args.dataset:
            parser.error("--verify requires --dataset")
        try:
            report = verify(args.verify, args.dataset, args.against)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as exc:
            print(
                json.dumps(
                    {"status": "rejected", "independent_custody": "unverified", "reason": str(exc)}
                )
            )
            return 1
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.against:
        parser.error("--against requires --verify")
    if args.export_calibration or args.inspect_calibration:
        if not args.store or not args.wing or args.dataset:
            parser.error("calibration inspection needs --store and --wing, without evaluation data")
        export_calibration(args.store, args.wing, args.export_calibration)
        return 0
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.summarize is not None:
        print(json.dumps(summarize(read_rows(args.summarize)), indent=2))
        return 0
    if args.dataset is None or args.home is None or args.out is None:
        parser.error("--dataset, --home and --out are required unless --summarize is given")
    command = " ".join([Path(sys.executable).name, *sys.argv])
    summary = run(args, command)
    print(json.dumps({k: v for k, v in summary.items() if k != "model_artifacts"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
