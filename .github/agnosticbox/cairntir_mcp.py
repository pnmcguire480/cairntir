"""Black-box stdio client for the optional, installed Cairntir pilot."""
import hashlib
import importlib.metadata
import json
import platform
import sqlite3
import threading
import time
import zipfile
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def server(home, trace, cache):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CAIRNTIR_", "HF_", "PYTHON"))}
    env.update(CAIRNTIR_HOME=str(home), HF_HOME=str(home / "hf"),
               CAIRNTIR_DISABLE_UPDATE_CHECK="1", CAIRNTIR_DISABLE_AUTOREGISTER="1",
               HF_HUB_OFFLINE="1", TOKENIZERS_PARALLELISM="false",
               OMP_NUM_THREADS="1", FASTEMBED_CACHE_PATH=str(cache))
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-c",
               "from cairntir.mcp.server import main; main()", "--host", "codex",
               "--model", "synthetic-pilot"]
    with tempfile.TemporaryFile() as log, subprocess.Popen(
        command, cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=log, encoding="utf-8"
    ) as child:
        def rpc(method, params, notify=False):
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if not notify:
                msg["id"] = len(trace) + 1
            child.stdin.write(json.dumps(msg) + "\n")
            child.stdin.flush()
            if notify:
                return
            for line in child.stdout:
                reply = json.loads(line)
                if reply.get("id") == msg["id"]:
                    if "error" in reply:
                        raise RuntimeError(str(reply["error"]))
                    return reply["result"]
            log.seek(0)
            raise RuntimeError("MCP closed early: " + log.read().decode(errors="replace")[-900:])

        def call(name, **args):
            response = rpc("tools/call", {"name": "cairntir_" + name, "arguments": args})
            raw = response["content"][0]["text"]
            try:
                value = json.loads(raw)
            except ValueError:
                value = raw
            trace.append({"tool": name, "input": args, "output": value,
                          "error": bool(response.get("isError"))})
            return value

        watchdog = threading.Timer(180, child.kill)
        watchdog.start()
        try:
            hello = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "agnosticbox-synthetic", "version": "1"}})
            trace.append({"tool": "initialize", "output": hello["serverInfo"]})
            rpc("notifications/initialized", {}, True)
            yield call
        finally:
            watchdog.cancel()
            child.stdin.close()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                raise
            if not sys.exc_info()[0] and child.returncode:
                raise RuntimeError(f"MCP exited {child.returncode}")


