# Alpha 5 follow-up · 17 December 2026

**Stable release status — BLOCKED.** No tag, release, package publication or
volunteer report was created. All builds report 2.0.0a5. Identify them by SHA-256.

| Build | Wheel SHA-256 |
| --- | --- |
| [Published Alpha 5](https://github.com/pnmcguire480/cairntir/releases/tag/alpha-2.0.0a5) | `0f4e67946a0cae9ae59c5c8fc26992bd2d96e7e2b6459f6eda72cc8f5ced1887` |
| Local follow-up | `4a6eee9d355b674c0e1fbc43ea3775d15009fb7420668d017ee973ec35b1965f` |
| Replay fix | `735452a87a9d0581bc2f16157273757165efb8e9a97f3e6ded19884b3db8b25a` |

## Cross-platform follow-up

The [native run](https://github.com/pnmcguire480/cairntir/actions/runs/50126130016)
passed ten synthetic journeys on each of Ubuntu, Windows and macOS with the
first follow-up wheel. Windows and WSL also exercised 1.12.4 and 1.14.2,
including cold restore of a separate copy of the reindex backup.

An additional test reproduced an inflated calibration score after a failed
experiment and a successful Decision Replay. The revised wheel counts both
outcomes (50%) and avoids asserting a verdict on a retried settlement.
The focused 125-test selection passed on Windows. Consult the latest
[native checks](https://github.com/pnmcguire480/cairntir/actions/workflows/agnosticbox.yml)
and [CI](https://github.com/pnmcguire480/cairntir/actions/workflows/ci.yml)
for the revision being reviewed. The synthetic recovery test checks original
fields, semantic recall and rollback from a backup. It does not rehearse on
a real vault. The earlier local evidence below belongs to the first follow-up.

## What changed in a fresh session

The separate agnosticBOX pilot uses ten fictional tasks on Windows 10 build 19045
with Python 3.12.14, two stdio MCP server processes per task, ten disposable
stores per build and a copy of the cached embedding model. JavaScript compares
the replies against the requested results and checks the final SQLite row
count collected by the Python driver. This measures MCP behavior. No human
interviews, live agent reasoning, clean-machine downloads or independent OS
runs were simulated as completed.

**Published Alpha 5 passed seven of ten. The local wheel passed all ten.**
Both installations were checked against the files in their respective wheels.
The offline receipt replay reproduced each verdict. The following are
SHA-256 digests over the respective structured receipt payloads.

- Alpha 5 · `bc56c784a89efe2913ae80cb7fe14b1b36b223f56da861d440a35f330b731fa1`
- Local · `2b2048615564fc8a0b043e647d80050221652d6e70e50ff1f7332bf8430e626a`

| Journey | Observed in published Alpha 5 | Verified locally |
| --- | --- | --- |
| Exact quotation | Text and hash survived | Match punctuation and newlines |
| SQLite to PostgreSQL | New decision first and old one historical | Preserve both records |
| Character renamed | Tessa preceded Inez | Inez first, one correction after retry |
| Project isolation | Revised Cedar date first, Birch absent | Keep client-specific evidence separate |
| Failed forecast | One failed observation | Preserve forecast and outcome |
| Repeated success | One build counted twice and shown as disputed | One score and one observation |
| Stale competing edit | Stale edit rejected, old blue preceded amber | Amber first, no competing write |
| Interrupted work | Resumed the revised plan | Keep original and revision two |
| Retried checkpoint | Retry replayed and stale save refused | Prevent silent overwrite |
| Two active tasks | Requested a choice and preserved the other task | Completed task stays terminal |

The ordering rule applies to current or latest questions when both records
already appear in the retrieved set. It follows an explicit, complete,
visible correction chain with matching source identity and content hash.
It cannot recover a missing search hit. A correction label is scoped to the
chain and makes no claim that an unrelated fact is true. A second identical
settlement now reuses the earlier observation under a write transaction.
Historical disputes remain intact and are excluded from calibration.
See `src/cairntir/mcp/backend.py:313`, `src/cairntir/calibration.py:31`,
`src/cairntir/decision_currentness.py:101` and `src/cairntir/recall_selection.py:63`.

## Installation and recovery

The isolated installed-wheel smoke passed the CLI version, 22 MCP tools,
11 recipe files and memory reopen checks. The recovery drill saved one invented
forecast with published Alpha 5. The local reindex command refused to start
while a cooperating MCP process had the store open. With that process closed,
the command created a backup, reported progress from preflight to replacement
and rebuilt the index. The candidate recovered the original by semantic recall
and recorded a failed prediction. The original wheel reopened a separate copy
of the backup with the original open forecast. The origin identity and content
hash matched throughout. Both packages use schema 8. This exercise cannot
establish an upgrade from the stable schema. See `src/cairntir/memory/store.py:642`.

## Repository issues

- [#179](https://github.com/pnmcguire480/cairntir/issues/179) and
  [#180](https://github.com/pnmcguire480/cairntir/issues/180) have local
  coordination and progress changes. Cooperating clients share a maintenance
  lease. Stop older clients and raw SQLite connections before reindexing.
  Check a full desktop restart during a long rebuild on the affected system.
- [#186](https://github.com/pnmcguire480/cairntir/issues/186) has a cache
  layout and startup fix. Windows lacks the privilege for the native symlink
  tests here. A separate WSL fixture reproduced the old failure and exercised
  links and changed bytes. Repeat a fresh install on Linux ARM64 with Hub
  1.33 and reconcile overlapping work in [PR #197](https://github.com/pnmcguire480/cairntir/pull/197).
- [#181](https://github.com/pnmcguire480/cairntir/issues/181) has updated
  reporting guidance, forms and [Windows instructions](windows/START-HERE.html).
  The launcher-free Python setup and overwrite refusal were exercised locally.
- [#198](https://github.com/pnmcguire480/cairntir/issues/198) asks for individual
  volunteers. These automated journeys add zero volunteer reports. The issue
  still refers to an older source preview. Use one pinned build in a future
  invitation and keep automated results separate.

## Local checks and exceptions

The larger Windows selection covered 436 pytest cases. In the last combined
run, 424 passed, 11 link-related cases skipped, and Windows taskkill exited
255 when the interrupted-backup test tried to terminate its own child process.
The unchanged recovery file passed all ten cases on a separate run. Keep the
intermittent Windows failure visible until another machine confirms it.
In an earlier parallel run, one MCP evidence test failed and passed alone,
and a draft documentation link was missing. The subsequent combined run
passed both. The semantic acceptance check required an explicitly supplied
copy of the model cache.

Ruff and format checks passed on 586 files. Strict mypy passed on 101 source
files. Maintained documentation links and the strict MkDocs build passed
after fixing a cross-directory link. Local focused tests ran without
coverage collection. The hosted percentage below cannot be reused.

## Evidence needed for stable v2

The [22-job CI run](https://github.com/pnmcguire480/cairntir/actions/runs/49831570277)
and [91.846199% combined coverage](https://github.com/pnmcguire480/cairntir/actions/runs/49831570277/job/153621504580)
cover commit `fa5b298cca9a9db5b3f0aa5d3c4e3eedeb28ae9c` only. Repeat the full
OS and Python matrix, combined 90% gate, packaged install and protected
independent evaluation on a reviewed candidate. Verify an actual stable-to-v2
upgrade, backup, restore and rollback on another supported machine. Check all
remaining [preview limitations](https://github.com/pnmcguire480/cairntir/blob/alpha-2.0.0a5/ALPHA.md) before choosing a stable
version. Obtain human evidence for the volunteer pilot separately.
