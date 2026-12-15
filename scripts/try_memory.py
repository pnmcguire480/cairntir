"""Two visits to a disposable pilot store. Run from a separate checkout."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

from check_connected_memory import _call, _host

from cairntir.memory.embeddings import production_embedding_provider


def _pilot_home() -> Path:
    folder = Path.cwd() / ".cairntir-pilot"
    marker = folder / "pilot-v1"
    if folder.exists():
        if folder.resolve() != folder or not marker.is_file() or marker.read_text() != "demo":
            raise SystemExit("This is not a pilot folder. Use a fresh checkout.")
    else:
        folder.mkdir(mode=0o700)
        marker.write_text("demo")
    return folder


async def _visit(home: Path) -> None:
    last = home / "last.txt"
    if not last.exists():
        claim = input("What do you expect? [Caching shortens the build] ").strip()
        expectation = input("What would count as success? [Under 60 seconds] ").strip()
        async with _host(home, host="pilot") as client:
            saved = await _call(
                client,
                "remember",
                wing="demo",
                room="trials",
                content="Pilot prediction",
                claim=claim or "Caching shortens the build",
                predicted_outcome=expectation or "Under 60 seconds",
            )
            match = re.search(r"Stored drawer #(\d+)", saved)
            if not match:
                raise RuntimeError("No prediction receipt. Stop and report this blocker.")
            key = int(match[1])
            last.write_text(str(key))
            row = json.loads(await _call(client, "get", drawer_id=key))
            print(f"Saved prediction #{key}.")
            if "prior_outcomes" in row:
                history = row["prior_outcomes"]
                print(
                    f"Earlier trials for this claim had {history['held']} successes "
                    f"and {history['failed']} failures."
                )
        print("When you know the result, run the same command from this folder again.")
        return

    key = int(last.read_text())
    async with _host(home, host="pilot") as client:
        row = json.loads(await _call(client, "get", drawer_id=key))
        if row["wing"] != "demo" or row["room"] != "trials":
            raise RuntimeError("Unexpected trial identity. Stop and use a fresh checkout.")
        print(f"Prediction #{key}: {row['claim']}\nSuccess meant: {row['predicted_outcome']}")
        if row.get("prediction_state") == "open":
            observed = input("What happened? Leave blank to come back later. ").strip()
            if not observed:
                return
            verdict = input("Did it meet that test? [yes/no] ").strip().casefold()
            if verdict not in {"yes", "no"}:
                print("No result recorded. Return when you can score it.")
                return
            print(
                await _call(
                    client,
                    "settle",
                    drawer_id=key,
                    observed_outcome=observed,
                    held=verdict == "yes",
                )
            )
    async with _host(home, compact=True, host="pilot") as client:
        result = json.loads(
            await _call(
                client,
                "execute",
                wing="demo",
                steps=[
                    {"tool": "cairntir_get", "args": {"drawer_id": key}},
                ],
            )
        )
        checked = result["results"][0]["value"]
        if (
            checked.get("prediction_state") not in ("held", "failed")
            or checked["claim"] != row["claim"]
        ):
            raise RuntimeError("The new session could not verify this trial.")
        print(
            f"A new read-only session found that prediction #{key} "
            f"{checked['prediction_state']}. See observation #{checked['observation_id']}."
        )
    last.unlink()
    print("Try the same claim again. A fourth prediction can show the first three scores.")


if __name__ == "__main__":
    print("Use invented details only. This pilot stores them locally in .cairntir-pilot.")
    home = _pilot_home()
    os.environ["CAIRNTIR_HOME"] = str(home)
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(home / "models"))
    print("Checking the local model. First use may download the embedding model.")
    production_embedding_provider().embed(["Pilot setup"])
    asyncio.run(_visit(home))
