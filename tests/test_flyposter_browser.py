"""Offline contract tests for the accessibility transport. Never starts a browser."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from addons.cairntir_obsidian.fly_sync import browser

URL = "https://notebooklm.google.com/notebook/11111111-1111-4111-8111-111111111111"
OTHER = URL + "-other"
BODY = b"# Study source: patterns\n\nSource ID: " + b"a" * 64 + b"\n\nSynthetic content.\n"
REV = hashlib.sha256(BODY).hexdigest()
TITLE = f"patterns-{REV[:12]}.md"
SECOND = "projects-0123456789ab.md"
TOKEN = "f" * 32
PRIVATE_TEXT = "private synthetic text"
SHARE = 'uid=share button "Share notebook"'
ADD = 'uid=add button "Add source"'
EMPTY = (
    f'{SHARE}\nuid=h heading "Sources"\n{ADD}\n'
    'uid=hint StaticText "Saved sources will appear here"\nuid=n StaticText "0 sources"'
)
PRIVATE = """uid=panel dialog "Share notebook"
uid=people heading "People with access"
uid=owner combobox "Owner" disabled value="Owner"
uid=access combobox "Restricted" value="Restricted"
uid=close button "Close" """
UPLOAD = 'uid=dialog dialog "Add sources"\nuid=upload button "Upload files"'
MENU = 'uid=rename menuitem "Rename source"\nuid=remove menuitem "Remove source"'
DELETE = (
    f'uid=modal dialog "Delete {TITLE}?"\nuid=confirm heading "Delete {TITLE}?"\n'
    'uid=cancel button "Cancel"\nuid=delete button "Delete" focused'
)


def snapshot(body, url=URL):
    return f'uid=root RootWebArea "Synthetic notebook" url="{url}"\n{body}'


def listing(*names):
    rows = [SHARE, 'uid=h heading "Sources"', ADD, 'uid=all checkbox "Select all sources" checked']
    for i, name in enumerate(names):
        rows.extend(
            [
                f'uid=title{i} button "{name}"',
                f'uid=more{i} button "More" description="{name}"',
                f'uid=select{i} checkbox "Select {name}" checked',
            ]
        )
    rows.extend(
        [
            'uid=custom button "Customize notebook"',
            f'uid=count StaticText "{len(names)} source{"s" if len(names) != 1 else ""}"',
        ]
    )
    return "\n".join(rows)


def marker(token=TOKEN, revision=REV):
    return f"Cairntir sync reference {token} revision {revision}"


def panel(*, name=TITLE, token=TOKEN, revision=REV, summary="", header=True, body=None):
    reference = marker(token, revision) if body is None else body
    source = f"Source ID: {'a' * 64}" if header else "Missing header"
    return (
        f'uid=back button "Close source view"\nuid=title StaticText "{name}"\n'
        f'uid=guide heading "Source guide"\nuid=summary StaticText "{summary}"\n'
        f'uid=raw StaticText "{source}"\nuid=data StaticText "{PRIVATE_TEXT}"\n'
        f'uid=footer StaticText "{reference}"\nuid=custom button "Customize notebook"'
    )


READY = listing(TITLE)
SHARE_FLOW = [READY, PRIVATE, READY]


class Calls:
    """Script page responses and reject any unexpected transport operation."""

    def __init__(self, *views, pages=()):
        self.views = iter(views)
        self.pages = iter(pages)
        self.actions = []
        self.upload = None
        self.client = browser.Notebook(self.call, URL, pause=0)
        self.client.page = 9

    def call(self, method, **params):
        if method == "list_pages":
            return next(self.pages)
        if method == "new_page":
            assert params == {"url": URL}
            self.actions.append("new")
            return ""
        assert params.get("pageId") == 9, "another tab was accessed"
        if method == "take_snapshot":
            text = next(self.views)
            return text if "RootWebArea" in text else snapshot(text)
        if method == "close_page":
            self.actions.append("close-page")
        elif method == "click":
            self.actions.append(params["uid"])
        elif method == "upload_file":
            assert params["uid"] == "upload" and len(params["filePaths"]) == 1
            self.actions.append("upload-file")
            self.upload = Path(params["filePaths"][0])
        else:
            raise AssertionError(f"Unexpected tool {method}")
        return ""


class BrowserIntegrity(unittest.TestCase):
    def setUp(self):
        # Each negative wait times out on its first untrusted snapshot.
        ticker = itertools.count(step=60)
        self.enterContext(
            patch.object(
                browser,
                "time",
                SimpleNamespace(sleep=lambda delay: None, monotonic=lambda: next(ticker)),
            )
        )
        self.enterContext(
            patch.object(browser, "stdio_client", side_effect=AssertionError("No connector"))
        )
        self.enterContext(
            patch.object(browser.tempfile, "TemporaryDirectory")
        ).return_value.__enter__.return_value = "local-staging"
        self.written = self.enterContext(patch.object(Path, "write_bytes", autospec=True))

    def deny(self, operation, *args):
        with self.assertRaises(browser.BrowserError) as caught:
            operation(*args)
        for private in [PRIVATE_TEXT, TOKEN, REV]:
            self.assertNotIn(private, str(caught.exception))

    def test_own_tab_only_and_no_close_after_user_navigation(self):
        previous = f"3: Other ({URL})"
        added = previous + f"\n9: Notebook ({URL})"
        moved = previous + f"\n9: Another site ({OTHER})"
        renamed = previous + f"\n9: Reference ({URL}) ({OTHER})"
        for final, closed in ((added, True), (moved, False), (renamed, False), (previous, False)):
            with self.subTest(closed=closed):
                spy = Calls(EMPTY, EMPTY, PRIVATE, EMPTY, pages=[previous, added, final])
                spy.client.page = None
                self.assertIs(spy.client.open(), spy.client)
                spy.client.close()
                self.assertEqual(
                    spy.actions, ["new", "share", "close"] + (["close-page"] if closed else [])
                )
                self.assertIsNone(spy.client.page)

    def test_new_tab_must_be_unambiguous_and_exact(self):
        previous = f"3: Existing ({URL})"
        for extra in (
            "",
            f"\n9: Different ({OTHER})",
            f"\n9: Copy ({URL})\n10: Copy ({URL})",
            f"\n9: Cited ({URL}) ({OTHER}) [selected]",
        ):
            with self.subTest(extra=extra):
                spy = Calls(pages=[previous, previous + extra])
                spy.client.page = None
                self.deny(spy.client.open)
                self.assertEqual(spy.actions, ["new"])
                self.assertIsNone(spy.client.page)

    def test_google_auto_upload_prompt_closed_before_privacy_check(self):
        landing = URL + "?addSource=true"
        listing_text = f"9: Notebook ({landing}) [selected]"
        prompt = snapshot(UPLOAD + '\nuid=dismiss button "Close"', landing)
        spy = Calls(prompt, EMPTY, EMPTY, PRIVATE, EMPTY, pages=["", listing_text, listing_text])
        spy.client.page = None
        spy.client.open()
        spy.client.close()
        self.assertEqual(spy.actions, ["new", "dismiss", "share", "close", "close-page"])
        self.assertIsNone(spy.upload)

    def test_changed_or_ambiguous_root_stops_before_click(self):
        for value in (
            snapshot(READY, OTHER),
            snapshot(READY, URL + "?redirect=1"),
            snapshot(READY) + "\n" + snapshot(READY, OTHER),
        ):
            spy = Calls(value)
            self.deny(spy.client.remove, TOKEN, TITLE)
            self.assertEqual(spy.actions, [])
        spy = Calls(*SHARE_FLOW, READY, snapshot(panel(), OTHER))
        self.deny(spy.client.remove, TOKEN, TITLE)
        self.assertEqual(spy.actions, ["share", "close", "title0"])

    def test_owner_only_before_upload_or_removal(self):
        for bad in (
            PRIVATE.replace("Restricted", "Anyone"),
            PRIVATE.replace('value="Restricted"', 'value="Anyone"'),
            PRIVATE.replace('value="Restricted"', ""),
            PRIVATE.replace(" disabled", ""),
            PRIVATE.replace("Owner", "Viewer"),
            PRIVATE + '\nuid=guest combobox "Editor"',
            PRIVATE.replace("People with access", "Other settings"),
        ):
            for operation in ("remove", "upload"):
                with self.subTest(dialog=bad, operation=operation):
                    spy = Calls(READY, bad, snapshot(EMPTY, OTHER))
                    if operation == "remove":
                        self.deny(spy.client.remove, TOKEN, TITLE)
                    else:
                        self.deny(spy.client.upload, TITLE, BODY, TOKEN)
                    self.assertEqual(spy.actions, ["share"])
        self.written.assert_not_called()

    def test_empty_ready_partial_and_loading_views_are_distinct(self):
        self.assertEqual(browser.list_titles(EMPTY), [])
        self.assertEqual(browser.list_titles(listing(SECOND, TITLE)), sorted([TITLE, SECOND]))
        for view in (
            ADD,
            EMPTY + "\n" + UPLOAD,
            EMPTY + '\nuid=X button "More"',
            READY + '\nuid=x button "More" description=""',
            READY.replace(f'checkbox "Select {TITLE}"', "progressbar"),
            READY.replace('checkbox "Select all sources"', "progressbar"),
            READY.replace(f'description="{TITLE}"', f'description="{TITLE}" disabled'),
            READY + '\nuid=x button "Close source view"',
            READY + '\nuid=x button "Close note view"',
            READY.replace('"1 source"', '"2 sources"'),
        ):
            with self.subTest(view=view):
                self.assertIsNone(browser.list_titles(view))

    def test_wait_for_processing_to_finish_before_opening_source(self):
        pending = READY.replace(f'description="{TITLE}"', f'description="{TITLE}" disabled')
        spy = Calls(pending, READY, panel())
        ticks = iter((0, 1, 2))
        with patch.object(browser.time, "monotonic", side_effect=lambda: next(ticks)):
            result = spy.client.inspect(TITLE)
        self.assertEqual(result["id"], TOKEN)
        self.assertEqual(spy.actions, ["title0", "back"])

    def test_duplicate_or_unmanaged_source_and_ambiguous_controls_fail_closed(self):
        for view in (
            listing(TITLE, TITLE),
            listing("notes.txt"),
            listing("../" + TITLE),
            listing("other-aaaaaaaaaaaa.md"),
            READY + f'\nuid=other button "{TITLE}"',
        ):
            with self.subTest(view=view):
                spy = Calls(view)
                self.deny(spy.client.inventory)
                self.assertEqual(spy.actions, [])
        spy = Calls(*SHARE_FLOW, READY)
        self.deny(spy.client.upload, TITLE, BODY, TOKEN)
        self.assertEqual(spy.actions, ["share", "close"])
        self.written.assert_not_called()

    def test_inventory_requires_stable_listing_and_ignores_summary_marker(self):
        view = panel(summary=marker("e" * 32, "1" * 64))
        spy = Calls(READY, READY, view, READY)
        self.assertEqual(spy.client.inventory(), [{"id": TOKEN, "title": TITLE, "revision": REV}])
        self.assertEqual(spy.actions, ["title0", "back"])
        for later in (EMPTY, listing(TITLE, SECOND)):
            changed = Calls(READY, READY, view, later)
            self.deny(changed.client.inventory)
            self.assertEqual(changed.actions, ["title0", "back"])

    def test_wrong_source_kind_marker_substitution_and_omission_prevent_removal(self):
        for bad in (
            panel().replace("Close source view", "Close note view"),
            panel(name=SECOND),
            panel(token="2" * 32),
            panel(revision="0" * 64),
            panel(header=False),
            panel(body=""),
            panel(summary=marker(), body=""),
            panel(body=marker() + " " + marker()),
            panel(body="") + '\nuid=unrelated StaticText "' + marker() + '"',
        ):
            with self.subTest(view=bad):
                spy = Calls(*SHARE_FLOW, READY, bad)
                self.deny(spy.client.remove, TOKEN, TITLE)
                self.assertFalse({"more0", "remove", "delete"} & set(spy.actions))

    def test_remove_checks_both_dialog_and_heading_and_verifies_absence(self):
        steps = [*SHARE_FLOW, READY, panel(), READY, MENU]
        for wrong in (
            DELETE.replace(TITLE, SECOND),
            DELETE.replace("heading", "paragraph"),
            DELETE + '\nuid=bad button "Delete"',
        ):
            spy = Calls(*steps, wrong)
            self.deny(spy.client.remove, TOKEN, TITLE)
            self.assertNotIn("delete", spy.actions)
        incomplete = Calls(*steps, DELETE, READY)
        self.deny(incomplete.client.remove, TOKEN, TITLE)
        self.assertEqual(incomplete.actions.count("delete"), 1)
        ok = Calls(*steps, DELETE, EMPTY)
        ok.client.remove(TOKEN, TITLE)
        self.assertEqual(
            ok.actions, ["share", "close", "title0", "back", "more0", "remove", "delete"]
        )

    def test_upload_uses_scoped_filename_and_requires_exact_readback(self):
        steps = [*SHARE_FLOW, EMPTY, UPLOAD, READY, READY]
        ok = Calls(*steps, panel())
        self.assertEqual(ok.client.upload(TITLE, BODY, TOKEN), TOKEN)
        self.assertEqual(ok.upload, Path("local-staging") / TITLE)
        self.written.assert_called_once_with(ok.upload, BODY + ("\n\n" + marker() + "\n").encode())
        for bad in (
            panel(token="1" * 32),
            panel(revision=REV[:12] + "e" * 52),
            panel(header=False),
        ):
            spy = Calls(*steps, bad)
            self.deny(spy.client.upload, TITLE, BODY, TOKEN)
            self.assertEqual(spy.actions.count("upload-file"), 1)
            self.assertNotIn("delete", spy.actions)

    def test_invalid_upload_identity_or_reserved_marker_never_reaches_browser(self):
        forged = BODY + marker().encode()
        forged_name = "patterns-" + hashlib.sha256(forged).hexdigest()[:12] + ".md"
        for args in (
            ("../" + TITLE, BODY, TOKEN),
            (TITLE, BODY + b"tamper", TOKEN),
            (TITLE, BODY, "x" * 32),
            (forged_name, forged, TOKEN),
        ):
            spy = Calls()
            self.deny(spy.client.upload, *args)
            self.assertEqual(spy.actions, [])
        self.written.assert_not_called()

    def test_missing_connector_or_node_blocks_browser_start(self):
        for connector in (False, True):
            with (
                patch.object(Path, "is_file", side_effect=[connector, False]),
                patch.object(browser.shutil, "which", return_value=None),
            ):
                self.deny(
                    asyncio.run,
                    browser.run_browser(Path.cwd(), URL, lambda _: self.fail("connected")),
                )

    def test_connector_scopes_environment_and_closes_owned_tab_on_error(self):
        folder = Path.cwd()
        connector = folder / "node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js"
        listing_text = f"9: Notebook ({URL}) [selected]"
        spy = Calls(EMPTY, EMPTY, PRIVATE, EMPTY, pages=["", listing_text, listing_text])
        captured = []

        @asynccontextmanager
        async def local_transport(params, **kwargs):
            captured.append(params)
            yield None, None

        @asynccontextmanager
        async def local_session(*args):
            async def call_tool(name, kwargs):
                text = spy.call(name, **kwargs)
                return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])

            async def initialize():
                pass

            yield SimpleNamespace(initialize=initialize, call_tool=call_tool)

        def aborted(page):
            self.assertEqual(page.page, 9)
            raise RuntimeError("operation stopped")

        fake_os = SimpleNamespace(
            environ={"CAIRNTIR_TEST_PRIVATE_TEXT": PRIVATE_TEXT, "PATH": "sample"},
            devnull=browser.os.devnull,
        )
        with (
            patch.object(Path, "is_file", return_value=True),
            patch.object(browser, "os", fake_os),
            patch.object(browser.shutil, "which", return_value="node"),
            patch.object(browser, "stdio_client", local_transport),
            patch.object(browser, "ClientSession", local_session),
            self.assertRaisesRegex(RuntimeError, "operation stopped"),
        ):
            asyncio.run(browser.run_browser(folder, URL, aborted))
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].command, str(folder / "runtime/node/node.exe"))
        self.assertEqual(captured[0].args[0], str(connector))
        self.assertEqual(captured[0].args[1], "--browserUrl=http://127.0.0.1:9333")
        self.assertTrue(all(item.startswith("--no-") for item in captured[0].args[2:]))
        self.assertIn("--no-javascript-evaluation", captured[0].args)
        self.assertIn("--no-category-network", captured[0].args)
        self.assertNotIn("CAIRNTIR_TEST_PRIVATE_TEXT", captured[0].env)
        self.assertEqual(captured[0].env["PATH"], "sample")
        self.assertEqual(spy.actions, ["new", "share", "close", "close-page"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
