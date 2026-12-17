# Cairntir 2.0.0 Alpha 5

[Download Alpha 5 from GitHub](https://github.com/pnmcguire480/cairntir/releases/tag/alpha-2.0.0a5).
For Windows, extract the complete **Cairntir-Alpha-5-Windows.zip** and open **START-HERE.html**.
The kit includes the Python wheel and the desktop Workspace plugin with a personal
NotebookLM adapter. Automatic Code Mode runs in the normal MCP server.
The [workflow guide](docs/research/v2-workflows.html#study) explains source selection,
replacement, duplicate prevention and disconnecting.

## Install the core in a separate environment

Use 64-bit Python 3.11, 3.12 or 3.13. Extract the Windows kit to a new folder
and open PowerShell there. The default stable package remains on PyPI.

Run `python --version` first. If it shows a supported version, create the
environment with the command below. If only the Windows launcher works,
run `py -0p` to list installed interpreters and substitute
`py -3.12 -m venv .venv` for Python 3.12, adjusting the version as needed.
If neither works, install a supported Python before continuing.

```powershell
python -m venv .venv
```

Continue only after the environment was created successfully. Stop if any
command fails. The commands below use the new environment directly.

```powershell
.\.venv\Scripts\python.exe -m pip install .\cairntir-2.0.0a5-py3-none-any.whl
$env:CAIRNTIR_HOME = Join-Path $PWD "pilot-home"
.\.venv\Scripts\cairntir.exe version
```

Expect `cairntir 2.0.0a5`. Use the same absolute home path in the MCP host and
Workspace plugin. Keep your original store and host configuration for rollback.
You can also install the standalone wheel in a new virtual environment on macOS or Linux.
The optional Flyposter + Agents connection needs a separate Windows installation
of Flyposter and an owner-only Google notebook. Neither application credentials nor
private project materials are included. See [Workspace setup](addons/cairntir_obsidian/README.md).

**Upgrading an existing store from 1.12 or earlier needs one manual step.** This version uses database schema 8 and binds the semantic index to the exact model files and runtime versions. Until you rebuild the index, semantic search and saving new memories are refused; reading a drawer by id with `cairntir get` and counting with `cairntir status` keep working. Stop every client that uses the store, then run `cairntir reindex --yes --backup /absolute/path/to/new-backup.db`. The command writes that backup before it changes anything. Read the [upgrade guide](docs/embedding-artifacts.md) first. This upgrade, its restore and its rollback have been exercised on two Windows machines; other platforms have automated coverage only.

Connect your client's MCP configuration to the `cairntir-mcp` executable, or run `cairntir setup`. The existing MCP tool names remain available. Ordinary memory does not require enabling experimental background workers or native agent adapters.

## What you can try

| Area | Available preview behavior | Guide |
| --- | --- | --- |
| Memory provenance and correction | Origin-qualified references, explicit derivation/currentness and bounded whole-drawer recall. Work/home stores do not silently share numeric IDs. | [Origin and derivation](docs/origin-and-derivation.md) |
| Obsidian workspace | Explicit correction forms/outbox and visible accepted/conflicted/failed state, preserving human notes. | [Desktop plugin](addons/cairntir_obsidian/README.md), [correction protocol](docs/obsidian-corrections.md) |
| Managed agent continuity | Opt-in managed sessions and a supported Codex acknowledgement/cold-resume route. | [Managed sessions](docs/managed-sessions.md), [Codex](docs/codex-managed.md) |
| Practices and inspectable checks | Governed practice history, review scheduling, conflict/lifecycle handling, Python/resource checks and offline verification bootstrap. | [Practices](docs/practice-register.md), [resources](docs/resource-verification.md), [bootstrap](docs/verification-bootstrap.md) |
| Audience lock | Provisional audience revisions, confirmation by a person at a terminal and transfer into a specification. | [Audience lock](docs/audience-lock.md) |
| Creative and Blender workflows | Source-bound editable calendar, stored iteration bytes, Blender scene capture and dated prior print recall. | [Calendar](docs/ideation-calendar.md), [artifacts](docs/iteration-artifacts.md), [Blender](addons/cairntir_blender/README.md) |

These capabilities have component-specific evidence from development. That evidence is not a passing result for the complete alpha or stable 2.0 suite. Existing v1 memory features and the bundled recipe files are foundations, not newly invented capabilities.

English text saying a decision was reversed does not automatically create a supersession relationship. Origin-qualified references are not continuous synchronization or live SQLite merging. Supported managed Codex continuity does not install universal editor hooks or recover text that was never captured.

## Experimental and unfinished work

Dream is an explicit opt-in preview with bounded background scheduling, candidates and stop/cancellation handling. Integrated usefulness/resource qualification remains incomplete; proposals do not automatically authorize code edits, rule promotion or memory deletion. A first real-model run (Mistral 7B through Ollama, 10 November 2026) found that Dream discarded every real answer because it never asked for its reply format; that is fixed in 1.14.0. After the fix the run met the input, call-budget, stop and offline limits, but the original one-second tick limit of under 4 seconds failed in two of four timed runs (4.045 and 4.114 seconds). Those runs had no usefulness threshold or hardware limit to measure against. The maintainer set both afterwards. Dream is useful enough if the maintainer marks at least 3 of 10 proposals as worth acting on and none cites the wrong memories. The hardware limit is a model that fits in 5 GB of graphics memory and 8 GB of RAM, with Dream's own processes under 0.2 GB. The recorded resource use is within that limit: about 4.1 GB of graphics memory, 1.4 GB of RAM and 0.11 GB for Dream itself. The maintainer marked 3 of 10 real suggestions as worth acting on, with no wrong citations, which meets the bar exactly. The suggestions were drawn from made-up test notes, so this is weak evidence that Dream is useful on real memory. The tick limit stays at 4 seconds, and its failures stay recorded. An independent check on 12 November 2026 measured 5.10 to 5.25 seconds against the same limit on the maintainer's PC, with no data loss and no wrong answer. On 13 November 2026 the maintainer accepted that speed for 2.0: "I've seen it. It's fine, passable." That is an acceptance of a known limit, not a pass: the limit and every failed measurement stay on record.

Audience/angle/channel/outline pipelines, HumanFlow teaching, field pilots and feedback efficacy remain unfinished. Candidate lessons stay candidates/HOLD. Workspace can sync approved study changes through Flyposter. A private synthetic rehearsal verified four uploaded sources, an unchanged retry, a single replacement and a grounded answer. The rehearsal used simulated Obsidian controls. Independent user qualification remains separate. The calendar does not publish content to external platforms.

## Known verification limits

Local Windows installed-wheel checks now pass CLI/MCP, interrupted-session
resume, all-table backup/restore, restored semantic recall and failed-write
rollback/retry. Retained evidence also verifies actual 1.12.4 upgrade/reindex
and restoration under 1.12.4. The [CI record](docs/release/v2-alpha-ci.md)
preserves three failed runner reports and the exact limits of that assessment.
These results do not establish protected evaluator custody or multi-platform
release readiness. The older packaging limitations below are historical.

**Coverage floor.** New work must meet 90% overall statement and branch coverage
combined. The 85% and 87% thresholds adopted on 4 and 9 November 2026 remain
part of the historical [CI record](docs/release/v2-alpha-ci.md). Every earlier
result keeps its original threshold.

**2.0.0a1 search bug, fixed here.** In 2.0.0a1, every semantic search fails once a store passes 4,096 indexed chunks. Upgrade to this alpha if you installed that one.

**Historical: 2.0.0a1 did not pass its release gate.** The measurement at that time,
`5015aa9d`, passes all assertions across nine OS/Python jobs: 2,719 passes on
Windows; 2,717 passes and two skips on Linux/macOS. Coverage remains below the
unchanged 90% floor, at 86.11–86.13% on Linux/macOS and 87.11–87.12% on Windows.
Hosted installed/evaluation jobs are skipped downstream of that failure. Seven
later cases pass locally and await their own complete matrix; they add tests and
change no runtime code.
The [finish-line checklist](docs/release/v2-finish-line.md)
tracks the remaining release requirements. The earlier measurements below are
historical; they do not describe the current head.

- The latest complete source matrix (`2dd31354`) passes every assertion on all nine OS/Python jobs: 2,382 cases plus two skips per Linux/macOS job and 2,384 per Windows job. Coverage remains below the unchanged 90% floor: 78.70–78.74% on POSIX and 79.64–79.65% on Windows. The AST compatibility failure is cleared. Another 107 resource/bootstrap/Dream/practice cases pass locally; their hosted contribution remains unmeasured. Every earlier failure remains visible in the [CI record](docs/release/v2-alpha-ci.md).
- The subsequent `460e4223` run exposes 53 resource setup errors from shared runtime/cache drift and five Ubuntu bootstrap failures from its generated `lib64` alias. Its completed samples measure 80.54–80.57% coverage. The bounded bootstrap repair preserves the strict integrity guard, passes a frozen cold-runtime witness and the nine local bootstrap regressions; fresh POSIX/full-matrix qualification remains pending. Local symlink capability skips do not count as POSIX verification.
- The local admission harness currently loses its Guard profiler during an expected Git refusal: 21 selected checks produced 18 complete passes and 5 stage errors across 3 checks. The observer repair remains deferred; its failure has not been relabelled.
- Native Windows version reporting is independently verified in five framework cases, including real values, restoration and retained shell refusal. This is a test-harness improvement, not an extra product feature.
- Independent protected evaluator custody and complete installed upgrade/restore/rollback qualification remain open. Second supported-machine readiness is verified for embedding identity only (E22, below).
- Local packaging smoke checks establish a build/install/basic-memory/MCP server construction and tool metadata only. They do not establish model efficacy, graphical host adoption or stable release readiness.

## Historical follow-up roadmap

The November plan recorded 28 complete and 7 open component criteria. The dates below are historical targets. Alpha 5 remains a preview.

| Follow-up | Target |
| --- | --- |
| R13 NotebookLM delivery/update | 13 November 2026 |
| I02 audience-bound angles | 17 November 2026 |
| I03 channel adaptation | 19 November 2026 |
| I05 outlines/action workflow | 24 November 2026 |
| R14 code-specific quizzes, audio and cross-project learning | 27 November 2026 |
| C50 LongMemEval/calibration and independent reproduction | 3 December 2026 |
| R16 ten-user pilot and structured feedback | 4 December 2026 |

Q04 is complete against its original criterion: "Deliberate UI/a11y/regression faults are detected; baseline changes are independently reviewed, not automatic approvals." On 12 November 2026 the PALADIN UI stage ran in a real headless Chromium (151.0.7922.34, through Playwright 1.62.1 on Windows) against the frozen fixtures, judged by the frozen, separately written oracle. A missing accessible name, a broken keyboard control, a mobile layout overflow and a visual change each failed for their own reason; the corrected page passed with every family and reported `COMPLETE`. A capture is stored unreviewed and cannot approve itself; a baseline becomes active only through an explicit review bound to the exact images, and rejecting the changed image left the approved baseline in place. With the name check deliberately broken, the oracle caught the false pass. The browser tools are not Cairntir dependencies: they are prepared in a separate folder named by `CAIRNTIR_Q04_TOOLS` (see `tests/acceptance/paladin_ui_real/README.md`). Without it the case skips, so hosted CI does not run the browser. The review in that test is written by the test, not by a person looking at the images.

R12 is complete against its original criterion: "The explanation links actual evidence and preserves uncertainty; style cannot conceal failures or substitute for comprehension checks." The earlier October attempt stays on record as failed: two answers from a local 7B model (Ollama) were rejected, and an independent review found the second one wrong about the code. For this packet the narrator is the host model in the session. It reads an evidence bundle from `HumanFlowRun.prepare`, and `HostNarrationAdapter` hands its narration back bound to that bundle by SHA-256, so narration written for other evidence is refused. On 12 November 2026 claude-opus-5-5 narrated a real two-attempt managed Python run of a small `flow.py` (a bug, then a repair). The unchanged validator accepted the narration, and it was published to CodeGlass and Obsidian through the existing path. The published page puts the full check ledger first: the earlier `test_negative` failure, the `test_label` NameError error, `test_missing` MISSING in both attempts, and the lint, types, build and unit stages PENDING. The prose follows input -2 through both versions, labels the purpose as inferred, and says passing checks are not evidence of learning. No teach-back score is recorded. A variant that relabels the earlier failure as passed is refused. The artifact and its tests are in `tests/acceptance/humanflow_teaching_unit`. This covers one host and one small program, not narration quality in general, and the local-model route stays as it was.

Q08 is complete against its original criterion: "Known-bad behavior falsifies the claim and corrected behavior passes; prompt text alone is never reported as an executed test." `cairntir claim-test` exports a stored claim and its predicted outcome to a packet with no subject source, freezes tests written by a different author by SHA-256, and runs exactly those bytes against a subject. On 11 November 2026 a separate agent that saw only the packet wrote 13 cases. They failed 7 of 13 against a deliberately broken subject (`FALSIFIED`) and passed 13 of 13 against the corrected one (`HELD`). A packet with no executed case is `NOT_EXECUTED`, and a test that passes against the broken subject is `NOT_QUALIFIED`. Cairntir does not write the tests itself; any host or person can be the author.

Q08 is complete against its original criterion: "Known-bad behavior falsifies the claim and corrected behavior passes; prompt text alone is never reported as an executed test." `cairntir claim-test` exports a stored claim and its predicted outcome to a packet with no subject source, freezes tests written by a different author by SHA-256, and runs exactly those bytes against a subject. On 11 November 2026 a separate agent that saw only the packet wrote 13 cases. They failed 7 of 13 against a deliberately broken subject (`FALSIFIED`) and passed 13 of 13 against the corrected one (`HELD`). A packet with no executed case is `NOT_EXECUTED`, and a test that passes against the broken subject is `NOT_QUALIFIED`. Cairntir does not write the tests itself; any host or person can be the author. The [claim tests guide](docs/claim-tests.md) has the commands.

E22 is complete against its original criterion. A second physical machine (the work PC, not Patrick's own) acquired the model into an empty cache and produced the same five file hashes and the same identity as the home machine, and refused a one-byte model change (receipts dated 3 and 4 November 2026 on commit 5015aa9d, and again on 10 November 2026 on the 1.13.0 release commit 3b02538f, all 18 checks passing). This does not cover upgrade/restore/rollback or any other feature on that machine. Protected evaluator custody is a separate open release gate. [The portable 35-item register](docs/alpha-roadmap.json) retains every item; local proof archives and machine-specific paths are excluded from this branch.

[Tell us how it went](https://github.com/pnmcguire480/cairntir/issues/new/choose)
even if installation stopped early. Include your alpha version, operating
system and host if known, what you expected and what happened. Share only a
short, redacted excerpt. Keep keys, memory databases, vaults, private transcripts
and diagnostic dumps private. Follow [SECURITY.md](SECURITY.md) for vulnerabilities.
