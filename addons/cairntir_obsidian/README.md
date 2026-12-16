# Cairntir Workspace — desktop pilot

This optional Obsidian plugin refreshes one Cairntir wing and submits append-only
corrections. It does not import ordinary vault notes, watch files, sync on
startup, or provide independent evaluator custody. Historical memories remain
preserved; a committed correction creates a new version.

## Install in a disposable pilot vault

Start with the [Obsidian setup guide](../../docs/obsidian-setup.md) for a prompt
you can give your coding agent, manual steps, and a first-run check.

Use Obsidian desktop 1.13.7 or later and a Python environment containing the
Cairntir 2.0.0a5 backend with `obsidian-sync`. Use the plugin files from the
matching release. No JavaScript build or npm
dependencies are required. Copy `main.js`, `manifest.json` and the complete `fly_sync` folder into
`plugins/cairntir-workspace/` under the pilot vault's configuration directory
(usually `.obsidian`), then enable **Cairntir Workspace** in Community plugins.

Configure all three settings explicitly:

- **Python executable:** full path to the environment's interpreter.
- **Cairntir home:** full path to a disposable, isolated Cairntir store.
- **Wing:** the project wing in that store.

There is no default store fallback. Keep this first pilot separate from the
production memory store and your working vault.

## Optional personal NotebookLM sync on Windows

Install Flyposter + Agents separately, including its Node connector. Set
`CAIRNTIR_FLYPOSTER_HOME` in your Windows user environment to the absolute
path of that trusted installation, the folder containing `launch.ps1`. Restart
Obsidian to pick up the setting. Check the signed-in Google account in Flyposter.

1. Refresh the workspace. From a current memory note choose **Add current memory to local NotebookLM study**.
2. Use **Open local NotebookLM folder** to review Projects, Patterns, Rules and Walkthroughs, including cited history.
3. Create an empty, owner-only notebook in Google. Run **Connect and sync personal NotebookLM via Flyposter** and paste the notebook URL.
4. Approved additions and removals in Workspace now synchronize that wing. Earlier managed revisions are retired only after their replacements are verified.

For a failed transfer, check access and use **Sync personal NotebookLM now via Flyposter**.
An interrupted first transfer can leave a connection in place. **Disconnect personal NotebookLM**
stops future transfers and preserves Google copies. Keep the receipts under
`<Cairntir home>/notebooks/<wing>`. The connector checks revision markers in the
Google source viewer. It cannot reconstruct the original bytes from Google's rendering.
Generated answers never become trusted memories automatically.

## Refresh and correct

Run **Cairntir Workspace: Refresh workspace** from the command palette. It runs
the configured Python backend explicitly and generates the workspace under
`cairntir-sync/`. The backend also retries existing requests in that wing.

Open a current editable memory note, then run **Cairntir Workspace: Correct
current memory**. The dialog begins with the exact source content from
`cairntir-sync/workspace.json`, excluding generated note formatting. Edit the
text and choose **Submit correction**. Cancel creates no request. Direct edits
to generated Markdown are not correction submissions.

Submission creates one UUID-named JSON request in `cairntir-sync/outbox/`, then
runs the backend. The plugin confirms a save only after receiving a matching
committed receipt bound to the submitted source and exact correction content.
Queuing a file or starting Python is not confirmation. A valid structured report
can accompany the backend's ordinary exit code 1; killed processes, timeouts,
spawn failures and malformed reports cannot confirm a save.

On failure, the request stays in the outbox. **Retry request** in the open
dialog reuses it; **Refresh workspace** also retries queued work. Once queued,
the dialog's text is locked so retries cannot silently change that request.
If the source became stale, refresh and open its current version to make a
new explicit correction. A database commit with failed receipt writing or
failed workspace refresh is reported as saved with a retry still required.

Workspace refresh has a two-minute timeout. Personal sync allows up to twelve
minutes. Each subprocess uses `execFile` without a shell, a bounded output
buffer and a hidden Windows process. It receives the configured
`CAIRNTIR_HOME` and `PYTHONUTF8=1`. Settings are saved locally in the plugin's
Obsidian data. Nothing runs merely because the plugin is enabled.

The plugin uses the documented [Obsidian desktop API](https://github.com/obsidianmd/obsidian-api/blob/master/obsidian.d.ts):
`PluginSettingTab`, `Setting`, `Modal`, `FileSystemAdapter` and `Vault.create`.
Mock integration checks exercise those interfaces; they do not establish a
native Obsidian UI session or independent custody.

## Questions

**Open question** collects exact text, room, an optional owner and optional
evidence memory IDs. **Resolve question** selects an open question and requires
an explicit answer and supporting evidence IDs. Use comma-separated IDs from
the refreshed memory workspace. The plugin checks their immutable identities
and content hashes again before queuing. Changed settings or stale references
require reopening the form; a queued request retains its UUID and exact payload
for retry. Cancelling or opening a form writes nothing.

**Show question register** opens `cairntir-sync/questions.md`, with links to each
opening, supporting memory and resolution. Human notes outside the generated
block survive refresh. A saved resolution records a declaration and its evidence
links, not a proof of truth. Generic corrections cannot resolve typed questions.
An unassigned owner remains explicit; historical legacy closure stays labeled
unverified. Question forms distinguish committed-but-unprojected saves from
unconfirmed requests, including partial success returned with process exit 1.
