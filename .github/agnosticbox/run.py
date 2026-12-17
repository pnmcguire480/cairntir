"""Install and exercise exactly the candidate artifact downloaded by this job."""
import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path


def run(*args):
    subprocess.run(args, check=True, timeout=900)


root = Path.cwd()
here = Path(__file__).resolve().parent
wheel = root / "wheel/cairntir-2.0.0a5-py3-none-any.whl"
sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
if sha != os.environ["WHEEL_SHA256"]:
    raise RuntimeError("Downloaded wheel differs from the reviewed artifact")
requirements = wheel.parent / "locked.txt"
env = wheel.parent / ".venv"
python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
models = wheel.parent / "models"
if sys.argv[1:] == ["--upgrades"]:
    for version in ("1.12.4", "1.14.2"):
        run(python, "-E", "-s", "-B", "-X", "utf8", here / "stable_upgrade.py",
            "--stable", version, "--wheel", wheel, "--python", python,
            "--models", models, "--output", root / "migration")
    (root / "migration/host.json").write_bytes((root / "evidence/host.json").read_bytes())
    sys.exit(0)
run("uv", "export", "--locked", "--no-dev", "--no-emit-project", "--no-hashes",
    "--quiet", "--output-file", requirements)
run("uv", "venv", "--python", sys.executable, env)
run("uv", "pip", "install", "--python", python, "-r", requirements, wheel)
os.environ.update(CAIRNTIR_HOME=str(wheel.parent / "cache-home"), FASTEMBED_CACHE_PATH=str(models))
run(python, "-I", "-B", "-c",
    "from cairntir.memory.embeddings import production_embedding_provider as provider;"
    "provider().embed(['Synthetic pilot preparation'])")
out = root / "evidence"
out.mkdir()
host = dict(commit=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"],
            attempt=os.environ["GITHUB_RUN_ATTEMPT"], repository=os.environ["GITHUB_REPOSITORY"],
            system=platform.system(), architecture=platform.machine(), python=platform.python_version(),
            wheel=sha, requirements=hashlib.sha256(requirements.read_bytes()).hexdigest())
(out / "host.json").write_text(json.dumps(host, indent=2), encoding="utf-8")
run(python, "-I", "-B", "-X", "utf8", here / "cairntir_mcp.py", models, out)
