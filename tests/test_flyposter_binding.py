"""Run binding and synchronization against a disposable store and an in-memory notebook."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from addons.cairntir_obsidian.fly_sync import browser
from addons.cairntir_obsidian.fly_sync import sync as binding

from cairntir.backups import _file_lock
from cairntir.memory import embeddings
from cairntir.memory.store import DrawerStore
from cairntir.memory.taxonomy import Drawer
from cairntir.study import StudyExportError, _canonical, export_study_sources

HERE = Path(binding.__file__).resolve().parent

WING = "demo-project"
BOOK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "22222222-2222-4222-8222-222222222222"
URL = f"https://notebooklm.google.com/notebook/{BOOK}"
TARGET = f"https://notebook.google.com/notebook/{BOOK}"
UNSELECTED = "A private, unselected synthetic record."


class InMemoryNotebook:
    def __init__(self):
        self.sources = {}
        self.actions = []
        self.interrupt_after_upload = False

    def inventory(self):
        return [
            {"title": title, "id": token, "revision": hashlib.sha256(data).hexdigest()}
            for title, (token, data) in self.sources.items()
        ]

    def upload(self, name, data, token):
        if name in self.sources or UNSELECTED.encode() in data:
            raise AssertionError("duplicate or unselected data")
        self.sources[name] = (token, data)
        self.actions.append(("add", name))
        if self.interrupt_after_upload:
            self.interrupt_after_upload = False
            raise browser.BrowserError("Upload readback failed.")
        return token

    def remove(self, source_id, name):
        if self.sources[name][0] != source_id:
            raise AssertionError("source ownership changed")
        del self.sources[name]
        self.actions.append(("remove", name))


class TestBinding(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.base)))
        self.home = self.base / "cairntir"
        self.home.mkdir()
        self.db = self.home / "cairntir.db"
        self.root = self.home / "notebooks" / WING
        self.link = self.root / "flyposter.json"
        self.receipt = self.root / "last-matched.json"
        self.study = self.root / "study"
        self.fly = self.base / "mock-flyposter"
        (self.fly / "mcp").mkdir(parents=True)
        (self.fly / "lib.ps1").touch()
        (self.fly / "launch.ps1").touch()
        self.notebook = InMemoryNotebook()
        self.generation = None
        self.provider = embeddings.HashEmbeddingProvider(32)
        self.enterContext(
            patch.object(embeddings, "production_embedding_provider", return_value=self.provider)
        )
        self.enterContext(
            patch.dict(
                os.environ,
                CAIRNTIR_HOME=str(self.home),
                CAIRNTIR_FLYPOSTER_HOME=str(self.fly),
                SYSTEMROOT=os.environ.get("SYSTEMROOT", str(self.base)),
                PYTHONDONTWRITEBYTECODE="1",
                TEMP=str(self.base),
                TMP=str(self.base),
            )
        )
        os.environ.pop("CAIRNTIR_GRANT_FILE", None)
        # The read-only database snapshot helper needs its own real subprocess.
        self.launch = Mock(return_value=SimpleNamespace(stdout=b"ready\r\n"))
        launcher = SimpleNamespace(run=self.launch, SubprocessError=subprocess.SubprocessError)
        self.enterContext(patch.object(binding, "subprocess", launcher))
        self.enterContext(
            patch.object(browser, "stdio_client", side_effect=AssertionError("No browser allowed"))
        )

        async def local(folder, url, operation):
            self.assertEqual(folder, self.fly)
            self.assertEqual(url, TARGET)
            return operation(self.notebook)

        self.driver = self.enterContext(patch.object(browser, "run_browser", side_effect=local))
        with self.store() as store:
            item = store.add(
                Drawer(wing=WING, room="project", content="Synthetic test build passed.")
            )
            self.first = item.id
            self.identity = store.portable_identity(self.first)
            store.add(Drawer(wing=WING, room="project", content=UNSELECTED))

    def store(self):
        return DrawerStore(self.db, self.provider, automatic_backups=False)

    def export(self, *, selected=True, key="lessons"):
        selection = {name: [] for name in ("projects", "rules", "walkthroughs", "patterns")}
        if selected:
            selection["projects"] = [self.identity]
        with self.store() as store:
            report = export_study_sources(
                store, wing=WING, notebook_key=key, selection=selection, output=self.study
            )
        self.generation = report["generation"]
        return self.generation

    def perform(self, action, **override):
        defaults = {
            "wing": WING,
            "notebook": URL,
            "expected_notebook": BOOK,
            "generation": self.generation,
        }
        options = SimpleNamespace(action=action, **{**defaults, **override})
        return binding.run(options)

    def test_connection_upload_verify_disconnect_and_resume(self):
        self.assertEqual(self.perform("status"), {"status": "disconnected"})
        self.assertFalse(self.root.exists())
        generation = self.export()
        self.assertEqual(self.perform("status"), {"status": "disconnected"})
        self.launch.assert_not_called()
        result = self.perform("connect")
        self.assertEqual(
            result,
            {
                "status": "matched",
                "notebook_id": BOOK,
                "generation": generation,
                "created": 4,
                "retired": 0,
                "kept": 0,
                "basis": "personal_browser_inventory",
            },
        )
        self.assertEqual(json.loads(self.receipt.read_bytes()), result)
        self.assertEqual(
            json.loads(self.link.read_bytes()),
            {"schema": "cairntir.flyposter-binding.v1", "wing": WING, "notebook_id": BOOK},
        )
        self.assertEqual(self.perform("status"), {"status": "connected", "notebook_id": BOOK})
        self.assertEqual(self.perform("verify")["kept"], 4)
        self.assertEqual(self.perform("sync")["created"], 0)
        self.assertEqual(
            self.perform("disconnect"), {"status": "disconnected", "notebook_id": BOOK}
        )
        self.assertFalse(self.link.exists())
        self.assertEqual(len(self.notebook.sources), 4)
        self.assertEqual(self.perform("connect")["kept"], 4)
        self.assertEqual(len(self.notebook.actions), 4)
        self.assertEqual(self.driver.await_count, 4)
        self.assertEqual(self.launch.call_count, 4)
        self.assertEqual(
            self.launch.call_args.args[0],
            [
                str(
                    Path(os.environ["SYSTEMROOT"])
                    / "System32/WindowsPowerShell/v1.0/powershell.exe"
                ),
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(HERE / "ensure.ps1"),
            ],
        )

    def test_generation_change_verify_is_read_only_then_sync_replaces_one(self):
        earlier = self.export()
        self.perform("connect")
        prior = dict(self.notebook.sources)
        receipt = self.receipt.read_bytes()
        self.export(selected=False)
        with self.assertRaisesRegex(binding.GuardError, "selection changed"):
            self.perform("sync", generation=earlier)
        self.assertEqual(self.driver.await_count, 1)
        self.assertEqual(self.perform("verify")["status"], "changes_needed")
        self.assertEqual(self.notebook.sources, prior)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        result = self.perform("sync")
        self.assertEqual((result["created"], result["retired"], result["kept"]), (1, 1, 3))
        self.assertEqual([op for op, _ in self.notebook.actions[-2:]], ["add", "remove"])
        self.assertEqual(len(self.notebook.sources), 4)

    def test_unacknowledged_upload_recovers_by_original_journal(self):
        self.export()
        self.notebook.interrupt_after_upload = True
        with self.assertRaises(browser.BrowserError):
            self.perform("connect")
        self.assertTrue(self.link.is_file())
        self.assertFalse(self.receipt.exists())
        self.assertEqual(len(self.notebook.sources), 1)
        self.assertEqual(self.perform("sync")["status"], "matched")
        self.assertEqual(len(self.notebook.actions), 4)
        self.assertEqual(len(self.notebook.sources), 4)

    def test_foreign_notebook_does_not_bind_or_delete_anything(self):
        self.export()
        self.notebook.sources["projects-123456789abc.md"] = ("a" * 32, b"foreign")
        with self.assertRaises(StudyExportError):
            self.perform("connect")
        self.assertFalse(self.link.exists())
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.notebook.actions, [])

    def test_stale_destination_or_missing_binding_never_launches(self):
        self.export()
        for action in ("sync", "verify", "disconnect"):
            with self.assertRaisesRegex(binding.GuardError, "binding"):
                self.perform(action)
        self.launch.assert_not_called()
        self.perform("connect")
        before = self.link.read_bytes()
        for action in ("sync", "verify", "disconnect"):
            with self.assertRaisesRegex(binding.GuardError, "binding"):
                self.perform(action, expected_notebook=OTHER)
        with self.assertRaisesRegex(binding.GuardError, "Disconnect"):
            self.perform("connect", notebook=URL.replace(BOOK, OTHER))
        self.assertEqual(self.link.read_bytes(), before)
        self.assertEqual(self.driver.await_count, 1)

    def test_live_supersession_refuses_previous_selection_before_launch(self):
        self.export()
        with self.store() as store:
            store.add(
                Drawer(wing=WING, room="project", content="New outcome.", supersedes_id=self.first)
            )
        with self.assertRaises(StudyExportError):
            self.perform("connect")
        self.launch.assert_not_called()
        self.assertFalse(self.link.exists())

    def test_only_canonical_dedicated_notebook_links(self):
        self.export()
        self.assertEqual(binding.parse_url(URL.replace(BOOK, BOOK.upper()) + "/"), BOOK)
        self.assertEqual(binding.parse_url(TARGET), BOOK)
        for bad in (
            None,
            "https://example.test/notebook/" + BOOK,
            URL.replace("https:", "http:"),
            URL + "?addSource=true",
            URL + "#sharing",
            URL + "/sources",
            URL.replace(BOOK, "x" * 36),
            URL.replace(BOOK, "-" * 36),
            URL.replace("google.com", "google.com.example.test"),
        ):
            with self.subTest(url=bad), self.assertRaises(binding.GuardError):
                self.perform("connect", notebook=bad)
        with self.assertRaises(binding.GuardError):
            binding.identifier(BOOK.upper())
        self.launch.assert_not_called()
        self.assertFalse(self.link.exists())

    def test_reject_unconfigured_wing_restricted_context_and_other_home(self):
        for wing in (
            "../demo-project",
            "a/b",
            r"a\b",
            "a:b",
            "com1",
            "nul.txt",
            "hidden.",
            "..",
            "start\n",
        ):
            with self.assertRaisesRegex(binding.GuardError, "Invalid project wing"):
                self.perform("status", wing=wing)
        for env in (
            {"CAIRNTIR_GRANT_FILE": "private"},
            {"CAIRNTIR_HOME": str(self.base / "other")},
        ):
            with patch.dict(os.environ, env), self.assertRaises(binding.GuardError):
                self.perform("connect")
        missing = self.base / "missing"
        with (
            patch.dict(os.environ, CAIRNTIR_HOME=str(missing)),
            self.assertRaises(binding.GuardError),
        ):
            binding.run(SimpleNamespace(action="status", wing=WING))
        self.assertFalse(missing.exists())
        self.assertFalse(self.root.exists())
        self.launch.assert_not_called()

    def test_do_not_route_a_different_notebook_key(self):
        self.export(key="other-study")
        with self.assertRaisesRegex(binding.GuardError, "selection changed"):
            self.perform("connect")
        self.launch.assert_not_called()

    def test_refuse_empty_new_selection_and_uninitialized_workspace(self):
        with self.assertRaisesRegex(binding.GuardError, "Select"):
            self.perform("connect")
        self.export(selected=False)
        with self.assertRaisesRegex(binding.GuardError, "Select"):
            self.perform("connect")
        self.launch.assert_not_called()

    def test_binding_integrity_and_concurrent_sync(self):
        self.export()
        with _file_lock(self.root / "flyposter.lock", create=True) as acquired:
            self.assertTrue(acquired)
            with self.assertRaisesRegex(binding.GuardError, "already running"):
                self.perform("connect")
        for record in (
            {"schema": "unrelated", "wing": WING},
            {"schema": "cairntir.flyposter-binding.v1", "wing": "cairntir", "notebook_id": BOOK},
            {"schema": "cairntir.flyposter-binding.v1", "wing": WING, "notebook_id": None},
        ):
            self.link.write_bytes(_canonical(record))
            with self.assertRaises(binding.GuardError):
                self.perform("status")
        self.launch.assert_not_called()

    def test_reject_missing_launcher_configuration(self):
        self.export()
        for value in ("relative/path", str(self.home)):
            with (
                patch.dict(os.environ, CAIRNTIR_FLYPOSTER_HOME=value),
                self.assertRaisesRegex(binding.GuardError, "CAIRNTIR_FLYPOSTER_HOME"),
            ):
                self.perform("connect")
        self.launch.assert_not_called()
        self.launch.return_value = SimpleNamespace(stdout=b"relative/path")
        with self.assertRaisesRegex(binding.GuardError, "Flyposter unavailable"):
            self.perform("connect")
        self.assertFalse(self.link.exists())
        self.driver.assert_not_awaited()

    def test_cli_argument_mapping_and_failure_redaction(self):
        argv = [
            "sync.py",
            "verify",
            "--wing",
            WING,
            "--expected-notebook",
            BOOK,
            "--generation",
            "a" * 64,
        ]
        with patch.object(sys, "argv", argv):
            parsed = binding.arguments()
        self.assertEqual(
            (parsed.action, parsed.wing, parsed.expected_notebook, parsed.generation),
            ("verify", WING, BOOK, "a" * 64),
        )
        denied = browser.BrowserError("Source ownership changed.")
        for failure in (denied, ExceptionGroup("private", [ExceptionGroup("inner", [denied])])):
            self.assertEqual(binding.safe_error(failure), "Source ownership changed.")
        sensitive = "sensitive machine path and source body"
        failure = subprocess.CalledProcessError(2, sensitive, stderr=sensitive)
        self.assertIn("Flyposter", binding.safe_error(failure))
        for exc in (
            failure,
            OSError(sensitive),
            StudyExportError(sensitive),
            ValueError(sensitive),
        ):
            self.assertNotIn(sensitive, binding.safe_error(exc))

    def test_plugin_cli_returns_one_safe_json_object_and_failure_exit_code(self):
        # Execute the real CLI as if installed beside the disposable notebooks.
        spec = spec_from_file_location("__main__", HERE / "sync.py")

        def cli(*args):
            module = module_from_spec(spec)
            output = StringIO()
            with (
                patch.object(sys, "path", sys.path.copy()),
                patch.object(sys, "argv", ["sync.py", *args]),
                patch.dict(os.environ, LOCALAPPDATA=str(self.base)),
                redirect_stdout(output),
            ):
                try:
                    spec.loader.exec_module(module)
                except SystemExit as exc:
                    return exc.code, json.loads(output.getvalue())
            return 0, json.loads(output.getvalue())

        self.assertEqual(cli("status", "--wing", WING), (0, {"status": "disconnected"}))
        self.root.mkdir(parents=True)
        self.link.write_text(UNSELECTED, encoding="utf8")
        code, result = cli("status", "--wing", WING)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "error")
        self.assertEqual(set(result), {"status", "error"})
        self.assertNotIn(UNSELECTED, result["error"])
        self.assertNotIn(str(self.base), result["error"])
        self.driver.assert_not_awaited()
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
