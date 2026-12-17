"""Probe a pinned stable Cairntir wheel, an installed candidate and a cold rollback.

Run with Python 3.11+ and uv on PATH. Only the initial wheel/dependency install
needs network access. The models argument is a FastEmbed cache, never a home.
Every store, venv and copied cache is disposable. Use --stable 1.12.4 to
exercise schema 7 as well as the default current stable's schema 8.
"""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import closing
from datetime import datetime, timezone

from cairntir_mcp import server, verify_install

HERE = Path(__file__).resolve().parent
KIT = Path(os.environ.get("CAIRNTIR_ALPHA_HOME", HERE.parents[1] / "cairntir-alpha5")).resolve()
EXE = Path("Scripts/python.exe" if os.name == "nt" else "bin/python")
CANDIDATE = "735452a87a9d0581bc2f16157273757165efb8e9a97f3e6ded19884b3db8b25a"
# The two published PyPI wheels whose storage formats are under test.
STABLE = {
    "1.14.2": (8, "4e47d8b84396deb78071e145587c1703dad5305b382a71df909d1226a16ccfc5"),
    "1.12.4": (7, "7f8bc623255b20bb4e5733cff964d6f1c610c68ab1f86d3c61b778e0e7eb9332"),
}
ROWS = (
    "The harbor ferry arrives at noon in \u6771\u4eac. \U0001f6a2",
    "The greenhouse orchids require morning sunlight.",
)
NEW = "Candidate-only record after reindex."
FIELDS = "id,wing,room,content,layer,metadata,created_at,claim,predicted_outcome,observed_outcome"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(path, *, extra=False):
    """Check the original business fields. MCP access counters legitimately change."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        check(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "SQLite quick_check failed")
        check(not db.execute("PRAGMA foreign_key_check").fetchall(), "invalid foreign key")
        rows = db.execute(f"SELECT {FIELDS} FROM drawers ORDER BY id").fetchall()
        metadata = dict(db.execute("SELECT key, value FROM store_metadata"))
        schema = db.execute("PRAGMA user_version").fetchone()[0]
    expected = ROWS + ((NEW,) if extra else ())
    check([row[:4] for row in rows] == [(i, "harbor", "travel", t) for i, t in enumerate(expected, 1)],
          "stored IDs, location, UTF-8 content or row count changed")
    check(rows[0][7:] == (ROWS[0], "noon", None), "open forecast changed")
    encoded = json.dumps(rows[:len(ROWS)], ensure_ascii=False).encode("utf-8")
    return dict(schema=schema, rows=len(rows), originalFieldsSha256=hashlib.sha256(encoded).hexdigest(),
                index=metadata["embedding_space_id"], generation=metadata["embedding_generation"],
                integrity="ok")


def phase(name, wheel, home, cache, legacy):
    """Exercise the public MCP server in the selected interpreter."""
    info = dict(wheel=verify_install(wheel), version=importlib.metadata.version("cairntir"),
                python=platform.python_version())
    trace = []
    with server(home, trace, cache) as call:
        def require(tool, **kwargs):
            result = call(tool, **kwargs)
            check(not trace[-1]["error"], f"MCP {tool} rejected the synthetic request: {str(result)[:320]}")
            return result

        if name == "seed":
            require("remember", wing="harbor", room="travel", content=ROWS[0],
                    claim=ROWS[0], predicted_outcome="noon")
            require("remember", wing="harbor", room="travel", content=ROWS[1])
        for number, content in enumerate(ROWS, 1):
            drawer = require("get", drawer_id=number)
            check(drawer["content"] == content, "MCP get differs from seeded Unicode text")
        info["exactGet"] = len(ROWS)
        query = dict(query="What time does the ferry arrive?", wing="harbor", limit=1, full_content=1)
        if name == "before" and legacy:
            result = call("recall", **query)
            check("reindex" in str(result).lower() and ROWS[0] not in str(result),
                  "unverified legacy index did not refuse search with a reindex instruction")
            info["semanticRecall"] = "refused until reindex"
        else:
            result = require("recall", **query)
            check(ROWS[0] in str(result), "expected ferry was not the first semantic hit")
            info["semanticRecall"] = "first of two"
        if name == "after":
            require("remember", wing="harbor", room="travel", content=NEW)
            check(require("get", drawer_id=3)["content"] == NEW, "candidate write unreadable")
            info["candidateWrite"] = True
    return info


def command(argv, cwd, env=None):
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=420, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        # Child diagnostics stay on the test console, outside the portable receipt.
        print(result.stderr[-1200:], file=sys.stderr)
        raise RuntimeError(f"{Path(argv[0]).name} exited {result.returncode}")
    return result


def install_stable(root, version, python):
    filename = f"cairntir-{version}-py3-none-any.whl"
    wheel = root / filename
    with urllib.request.urlopen(f"https://pypi.org/pypi/cairntir/{version}/json", timeout=45) as response:
        records = json.load(response)["urls"]
    record = next(r for r in records if r["filename"] == filename and not r["yanked"])
    check(record["url"].startswith("https://files.pythonhosted.org/packages/"), "unexpected PyPI wheel URL")
    with urllib.request.urlopen(record["url"], timeout=60) as response:
        wheel.write_bytes(response.read())
    check(digest(wheel) == STABLE[version][1] == record["digests"]["sha256"], "stable wheel digest mismatch")
    uv = ["uv", "--no-config"]
    exe = root / "stable" / EXE
    command([*uv, "venv", "--python", python, root / "stable"], root)
    # Match the candidate's runtime on this OS, including its native inference dependencies.
    pins = command([python, "-I", "-B", "-c",
                    "import importlib.metadata as m; print('\\n'.join(d.name+'=='+d.version "
                    "for d in m.distributions() if d.name.lower()!='cairntir'))"], root).stdout
    constraints = root / "constraints.txt"
    constraints.write_text(pins, encoding="utf-8")
    command([*uv, "pip", "install", "--python", exe, "--only-binary", ":all:",
             "--constraint", constraints, wheel], root)
    return exe, wheel


def rehearse(args, root, report):
    def step(name):
        report["stage"] = name
        print(args.stable, name, flush=True)

    step("prepare")
    schema, pinned = STABLE[args.stable]
    check(digest(args.wheel) == CANDIDATE, "candidate wheel digest mismatch")
    home, cache = root / "pilot", root / "models"
    home.mkdir()
    check((args.models / "models--Xenova--jina-embeddings-v2-small-en").is_dir(),
          "expected FastEmbed model cache is missing")
    check(all(p.resolve().is_relative_to(args.models.resolve()) for p in args.models.rglob("*")),
          "model cache link points outside the supplied directory")
    shutil.copytree(args.models, cache)
    stable_python, stable_wheel = install_stable(root, args.stable, args.python)
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CAIRNTIR_", "FASTEMBED_", "HF_", "PYTHON", "XDG_"))}
    env.update(HOME=str(root), USERPROFILE=str(root), APPDATA=str(root), LOCALAPPDATA=str(root),
               CAIRNTIR_DISABLE_UPDATE_CHECK="1", CAIRNTIR_DISABLE_AUTOREGISTER="1",
               HF_HOME=str(root / "hf"), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               FASTEMBED_CACHE_PATH=str(cache), OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
               OPENBLAS_NUM_THREADS="1", TOKENIZERS_PARALLELISM="false", NO_COLOR="1")
    phases = report["phases"]
    db = home / "cairntir.db"
    backup = root / "before.db"

    def exercise(name, target, stable=False):
        step(name)
        python, wheel = (stable_python, stable_wheel) if stable else (args.python, args.wheel)
        result = command([python, "-B", "-E", "-s", "-X", "utf8", Path(__file__).resolve(),
                          "_phase", name, wheel, target, cache, str(schema)], root,
                         dict(env, CAIRNTIR_HOME=str(target)))
        info = json.loads(result.stdout)
        check(info["wheel"] == (pinned if stable else CANDIDATE), "different wheel executed")
        check(info["version"] == (args.stable if stable else "2.0.0a5"), "version mismatch")
        info["db"] = snapshot(target / "cairntir.db", extra=name == "after")
        phases[name] = info
        return info["db"]

    original = exercise("seed", home, stable=True)
    check(original["schema"] == schema, "unexpected initial schema")
    before = exercise("before", home)
    check(original == before, "candidate access altered protected fields or migrated early")
    step("reindex")
    cli = command([args.python, "-I", "-B", "-X", "utf8", "-m", "cairntir", "reindex",
                   "--yes", "--backup", backup], home, dict(env, CAIRNTIR_HOME=str(home)))
    progress = [line for line in cli.stderr.splitlines() if line.startswith("reindex:")]
    expected = "unverified" if schema == 7 else "verified"
    check(f"current state: {expected}" in cli.stdout and len(progress) >= 4,
          "unexpected index status or missing CLI progress")
    saved = snapshot(backup)
    check(saved == original, "reindex backup changed seed fields or index metadata")
    backup_hash = digest(backup)
    rebuilt = snapshot(db)
    phases["reindex"] = dict(beforeState=expected, backupSha256=backup_hash,
                             backup=saved, progress=progress, db=rebuilt)
    check(rebuilt["schema"] == 8 and "fastembed/text-embedding-v2/" in rebuilt["index"],
          "upgraded index is not bound to the schema 8 model")
    check((rebuilt["index"] != original["index"]) == (schema == 7), "index identity mismatch")
    check(rebuilt["generation"] and rebuilt["generation"] != original["generation"],
          "index generation did not change")
    check(rebuilt["originalFieldsSha256"] == original["originalFieldsSha256"], "rebuild lost fields")
    after = exercise("after", home)
    check(after == dict(rebuilt, rows=3), "candidate write altered the original records or model")

    restored = root / "restored"
    restored.mkdir()
    shutil.copyfile(backup, restored / "cairntir.db")
    rollback = exercise("rollback", restored, stable=True)
    check(rollback == original, "cold rollback failed to restore the original database state")
    check(digest(backup) == backup_hash, "backup was changed during rollback")
    report.update(backupUnchanged=True, candidateWriteExcluded=True, stage="complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stable", choices=STABLE, default="1.14.2")
    parser.add_argument("--wheel", type=Path, default=KIT / "readiness/cairntir-2.0.0a5-py3-none-any.whl")
    parser.add_argument("--python", type=Path, default=KIT / "readiness/.venv" / EXE)
    parser.add_argument("--models", type=Path, default=KIT / "kit/pilot-home/models")
    parser.add_argument("--output", type=Path,
                        default=HERE / "out/platforms" / f"readiness-upgrade-{platform.system().lower()}")
    args = parser.parse_args()
    # Keep the interpreter symlink, which selects the candidate venv on POSIX.
    args.python = args.python.absolute()
    args.wheel = args.wheel.resolve()
    args.models = args.models.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    output = args.output / f"stable-{args.stable}.json"
    start = time.monotonic()
    report = dict(schema="agnosticBOX/stable-upgrade/1", status="fail", stable=args.stable,
                  system=platform.system(), release=platform.release(), arch=platform.machine(),
                  started=datetime.now(timezone.utc).isoformat(), source=f"https://pypi.org/project/cairntir/{args.stable}/",
                  script=digest(Path(__file__)), driver=digest(HERE / "cairntir_mcp.py"),
                  comparedFields=FIELDS.split(","), phases={})
    try:
        with tempfile.TemporaryDirectory(prefix="abx-upgrade-") as folder:
            rehearse(args, Path(folder).resolve(), report)
        report["status"] = "pass"
    except Exception as exc:
        report["reason"] = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        raise
    finally:
        report["elapsedSeconds"] = round(time.monotonic() - start, 2)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(args.stable, report["status"], output, flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_phase"]:
        _, _, name, wheel, home, cache, schema = sys.argv
        print(json.dumps(phase(name, Path(wheel), Path(home), Path(cache), schema == "7")))
    else:
        main()
