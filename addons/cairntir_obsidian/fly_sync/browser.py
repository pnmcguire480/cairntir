"""Flyposter + Agents accessibility transport, restricted to a dedicated notebook tab."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TITLE = re.compile(r"(patterns|rules|projects|walkthroughs)-([0-9a-f]{12})\.md")
REFERENCE = re.compile(r"Cairntir sync reference ([0-9a-f]{32}) revision ([0-9a-f]{64})\b")
ROW = re.compile(r'^\s*uid=\S+ button "More" description="([^"\r\n]+)"(.*)$', re.M)
ROOT = re.compile(r'^uid=\S+ RootWebArea .* url="([^"\n]+)"', re.M)


class BrowserError(RuntimeError):
    """Safe to show. Do not include an accessibility snapshot, note or token."""


def require(ok, message):
    """Fail closed when a browser observation is ambiguous."""
    if not ok:
        raise BrowserError(message)


def control(snapshot, label):
    """Resolve a single accessibility node in the current snapshot."""
    matches = re.findall(r"^[ \t]*uid=(\S+) " + re.escape(label) + r"(?= |$)", snapshot, re.M)
    require(len(matches) == 1, "A unique NotebookLM control was not available.")
    return matches[0]


def list_titles(snapshot):
    """An incomplete list or a note must never look like an empty notebook."""
    if 'button "Add source"' not in snapshot or 'button "Upload files"' in snapshot:
        return None
    if 'button "Close source view"' in snapshot or 'button "Close note view"' in snapshot:
        return None
    rows = ROW.findall(snapshot)
    counts = [
        int(n)
        for n in re.findall(
            r'^[ \t]*uid=\S+ (?:StaticText )?"(\d+) sources?"(?: |$)', snapshot, re.M
        )
    ]
    if counts and max(counts) > len(rows):
        return None
    if not rows:
        return (
            []
            if "Saved sources will appear here" in snapshot and 'button "More"' not in snapshot
            else None
        )
    if len(rows) != snapshot.count('button "More" description='):
        return None
    names = []
    for name, props in rows:
        require(TITLE.fullmatch(name), "Use a dedicated notebook without other notes or sources.")
        require(name not in names, "Duplicate source title. No further changes made.")
        if "disabled" in props or f'checkbox "Select {name}"' not in snapshot:
            return None
        control(snapshot, f'button "{name}"')
        names.append(name)
    if 'checkbox "Select all sources"' not in snapshot:
        return None
    return sorted(names)


class Notebook:
    """Drive a single owned tab using the visible notebook controls."""

    def __init__(self, call, url, *, pause=0.25):
        """Bind calls to the expected notebook URL."""
        self.call = call
        self.url = url
        self.page = None
        self.pause = pause

    def open(self):
        """Open a new private notebook tab and verify sharing before any writes."""
        before = set(re.findall(r"(?m)^(\d+): ", self.call("list_pages")))
        self.call("new_page", url=self.url)
        listing = self.call("list_pages")
        new = [
            (n, line) for n, line in re.findall(r"(?m)^(\d+): (.*)$", listing) if n not in before
        ]
        matches = [int(n) for n, line in new if self.is_target(line)]
        require(
            len(matches) == 1,
            "Open Flyposter + Agents and sign in to the selected private notebook.",
        )
        self.page = matches[0]
        view = self.wait(
            lambda a: 'button "Share notebook"' in a or 'button "Upload files"' in a,
            "Notebook unavailable. Check your Flyposter sign-in.",
        )
        if 'button "Upload files"' in view:
            self.click(view, 'button "Close"')
            self.wait(lambda a: 'button "Share notebook"' in a, "Notebook unavailable.")
        self.privacy()
        return self

    def is_target(self, line):
        """Accept only the linked notebook or its initial source prompt."""
        return any(
            line.removesuffix(" [selected]").endswith(f"({target})")
            for target in (self.url, self.url + "?addSource=true")
        )

    def close(self):
        """Close only the tab created here if it still displays the notebook."""
        if self.page is not None:
            # Leave a tab alone if its owner navigated elsewhere.
            line = next(
                (x for x in self.call("list_pages").splitlines() if x.startswith(f"{self.page}: ")),
                "",
            )
            if self.is_target(line):
                self.call("close_page", pageId=self.page)
            self.page = None

    def snapshot(self):
        """Verify the page address on every read."""
        text = self.call("take_snapshot", pageId=self.page)
        require(
            ROOT.findall(text) in ([self.url], [self.url + "?addSource=true"]),
            "Target notebook changed or is signed out.",
        )
        return text

    def wait(self, ready, message, timeout=16):
        """Wait for an observable UI condition or raise a bounded error."""
        end = time.monotonic() + timeout
        while True:
            view = self.snapshot()
            if ready(view):
                return view
            if time.monotonic() >= end:
                raise BrowserError(message)
            time.sleep(0.6)

    def click(self, view, label):
        """Activate one verified control."""
        self.call("click", pageId=self.page, uid=control(view, label))
        time.sleep(self.pause)

    def privacy(self):
        """Require a restricted owner-only notebook."""
        self.click(self.snapshot(), 'button "Share notebook"')
        view = self.wait(lambda a: "People with access" in a, "Cannot verify sharing.")
        options = re.findall(r'^\s*uid=\S+ combobox "([^"]+)"', view, re.M)
        require(
            sorted(options) == ["Owner", "Restricted"]
            and re.search(r'combobox "Restricted"[^\n]* value="Restricted"', view)
            and re.search(r'combobox "Owner"[^\n]*disabled', view),
            "Choose an owner-only Restricted notebook.",
        )
        self.click(view, 'button "Close"')
        self.wait(lambda a: 'button "Add source"' in a, "Could not return to the notebook.")

    def rows(self, required=None, absent=None):
        """Wait for a complete source inventory, optionally after a mutation."""

        def complete(view):
            rows = list_titles(view)
            return (
                rows is not None and (required is None or required in rows) and absent not in rows
            )

        return self.wait(
            complete, "Source processing incomplete. Check Flyposter before retrying.", 35
        )

    def inspect(self, name):
        """Read the transfer marker from the actual source viewer."""
        self.click(self.rows(required=name), f'button "{name}"')
        view = self.wait(
            lambda s: (
                'button "Close note view"' in s
                or ('button "Close source view"' in s and REFERENCE.search(s))
            ),
            "No verifiable Cairntir marker in the source viewer.",
            12,
        )
        require(
            'button "Close note view"' not in view, "A note cannot stand in for an uploaded source."
        )
        panel = view.split('button "Close source view"', 1)[1].split(
            'button "Customize notebook"', 1
        )[0]
        require(f'"{name}"' in panel, "The expected source did not open.")
        # Ignore generated summaries. Only trust the reference below the real source header.
        match = re.search(r"Source ID:\s*[0-9a-f]{64}", panel)
        require(match, "The source header is missing from the opened file.")
        refs = REFERENCE.findall(panel[match.end() :])
        require(len(refs) == 1, "Source reference missing or ambiguous.")
        token, revision = refs[0]
        require(name.endswith("-" + revision[:12] + ".md"), "The source revision changed.")
        self.click(view, 'button "Close source view"')
        return {"title": name, "id": token, "revision": revision}

    def inventory(self):
        """Verify that every managed source remains present during the read."""
        names = list_titles(self.rows())
        result = [self.inspect(name) for name in names]
        require(
            names == list_titles(self.rows()), "Notebook sources changed while inspecting them."
        )
        return result

    def upload(self, name, data, token):
        """Upload a temporary copy and require its exact revision and transfer marker."""
        revision = hashlib.sha256(data).hexdigest()
        require(
            TITLE.fullmatch(name)
            and name.endswith("-" + revision[:12] + ".md")
            and re.fullmatch(r"[a-f0-9]{32}", token),
            "Invalid source identity.",
        )
        require(not REFERENCE.search(data.decode()), "Reserved sync marker in study text.")
        self.privacy()
        view = self.rows()
        require(name not in list_titles(view), "Source title already exists.")
        self.click(view, 'button "Add source"')
        modal = self.wait(lambda a: 'button "Upload files"' in a, "Upload action unavailable.")
        with tempfile.TemporaryDirectory(prefix="cairntir-upload-") as temp:
            source = Path(temp) / name
            source.write_bytes(
                data + f"\n\nCairntir sync reference {token} revision {revision}\n".encode()
            )
            self.call(
                "upload_file",
                pageId=self.page,
                uid=control(modal, 'button "Upload files"'),
                filePaths=[str(source)],
            )
            self.rows(required=name)
        observed = self.inspect(name)
        require(
            observed["revision"] == revision and observed["id"] == token, "Upload readback failed."
        )
        return token

    def remove(self, source_id, name):
        """Verify ownership and both confirmation labels before removing a managed file."""
        self.privacy()
        require(self.inspect(name)["id"] == source_id, "Old source ownership changed.")
        self.click(self.rows(required=name), f'button "More" description="{name}"')
        menu = self.wait(
            lambda a: 'menuitem "Remove source"' in a, "Expected a source removal menu."
        )
        self.click(menu, 'menuitem "Remove source"')
        question = f"Delete {name}?"
        modal = self.wait(
            lambda a: f'dialog "{question}"' in a,
            "Source removal did not match the managed filename.",
        )
        control(modal, f'heading "{question}"')
        self.click(modal, 'button "Delete"')
        self.rows(absent=name)


async def run_browser(folder, url, operation):
    """Confine MCP to the existing Flyposter profile and one tab created here."""
    # Use a fixed connector invocation. Workspace files cannot choose a
    # different browser process or enable additional tools.
    connector = folder / "node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js"
    require(connector.is_file(), "Run Flyposter setup to install its connector.")
    local_node = folder / "runtime/node/node.exe"
    node = str(local_node) if local_node.is_file() else shutil.which("node")
    require(node, "Install the Flyposter Node runtime.")
    args = [
        str(connector),
        "--browserUrl=http://127.0.0.1:9333",
        "--no-usage-statistics",
        "--no-performance-crux",
        "--no-category-network",
        "--no-category-performance",
        "--no-category-emulation",
        "--no-category-memory",
        "--no-javascript-evaluation",
        "--no-file-navigations",
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "PATHEXT",
            "APPDATA",
            "TEMP",
            "TMP",
            "SYSTEMROOT",
            "LOCALAPPDATA",
            "USERPROFILE",
            "COMSPEC",
        }
    }
    env["CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS"] = "1"
    params = StdioServerParameters(command=node, args=args, env=env)
    loop = asyncio.get_running_loop()
    with open(os.devnull, "w") as log:
        async with stdio_client(params, errlog=log) as (r, w), ClientSession(r, w) as session:
            await session.initialize()

            def call(name, **kwargs):
                future = asyncio.run_coroutine_threadsafe(session.call_tool(name, kwargs), loop)
                response = future.result(40)
                require(not response.isError, f"Flyposter could not complete {name}.")
                return "\n".join(getattr(block, "text", "") for block in response.content)

            def work():
                page = Notebook(call, url)
                try:
                    return operation(page.open())
                finally:
                    page.close()

            return await asyncio.to_thread(work)