def journey(test, home, cache, trace):
    case, text = test["id"], test["original"]
    wing = {"wing": "pilot"}
    project = dict(wing, room="project")
    tasks = case in ("resume", "checkpoint", "selection")
    prediction = case in ("forecast", "retry")

    def checkpoint(key, rev=0, task=None, done=False):
        data = dict(expected_revision=rev, idempotency_key=key,
                    status="completed" if done else "active", completed=[],
                    outstanding=[] if done else ["Confirm the plan."],
                    next_action="" if done else test["query"], evidence_ids=[])
        if task:
            data["task_id"] = task
        return data

    with server(home, trace, cache) as call:
        if tasks:
            create = dict(project, content=text, checkpoint=checkpoint("pilot-first"))
            task = call("remember", **create)["task_id"]
            if case == "selection":
                call("remember", **project, content=test["query"], checkpoint=checkpoint("pilot-second"))
            else:
                if case == "checkpoint":
                    call("remember", **create)
                call("remember", **project, content="New plan. " + test["query"],
                     checkpoint=checkpoint("pilot-change", 1, task))
                if case == "checkpoint":
                    call("remember", **project, content="Discard all changes.",
                         checkpoint=checkpoint("pilot-stale", 1, task))
        elif prediction:
            call("remember", **project, content=text, claim=text, predicted_outcome=text)
            for _ in range(2 if case == "retry" else 1):
                call("settle", drawer_id=1, held=case == "retry", observed_outcome=test["update"])
        else:
            call("remember", **project, content=text)
            if case != "archive":
                original = call("get", drawer_id=1)
                args = dict(wing, source_drawer_id=1, source_identity=original["portable_identity"],
                            source_sha256=original["content_hash"], content=test["update"],
                            idempotency_key="115d42e7-eeb3-4d8e-97e6-8e56526a1151")
                call("correct", **args)
                if case == "revision":
                    call("correct", **args)
                if case == "conflict":
                    args.update(content="The canopy color is now violet.",
                                idempotency_key="4b6d1fc0-d09a-481c-9164-5f9d77bca9a6")
                    call("correct", **args)
                if case == "projects":
                    call("remember", wing="birch", room="project", content="Birch launch date is CANARY-28.")

    with server(home, trace, cache) as call:
        if tasks:
            call("handoff", **wing, resume=True)
            if case == "selection":
                call("remember", **project, content="Tide gauge checked.",
                     checkpoint=checkpoint("finish-gauge", 1, task, True))
                call("handoff", **wing, resume=True, task_id=task)
                call("handoff", **wing, resume=True)
        else:
            call("recall", **wing, query=test["query"], budget_chars=20000, full_content=5)
            call("get", drawer_id=1)
            if case != "archive":
                call("get", drawer_id=2)
            if prediction:
                call("calibration", **wing)
    db = sqlite3.connect((home / "cairntir.db").as_uri() + "?mode=ro", uri=True)
    try:
        return db.execute("SELECT count(*) FROM drawers").fetchone()[0]
    finally:
        db.close()


def verify_install(wheel):
    """Bind the importable package to the wheel, including extra Python files."""
    import importlib.util
    package = Path(importlib.util.find_spec("cairntir").origin).resolve().parent
    with zipfile.ZipFile(wheel) as archive:
        files = {n for n in archive.namelist() if n.startswith("cairntir/") and not n.endswith("/")}
        actual = {p.relative_to(package.parent).as_posix() for p in package.rglob("*.py")}
        if not actual or actual != {n for n in files if n.endswith(".py")}:
            raise ValueError("Installed Python file set differs from the wheel")
        for name in files:
            if ".." in Path(name).parts or (package.parent / name).read_bytes() != archive.read(name):
                raise ValueError(f"Installed file differs from wheel: {name}")
    return hashlib.sha256(wheel.read_bytes()).hexdigest()


if __name__ == "__main__":
    models, output = (Path(path).resolve() for path in sys.argv[1:3])
    output.mkdir(parents=True, exist_ok=True)
    spec = Path(__file__).with_name("cairntir.json")
    wheel = Path(sys.prefix).parent / f"cairntir-{importlib.metadata.version('cairntir')}-py3-none-any.whl"
    info = dict(wheel=verify_install(wheel), version=importlib.metadata.version("cairntir"), python=platform.python_version(),
                system=platform.platform(), driver=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                fixtures=hashlib.sha256(spec.read_bytes()).hexdigest())
    with tempfile.TemporaryDirectory(prefix="abx-model-") as parent:
        cache = Path(parent) / "models"
        shutil.copytree(models, cache)
        for test in json.loads(spec.read_text(encoding="utf-8")):
            if sys.argv[3:] and test["id"] not in sys.argv[3:]:
                continue
            result = dict(info, id=test["id"], trace=[], started=time.time())
            print("Starting", test["id"], flush=True)
            try:
                with tempfile.TemporaryDirectory(prefix="abx-store-") as work:
                    result["rows"] = journey(test, Path(work).resolve(), cache, result["trace"])
            except Exception as exc:
                result["failure"] = f"{type(exc).__name__}: {exc}"
                print(result["failure"], flush=True)
            result["elapsed"] = round(time.time() - result["started"], 2)
            (output / (test["id"] + ".json")).write_text(json.dumps(result, indent=2), encoding="utf-8")
            print(test["id"], result.get("rows"), "drawers", result["elapsed"], "s", flush=True)
