"""Cross-project study must cite its inputs. Only a supplied response can reach memory."""

from __future__ import annotations

import json
import shutil
import sys
import wave
from pathlib import Path

import pytest

from cairntir.memory.embeddings import HashEmbeddingProvider
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.study import export_study_sources


def _prepare(home: Path, store: DrawerStore) -> dict:
    caller, callee = home / "client" / "main.py", home / "library" / "mathops.py"
    caller.parent.mkdir()
    callee.parent.mkdir()
    caller.write_text("from library.mathops import double\nanswer = double(21)\n", encoding="utf-8")
    callee.write_text("def double(n):\n    return n * 2\n", encoding="utf-8")
    project = store.add(
        Drawer(
            wing="review",
            room="projects",
            content="client/main.py calls double(21) from library/mathops.py.",
        )
    )
    export_study_sources(
        store,
        wing="review",
        notebook_key="maths",
        output=home / "study",
        selection={
            "patterns": [],
            "walkthroughs": [],
            "rules": [],
            "projects": [store.portable_identity(project.id)],
        },
    )
    return {
        "sources": home / "study",
        "caller": caller,
        "callee": callee,
        "symbol": "double",
        "output": home / "lesson",
    }


@pytest.mark.parametrize(
    "source",
    [
        "from library.mathops import double\n# answer = double(21)\n",
        "from other.mathops import double\nanswer = double(21)\n",
        "from library.different import double\nanswer = double(21)\n",
        "answer = double(21)\n",
    ],
)
def test_import_and_call_must_connect_both_selected_modules(tmp_path: Path, source: str) -> None:
    from cairntir.code_study import build_study

    with DrawerStore(tmp_path / "memory.db", HashEmbeddingProvider(32)) as store:
        request = _prepare(tmp_path, store)
        request["caller"].write_text(source, encoding="utf-8")
        with pytest.raises(ValueError):
            build_study(**request)
        assert store.wing_counts() == {"review": 1}


@pytest.mark.skipif(
    not (
        sys.platform == "win32"
        or (sys.platform == "darwin" and shutil.which("say"))
        or shutil.which("espeak")
        or shutil.which("espeak-ng")
    ),
    reason="Local speech engine unavailable",
)
def test_audio_quiz_and_attributed_response_require_intact_evidence(tmp_path: Path) -> None:
    from cairntir.code_study import build_study, record_response

    with DrawerStore(tmp_path / "memory.db", HashEmbeddingProvider(32)) as store:
        request = _prepare(tmp_path, store)
        lesson = build_study(**request)
        assert lesson["status"] == "awaiting_response"
        assert all(v in lesson["explanation"] for v in ("main.py", "mathops.py", "double"))
        quiz = Path(lesson["quiz"])
        assert "double" in json.dumps(json.loads(quiz.read_text(encoding="utf-8")))
        with wave.open(str(lesson["audio"]), "rb") as stream:
            assert stream.getnframes() > stream.getframerate()
            assert len(set(stream.readframes(stream.getnframes()))) > 8
        response = {
            "output": request["output"],
            "learner": "synthetic-reader",
            "prediction": "The result is 42.",
            "teach_back": "The client supplies 21 and double returns 21 multiplied by 2.",
            "error": "Confused caller and callee.",
        }
        for missing in ("prediction", "teach_back"):
            with pytest.raises(ValueError):
                record_response(store, **{**response, missing: "  "})
        assert store.wing_counts() == {"review": 1}
        receipt = record_response(store, **response)
        record = store.get(receipt["drawer_id"])
        material = record.content + json.dumps(record.metadata)
        for key in ("learner", "prediction", "teach_back", "error"):
            assert response[key] in material
        after = store.wing_counts()
        quiz.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError):
            record_response(store, **{**response, "learner": "synthetic-other"})
        assert store.wing_counts() == after
