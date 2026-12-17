"""Rehearse issue 186 with a fresh Hub download on a native Linux ARM runner."""
import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

from cairntir_mcp import server, verify_install


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


wheel = Path(sys.prefix).parent / "cairntir-2.0.0a5-py3-none-any.whl"
sha = verify_install(wheel)
check(sha == os.environ["WHEEL_SHA256"], "candidate changed")
check(platform.system() == "Linux" and platform.machine() == "aarch64", "expected Linux ARM64")
check(platform.python_version() == "3.12.3", "unexpected Python")
hub = metadata.version("huggingface-hub")
fastembed = metadata.version("fastembed")
check((hub, fastembed) == ("1.33.0", "0.9.1"), "unexpected model downloader")

with tempfile.TemporaryDirectory() as folder:
    home = Path(folder).resolve()
    cache = home / "models"
    os.environ.update(CAIRNTIR_HOME=str(home), HF_HOME=str(home / "hf"),
                      FASTEMBED_CACHE_PATH=str(cache))
    from cairntir.memory.embeddings import production_embedding_provider

    check(not cache.exists() or not any(cache.iterdir()), "expected a cold cache")
    vector, = production_embedding_provider().embed(["Synthetic shared cache test"])
    check(len(vector) == 512, "unexpected embedding dimension")
    repo = cache / "models--Xenova--jina-embeddings-v2-small-en"
    asset, = (repo / "snapshots").glob("*/onnx/model.onnx")
    blob = Path(os.path.abspath(asset.parent / asset.readlink()))
    payload = asset.resolve(strict=True)
    check(asset.is_symlink() and blob.is_symlink() and blob.parent == repo / "blobs",
          "expected two Hub symlinks")
    check(payload.parent.parent == cache / "blobs" and payload.parent.name == payload.name[:2]
          and (cache / "blobs/.huggingface-shared-blobs").read_text().strip() == "1",
          "missing shared payload or marker")
    model = hashlib.sha256(payload.read_bytes()).hexdigest()
    check(model == blob.name == "8daf59cab0f24c7e0231a1e3ff9c348a97f6662e9a763dd4f15d2ca2f1614e05",
          "model digest changed")
    # Exercise the same linked cache. A copy would silently dereference symlinks.
    os.environ["HF_HUB_OFFLINE"] = "1"
    message = "The shared cache ferry arrives at noon."
    trace = []
    with server(home, trace, cache) as call:
        call("remember", wing="harbor", room="pier", content=message)
        found = call("recall", wing="harbor", query="ferry arrival", full_content=1)
        check(message in str(found) and not any(event.get("error") for event in trace),
              "MCP could not retrieve the record")
    result = subprocess.run([sys.executable, "-I", "-B", "-m", "cairntir", "recall", "ferry"],
                            cwd=home, capture_output=True, text=True, check=True, timeout=180)
    check(message in result.stdout, "CLI did not recover the MCP record")
    check(asset.is_symlink() and blob.is_symlink() and asset.resolve(strict=True) == payload,
          "linked cache was replaced")

report = dict(commit=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"],
              attempt=os.environ["GITHUB_RUN_ATTEMPT"], wheel=sha, model=model,
              system=platform.system(), architecture=platform.machine(), python=platform.python_version(),
              hub=hub, fastembed=fastembed, dimensions=len(vector), links=2, mcp=True, cli=True)
print(json.dumps(report))
Path("arm-cache.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
