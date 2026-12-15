# Cairntir

**Give your coding agents a shared project memory you can inspect.**
Cairntir keeps the decisions you ask it to save, the work you leave open
and the results you report in a local SQLite database. Start in one chat,
then pick up the same evidence in another tool.

[![PyPI](https://img.shields.io/pypi/v/cairntir.svg)](https://pypi.org/project/cairntir/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

[Install](#install) · [Follow a memory through the code](#follow-a-memory-through-the-code) · [Try the v2 preview](https://github.com/pnmcguire480/cairntir/issues/198) · [Ask for help](https://github.com/pnmcguire480/cairntir/issues/new/choose)

## Why keep the outcome?

On Monday, you tell your agent that clearing the cache should fix a build.
You try it. The build still fails because a dependency is missing. On Friday,
a different agent suggests clearing the cache again.

With Cairntir, you can ask the second agent to **show what happened last time**.
The prediction and the failed attempt each have their own record. You can read
the original reasoning and see why you changed course.

| What you want | Where to start |
| --- | --- |
| Resume a task after closing a chat | [Save a checkpoint and reopen it](docs/how-to-use.md#check-it-worked) |
| Check an assumption against a result | [Decision Replay](docs/recipes/decision-replay/README.md) |
| Understand unfamiliar code | [Read one test below](#follow-a-memory-through-the-code), then try [CodeGlass](docs/recipes/codeglass/README.md) |
| See how someone uses it | [Coding and 3D printing with Obsidian](https://github.com/pnmcguire480/cairntir/discussions/182) |

## Install

The [published package](https://pypi.org/project/cairntir/) is **1.14.2**.
Python 3.11 or newer is required. **Upgrading from 1.12 or earlier?** Read the
[backup and reindex guide](docs/embedding-artifacts.md) before upgrading.
Saving and semantic search require a rebuilt index.

```bash
pip install --upgrade cairntir
cairntir setup
```

Setup creates the local store and configures supported hosts it detects.
Restart your agent. Run `cairntir version` and `cairntir doctor` to check the
installation. Check the [release notes](docs/release/v1.14.2.md) for what changed.

**Something confusing, missing or broken?** [Share feedback or ask for help](https://github.com/pnmcguire480/cairntir/issues/new/choose).
A sentence about what you tried and what happened helps, even on a first install.
Technical details are optional. Leave out keys, databases, transcripts and raw
logs. [Report security issues privately](SECURITY.md).

## Use

Try these prompts in a project with an invented example. The agent needs
to have the Cairntir tools connected. Wait for a saved ID before moving on.

1. **Save.** “Use Cairntir to save a prediction in project atlas, topic build.
   I think clearing the cache will fix the build. Success means the next build passes.
   Show me the drawer ID.”
2. **Record the outcome.** “Settle that prediction as failed. The build still
   failed after clearing the cache. A dependency was missing. Show me both IDs.”
3. **Start a fresh chat.** “Use Cairntir to recall the build in atlas.
   Open the prediction and the related observation. What did we actually try?”

A **wing** is a project, a **room** is a topic, and a **drawer** is one saved
record. Your agent calls Cairntir through the Model Context Protocol (MCP).
A new chat can retrieve what an earlier chat actually saved. The agent
needs to call the tools to save, look up or settle anything.

```bash
cairntir handoff atlas
cairntir recall "what happened after clearing the cache?" --wing atlas
```

A handoff returns whole records within its budget and identifies omissions.
Use [the host verification steps](docs/how-to-use.md#check-it-worked) if the
second chat cannot recover the same IDs.

## Follow a memory through the code

Open just one test. Read the calls in order, then look at the lines that
start with `assert`. Those lines tell you what the program must prove.
The test uses a coverage prediction in place of the build example.

| Stop | What to look for |
| --- | --- |
| [1. Read the example](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/tests/integration/test_seams.py#L123-L153) | Find `test_settle_writes_a_delta_a_later_session_can_read`. The prediction expects over 60%. The result is 40.6%. |
| [2. Follow the request](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/src/cairntir/mcp/backend.py#L218) | `remember` takes the claim and expected outcome. [`settle`](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/src/cairntir/mcp/backend.py#L309) connects the observation to the original ID. |
| [3. See what gets stored](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/src/cairntir/memory/store.py#L2218) | `DrawerStore.add` writes a record. Look for the relationship to the earlier drawer. |
| [4. Open it again](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/src/cairntir/mcp/backend.py#L428) | The next session uses `get` with the observation ID. Look for `supersedes_id` and `success` in the test. |

If you have a checkout and `uv`, run that one test in isolation.

```bash
uv run --locked --extra dev python -m pytest -q --no-cov tests/integration/test_seams.py::test_settle_writes_a_delta_a_later_session_can_read
```

## What’s in the v2 preview?

[The preview](https://github.com/pnmcguire480/cairntir/pull/199) can show the
verdict alongside a recalled prediction. After three matching scored outcomes,
a new prediction can show the earlier results. It also connects an idea to
channel drafts and an outline, and turns a path through your code into an
audio lesson and quiz.

**[Join the ten-person trial](https://github.com/pnmcguire480/cairntir/issues/198).**
Use the separate ZIP and an invented example. Two short visits are enough.
The preview has its own [workflow guide](https://github.com/pnmcguire480/cairntir/blob/d47a99fe22d0da59a834ae1746dc546f7979e9d7/docs/research/v2-workflows.html).
Stable 2.0 has not shipped. [Feature limits](ALPHA.md) · [Roadmap](docs/roadmap.md)

## Host support

Setup supports Claude Code, Cline, Codex CLI, Copilot CLI, Cursor, Gemini CLI,
OpenCode and Qwen Code. Cursor needs a manual rule paste. Other MCP clients
can start `cairntir-mcp` over stdio. See [setup and troubleshooting](docs/how-to-use.md).

Transcript recovery is opt-in, read-only and separately budgeted on Claude
Code, Codex and Qwen Code. It treats transcript excerpts as untrusted and
requires an explicit selection to save one. Cursor transcripts are unsupported.

## Data and safety

SQLite and `sqlite-vec` store and search your records locally. The first
search may download a model. Your agent can send retrieved content to its AI
provider. Optional update checks contact PyPI. Choose what to save and which
hosts get access. See [scoped sharing](docs/scoped-sharing.md) and
[how data is handled](docs/concept.md).

Use a database backup for linked history. [Portable JSONL](docs/portable-evidence.md)
verifies content hashes and supports optional HMAC verification through the
Python API. The CLI treats imports as untrusted and does not verify signatures.
See the [backup guide](docs/how-to-use.md#backups) before moving a store.

## Build and integrate

Choose the entry point that matches what you're looking at.

```text
src/cairntir/
├── cli.py         # cairntir setup | init | handoff | recover | recall | replay | hotfix | doctor | export | import
├── mcp/           # requests from a connected assistant
├── memory/        # saving, indexing and finding records
└── recipes/       # guided workflows
tests/integration/ # examples that cross these boundaries
```

The MCP server exposes **22 tools** over stdio. [Integration guide](docs/integration-guide.md) ·
[Architecture](docs/architecture/multi-host-continuity.md) · [Contributing](CONTRIBUTING.md)

- [Obsidian setup](docs/obsidian-setup.md) and [plugin verification](https://github.com/pnmcguire480/cairntir/discussions/182#discussioncomment-19711541)
- [Recipes](docs/index.md#recipes) and [evaluated procedures](docs/evaluated-procedures.md)
- [Changelog](CHANGELOG.md), [release policy](docs/release-cadence.md) and [installation status](docs/CHANGE-STATUS.md)
- [Design principles](ETHOS.md) and [project origins](docs/lineage/brainstormer.md)
