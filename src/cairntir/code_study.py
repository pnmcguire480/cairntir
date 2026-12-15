"""Local code lessons anchored in study exports and explicit Python source files."""

from __future__ import annotations

import ast
import html
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from string import Template
from typing import Any

from cairntir.codeglass import (
    CODEGLASS_ROOM,
    TeachBackResponse,
    record_teachback,
    record_walkthrough,
)
from cairntir.durability import WorkflowState
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.study import (
    StudyExportError,
    _bytes,
    _canonical,
    _digest,
    _json,
    _safe,
    check_live_selection,
    read_study_sources,
)

_KIND = "cairntir.study-response.v1"
_MAX_AUDIO = 8 * 1024 * 1024
_SPEAK = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  $s.SetOutputToWaveFile($env:CAIRNTIR_STUDY_WAVE)
  $s.Speak([IO.File]::ReadAllText($env:CAIRNTIR_STUDY_SCRIPT))
} finally { $s.Dispose() }
"""


def _speech(folder: Path, script: str) -> None:
    """Use local TTS only. No code, paths or learner input enter a shell expression."""
    audio = folder / "overview.wav"
    transcript = folder / "overview.txt"
    transcript.write_bytes(script.encode())
    env = os.environ.copy()
    if sys.platform == "win32" and os.environ.get("SYSTEMROOT"):
        shell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        env.update(CAIRNTIR_STUDY_WAVE=str(audio), CAIRNTIR_STUDY_SCRIPT=str(transcript))
        args = [str(shell), "-NoProfile", "-NonInteractive", "-Command", _SPEAK]
    elif engine := shutil.which("espeak-ng") or shutil.which("espeak"):
        args = [engine, "-w", str(audio), "-f", str(transcript)]
    elif sys.platform == "darwin" and (engine := shutil.which("say")):
        args = [
            engine,
            "-f",
            str(transcript),
            "-o",
            str(audio),
            "--file-format=WAVE",
            "--data-format=LEI16@22050",
        ]
    else:
        raise ValueError(
            "local speech unavailable. Install espeak-ng or use a supported system voice"
        )
    try:
        subprocess.run(args, env=env, check=True, capture_output=True, timeout=45)  # noqa: S603
        with wave.open(str(audio), "rb") as stream:
            duration = stream.getnframes() / max(1, stream.getframerate())
            if not 1 < duration <= 60 or len(set(stream.readframes(stream.getnframes()))) <= 8:
                raise ValueError("speech must be audible and between one and sixty seconds")
    except (subprocess.SubprocessError, OSError, wave.Error, EOFError) as exc:
        raise ValueError(f"local speech generation failed ({type(exc).__name__})") from exc


def _module(path: Path) -> tuple[ast.Module, str]:
    if path.suffix != ".py":
        raise ValueError("choose Python source files")
    raw = _bytes(path, 2 * 1024 * 1024)
    try:
        return ast.parse(raw, filename=path.name), _digest(raw)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("unable to parse selected Python source") from exc


def _receiver(client: ast.Module, call: ast.Call) -> str:
    for parent in ast.walk(client):
        if isinstance(parent, ast.Assign) and parent.value is call:
            target = ast.unparse(parent.targets[0])
            return f" The caller assigns the result to {target}."
        if (
            isinstance(parent, ast.withitem)
            and parent.context_expr is call
            and parent.optional_vars
        ):
            target = ast.unparse(parent.optional_vars)
            return f" The caller binds the context manager's value to {target}."
    return ""


def _flow(caller: Path, callee: Path, symbol: str) -> dict[str, Any]:
    """Describe one conservative static edge without importing or running either project."""
    if caller.parent == callee.parent or not symbol.isidentifier():
        raise ValueError("select a named function across separate source directories")
    client, caller_sha = _module(caller)
    library, callee_sha = _module(callee)
    parts = callee.with_suffix("").parts
    if callee.stem == "__init__":
        parts = parts[:-1]
    imports = [
        node
        for node in client.body
        if isinstance(node, ast.ImportFrom)
        and not node.level
        and node.module
        and any(a.name == symbol and a.asname is None for a in node.names)
    ]
    if len(imports) != 1 or not imports[0].module:
        raise ValueError("expected one absolute from-import of the named function")
    module = imports[0].module
    suffix = tuple(module.split("."))
    if parts[-len(suffix) :] != suffix:
        raise ValueError("the imported module does not match the selected callee")
    defs = [
        n
        for n in library.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == symbol
    ]
    calls = [
        n
        for n in ast.walk(client)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == symbol
    ]
    if len(calls) != 1 or len(defs) != 1 or calls[0].lineno <= imports[0].lineno:
        raise ValueError("expected one direct call and one matching top-level definition")
    for node in (*ast.walk(client), *ast.walk(library)):
        if node is defs[0] or (
            isinstance(node, ast.alias)
            and node in imports[0].names
            and node.name == symbol
            and node.asname is None
        ):
            continue
        if (
            (
                isinstance(node, ast.Name)
                and node.id == symbol
                and not isinstance(node.ctx, ast.Load)
            )
            or (isinstance(node, ast.arg) and node.arg == symbol)
            or (
                isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar)
                and node.name == symbol
            )
            or (isinstance(node, ast.MatchMapping) and node.rest == symbol)
            or (
                isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                and node.name == symbol
            )
            or (
                isinstance(node, ast.alias)
                and (node.name == "*" or node.asname == symbol or node.name.split(".")[0] == symbol)
            )
        ):
            raise ValueError("name may be shadowed. Select an unambiguous call")
    call, fn = calls[0], defs[0]
    parents = {child: node for node in ast.walk(library) for child in ast.iter_child_nodes(node)}
    returns: list[ast.Return | ast.Yield | ast.YieldFrom] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Return | ast.Yield | ast.YieldFrom) and node.value is not None:
            owner: ast.AST = parents[node]
            while not isinstance(owner, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                owner = parents[owner]
            if owner is fn:
                returns.append(node)
    if not returns:
        raise ValueError("selected definition has no explicit returned or yielded value")
    result = min(returns, key=lambda n: n.lineno)
    expression = ast.unparse(result)
    incoming = ast.unparse(call)
    parameters = ast.unparse(fn.args)
    if max(len(v) for v in (incoming, expression, parameters)) > 450:
        raise ValueError("choose a smaller call or return expression")
    target = f"{callee.parent.name}/{callee.name}"
    origin = f"{caller.parent.name}/{caller.name}"
    explanation = (
        f"{origin} line {call.lineno} calls {incoming}. The import on line {imports[0].lineno} "
        f"points to {module}. In {target} line {fn.lineno}, "
        f"{symbol} takes {parameters or 'no arguments'}. "
        f"Trace the path to line {result.lineno}: {expression}." + _receiver(client, call)
    )
    return {
        "symbol": symbol,
        "module": module,
        "caller": str(caller),
        "callee": str(callee),
        "caller_sha256": caller_sha,
        "callee_sha256": callee_sha,
        "explanation": explanation,
        "call": incoming,
        "result": expression,
        "questions": [
            f"Predict what {incoming} returns or yields at {origin} line {call.lineno}.",
            f"Explain how the input reaches {symbol} in {target}. What receives the result "
            "in the caller, and what could prevent that handoff?",
        ],
    }


def _lesson(sources: Path, caller: Path, callee: Path, symbol: str) -> dict[str, Any]:
    snapshot = read_study_sources(sources)
    manifest = snapshot["manifest"]
    projects = next(s for s in manifest["sources"] if s["category"] == "projects")
    if not projects["selected"]:
        raise ValueError("select project evidence before building a code lesson")
    flow = _flow(caller, callee, symbol)
    return {
        "schema": "cairntir.code-study.v1",
        "sources": str(sources),
        "generation": _digest(_canonical(manifest)),
        "manifest": manifest,
        **flow,
    }


def _narration(lesson: dict[str, Any]) -> str:
    return (
        f"Follow {lesson['symbol'].replace('_', ' ')} across two Python modules. "
        "Before reading the implementation, pause and predict what the caller receives. "
        f"{lesson['explanation'].replace('_', ' ')} "
        "This is one path through the source. Check the surrounding conditions. "
        "Explain the path back to the caller in your own words."
    )


def _page(quiz: dict[str, Any], version: str) -> str:
    template = Template(Path(__file__).with_name("lesson.html").read_text(encoding="utf-8"))
    return template.substitute(
        symbol=html.escape(quiz["symbol"]),
        prediction=html.escape(quiz["questions"][0]),
        teach_back=html.escape(quiz["questions"][1]),
        trace=html.escape(quiz["explanation"]),
        generation=quiz["generation"],
        version=version,
    )


def build_study(
    *, sources: Path, caller: Path, callee: Path, symbol: str, output: Path
) -> dict[str, Any]:
    """Publish one immutable local lesson folder with a quiz and a spoken overview."""
    output = output.absolute()
    _safe(output, missing=True)
    if output.exists():
        raise ValueError("use a fresh lesson directory to retain previous versions")
    quiz = _lesson(sources.absolute(), caller.absolute(), callee.absolute(), symbol)
    raw = _canonical(quiz)
    if len(raw) > 65536:
        raise ValueError("lesson exceeds 64 KiB, select fewer source records")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "lesson"
        stage.mkdir()
        (stage / "quiz.json").write_bytes(raw)
        _speech(stage, _narration(quiz))
        receipt = {
            name: _digest(_bytes(stage / name, _MAX_AUDIO))
            for name in ("quiz.json", "overview.wav", "overview.txt")
        }
        version = _digest(_canonical(receipt))
        (stage / "index.html").write_text(_page(quiz, version), encoding="utf-8")
        (stage / "receipt.json").write_bytes(_canonical(receipt))
        stage.rename(output)
    return {
        "status": "awaiting_response",
        "page": str(output / "index.html"),
        "quiz": str(output / "quiz.json"),
        "audio": str(output / "overview.wav"),
        "questions": quiz["questions"],
        "explanation": quiz["explanation"],
        "generation": quiz["generation"],
        "lesson_sha256": version,
    }


def _verified(output: Path) -> tuple[dict[str, Any], str]:
    try:
        receipt = _json(output / "receipt.json")
        actual = {
            name: _digest(_bytes(output / name, _MAX_AUDIO))
            for name in ("quiz.json", "overview.wav", "overview.txt")
        }
        if actual != receipt:
            raise ValueError("study artifacts have changed")
        quiz = _json(output / "quiz.json")
        inputs = [quiz[k] for k in ("sources", "caller", "callee", "symbol")]
        if any(not isinstance(value, str) or not value for value in inputs):
            raise ValueError("malformed study request")
        expected = _lesson(Path(inputs[0]), Path(inputs[1]), Path(inputs[2]), inputs[3])
        if (
            quiz != expected
            or actual["overview.txt"] != _digest(_narration(expected).encode())
            or actual["quiz.json"] != _digest(_canonical(expected))
        ):
            raise ValueError("study sources or code have changed. Build a new lesson")
        return expected, _digest(_canonical(receipt))
    except (KeyError, TypeError, OSError, StudyExportError) as exc:
        raise ValueError(f"unavailable study evidence: {exc}") from exc


def _committed(store: DrawerStore, drawer: Drawer) -> bool:
    # Ordinary memory can contain copied metadata. Only the workflow receipt
    # binds the exact returned drawer to a particular assessment and learner.
    key = drawer.metadata.get("response_sha256")
    if not isinstance(key, str) or len(key) != 64:
        return False
    receipt = store.workflow_receipt(f"{_KIND}:{key}")
    return bool(
        receipt
        and receipt.operation == _KIND
        and receipt.state is WorkflowState.COMMITTED
        and receipt.result
        and receipt.result.get("drawer_id") == drawer.id
        and receipt.result.get("walkthrough_id") == drawer.metadata.get("walkthrough_id")
        and receipt.result.get("assessment_id") == drawer.metadata.get("assessment_id")
        and receipt.result.get("lesson_sha256") == drawer.metadata.get("lesson_sha256")
        and drawer.metadata.get("answer_sha256") == _digest(drawer.content.encode())
    )


def record_response(
    store: DrawerStore,
    *,
    output: Path,
    learner: str,
    prediction: str,
    teach_back: str,
    error: str = "",
    scores: list[float] | None = None,
    phase: str = "immediate",
    lesson_sha256: str | None = None,
) -> dict[str, Any]:
    """Return attributed answers. Only explicit reviewer scores reach CodeGlass."""
    for text, limit in ((learner, 256), (prediction, 8192), (teach_back, 8192)):
        if not isinstance(text, str) or not text.strip() or len(text.encode()) > limit:
            raise ValueError("learner, prediction and teach-back must be nonblank and bounded")
    if not isinstance(error, str) or len(error.encode()) > 8192:
        raise ValueError("invalid error observation")
    if phase not in {"immediate", "delayed"} or (phase == "delayed" and scores is None):
        raise ValueError("a delayed assessment requires a reviewed score pair")
    if scores is not None and (
        not isinstance(scores, list)
        or len(scores) != 2
        or any(type(score) not in (float, int) or not 0 <= score <= 1 for score in scores)
    ):
        raise ValueError("supply two reviewed scores between zero and one")
    quiz, version = _verified(output.absolute())
    if lesson_sha256 is not None and version != lesson_sha256:
        raise ValueError("answers belong to a different lesson")
    manifest = quiz["manifest"]
    wing = manifest["wing"]
    answer = {
        "learner": learner,
        "prediction": prediction,
        "teach_back": teach_back,
        "error": error,
        "lesson_sha256": version,
        "phase": phase,
    }
    request = {**answer, "scores": scores, "wing": wing}
    key = _digest(_canonical(request))

    def record() -> dict[str, Any]:
        history = [
            d
            for d in store.list_by(wing=wing, room=CODEGLASS_ROOM, limit=None)
            if d.metadata.get("kind") == _KIND
            and d.metadata.get("learner") == learner
            and _committed(store, d)
        ]
        attempts = [d for d in history if d.metadata.get("lesson_sha256") == version]
        matches = {
            d.metadata["answer_sha256"]
            for d in history
            if error.strip()
            and d.metadata.get("error") == error
            and d.metadata.get("symbol") == quiz["symbol"]
            and d.metadata.get("module") == quiz["module"]
            and "answer_sha256" in d.metadata
        }
        recurrence = len(matches - {_digest(_canonical(answer))})
        assessed = [d for d in attempts if d.metadata.get("assessment_id")]
        if phase == "delayed" and not any(d.metadata.get("phase") == "immediate" for d in assessed):
            raise ValueError("a delayed response needs this learner's reviewed immediate response")
        if attempts:
            walkthrough_id = int(attempts[0].metadata["walkthrough_id"])
            walk = store.get(walkthrough_id)
            if (
                not walk
                or walk.wing != wing
                or walk.metadata.get("kind") != "codeglass.walkthrough"
            ):
                raise ValueError("prior walkthrough unavailable")
        else:
            citation = f"[source:{quiz['caller_sha256']}+{quiz['callee_sha256']}]"
            walkthrough = record_walkthrough(
                store,
                wing=wing,
                target=f"{quiz['module']}.{quiz['symbol']} ({version})",
                reader_level="intermediate",
                evidence_ids=tuple(ids),
                sections={
                    "what": f"Trace {quiz['call']} {citation}",
                    "how": f"{quiz['explanation']} {citation}",
                    "where": f"Imported from {quiz['module']} {citation}",
                    "when": f"On reaching the selected call site {citation}",
                    "why": "unknown",
                },
                glossary="The caller passes arguments. The callee defines the operation.",
                danger_zones="Static path only. Check branches, decorators and exceptions.",
            )
            if walkthrough.id is None:
                raise ValueError("missing walkthrough identity")
            walkthrough_id = walkthrough.id
        assessment_id = None
        if scores is not None:
            if phase == "immediate" and assessed:
                raise ValueError("this learner already has a reviewed immediate assessment")
            grade = record_teachback(
                store,
                walkthrough_id=walkthrough_id,
                phase="immediate" if phase == "immediate" else "delayed",
                responses=tuple(
                    TeachBackResponse(q, a, s)
                    for q, a, s in zip(
                        quiz["questions"], (prediction, teach_back), scores, strict=True
                    )
                ),
                misunderstood_concepts=(error,) if error.strip() else (),
            )
            assessment_id = grade.id
        status = "reviewed" if scores is not None else "recorded_ungraded"
        links = [*ids, walkthrough_id] + ([assessment_id] if assessment_id else [])
        saved = store.add(
            Drawer(
                wing=wing,
                room=CODEGLASS_ROOM,
                content=_canonical(answer).decode(),
                metadata={
                    "kind": _KIND,
                    "learner": learner,
                    "lesson_sha256": version,
                    "response_sha256": key,
                    "answer_sha256": _digest(_canonical(answer)),
                    "generation": quiz["generation"],
                    "symbol": quiz["symbol"],
                    "module": quiz["module"],
                    "walkthrough_id": walkthrough_id,
                    "assessment_id": assessment_id,
                    "phase": phase,
                    "error": error,
                    "prior_occurrences": recurrence,
                    "evidence_ids": links,
                },
            )
        )
        return {
            "status": status,
            "drawer_id": saved.id,
            "walkthrough_id": walkthrough_id,
            "assessment_id": assessment_id,
            "prior_occurrences": recurrence,
            "lesson_sha256": version,
        }

    with store.transaction():
        try:
            ids = check_live_selection(store, manifest)
        except StudyExportError as exc:
            raise ValueError("the lesson no longer matches live study evidence") from exc
        execution = store.execute_once(
            idempotency_key=f"{_KIND}:{key}", operation=_KIND, request=request, action=record
        )
        result = execution.result
        if execution.replayed:
            prior = store.get(result["drawer_id"])
            if not prior or prior.wing != wing or not _committed(store, prior):
                raise ValueError("prior study response is unavailable")
            return {**result, "status": "replayed"}
        return result
