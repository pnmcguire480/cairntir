# Cairntir

**Cairntir 2.0.0 · Unpublished test build**

Resume a project in a fresh AI session with the original request, the latest
saved decisions and the next step. Keep the source text and review corrections
without losing the history. Cairntir stores this evidence locally and exposes
it to compatible clients through MCP. A client must actually save a checkpoint
for another session to recover it.

Use a separate Python environment and a disposable home for this candidate.
Keep existing stores backed up. The Workspace connector, creative workflows
and learning tools remain in preview. The links below point to the earlier
Alpha 5 build. The candidate has no release tag or PyPI installation yet.

**[Download Cairntir 2.0 Alpha 5](https://github.com/pnmcguire480/cairntir/releases/tag/alpha-2.0.0a5)** · [Windows kit](https://github.com/pnmcguire480/cairntir/releases/download/alpha-2.0.0a5/Cairntir-Alpha-5-Windows.zip)

Extract the kit and open **START-HERE.html**. It contains the core wheel, Cairntir Workspace for Obsidian and the connector for an existing Flyposter + Agents installation. Personal NotebookLM delivery is off until you connect a private notebook for a project. [Installation and limits](ALPHA.md).

**Try the v2 preview.** [Join the ten-person field test](https://github.com/pnmcguire480/cairntir/issues/198)
or open the [connected workflow guide](docs/research/v2-workflows.html) in your downloaded checkout.
Start with two short sessions in a disposable store. The preview also includes a
source-linked coding lesson and a complete audience-to-outline example.

Ask **“Which cache predictions failed?”** in your project. When your assistant
passes that question to Cairntir, [automatic Code Mode](docs/research/code-mode.html#automatic)
checks recorded outcomes before sending evidence back. The usual server handles
this without a mode switch. Ask to compare successes and failures for a broad search.

> **Upgrading an older store?** [feature status and limits](ALPHA.md). Upgrading from 1.12 or earlier? Semantic search and saving stop until you run one reindex command; read the [upgrade guide](docs/embedding-artifacts.md) first. 2.0.0 is reserved for the finished roadmap.

Persistent, local-first memory for AI coding agents. Claude Code, Codex,
Cursor, Qwen Code, and other MCP clients share one searchable project history.

[![PyPI](https://img.shields.io/pypi/v/cairntir.svg)](https://pypi.org/project/cairntir/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Cairntir stores decisions, facts, unfinished work, and outcomes as verbatim
*drawers* in a SQLite database you own. A budgeted handoff restores complete
drawers across sessions; semantic and file-anchored recall find deeper evidence.

Candidate **2.0.0** · GitHub preview **2.0.0a5** · Published stable **1.14.2**. See [feature status](ALPHA.md) and [changelog](CHANGELOG.md).
Published downloads are on
[PyPI](https://pypi.org/project/cairntir/) and
[GitHub Releases](https://github.com/pnmcguire480/cairntir/releases).

## Install the stable version

```bash
pip install --upgrade cairntir
cairntir setup
```

Python 3.11+ is required. Setup initializes the store and configures supported
hosts it detects. Restart your agent afterward.

```bash
cairntir version
cairntir doctor
```

`pip install` selects the stable version, which includes the read-only diagnostics
below. Older releases' doctor/status/version may still run registration and
update callbacks, and status may open the store for writing.

In this candidate, `version` reports this CLI's version. `status` and `doctor` inspect the store
and configuration without registering hosts or checking for updates. A
configured MCP entry does not prove a live connection. Setup's local write/read
check does not prove host delivery or semantic retrieval: require an actual
save receipt, then recover the exact task in a fresh chat using the
[verification steps](docs/how-to-use.md#check-it-worked).

The [change and adoption record](docs/CHANGE-STATUS.md) distinguishes candidate,
released, installed and host-verified changes, with remaining checks and rollback
boundaries. Source edits do not update an already-running host.

For one host or project, use `cairntir init --host codex`; add `--user` for
user-scope configuration. Cursor's global User Rule requires a manual paste;
setup prints the rule and reports that step.

Follow the [getting-started guide](docs/how-to-use.md) for configuration,
verification, recovery, and troubleshooting.

## Tell us how it went

[Share feedback or ask for help](https://github.com/pnmcguire480/cairntir/issues/new/choose).
First install or daily use, every experience level is welcome. Tell us what
you tried, what you expected and what happened, even if setup stopped you.
You can report a bug, confusing instructions, an upgrade problem, a missing
feature or a difference between computers or AI assistants. No code or diagnosis
is needed. Include your version, operating system and assistant if you know them.

Issues are public. Share only short, redacted excerpts. Keep API keys, memory
databases, private transcripts and unreviewed diagnostics out of reports.
[Report security concerns privately](https://github.com/pnmcguire480/cairntir/security/policy).

## Use

Ask your agent to remember a decision in your project's wing, then start the
next task with `cairntir_handoff(wing="myproject")`. A wing is a project, a
room is a topic, and a drawer is one verbatim memory.

```bash
cairntir handoff myproject
cairntir handoff myproject --task "repair cache invalidation" --budget 8192
cairntir recall "why did we choose Postgres?" --wing myproject
cairntir recall-for-change src/auth.py
cairntir recover --host codex --wing myproject
cairntir cost myproject
```

Handoff returns whole drawers or names those omitted by its character budget.
It includes recent default-layer writes, open predictions, and optional code
anchors. Settlements append observed outcomes without rewriting predictions.

[Portable evidence](docs/portable-evidence.md) preserves source identities and
relationships across stores. [Evaluated procedures](docs/evaluated-procedures.md)
require holdout evidence and local approval; [scoped sharing](docs/scoped-sharing.md)
limits access with owner-issued grants.

## Community showcase

See [Obsidian + Cairntir: my coding and 3D-printing setup](https://github.com/pnmcguire480/cairntir/discussions/182)
for a real workflow with screenshots. Share your own setup, screenshots, or
ideas in the discussion—everyone is welcome, whatever your experience level.

Want to build your own? [Set up Obsidian with Cairntir](docs/obsidian-setup.md),
starting with a prompt you can give your LLM, or follow the manual steps.

Read the [Obsidian plugin test results and reproduction checklist](https://github.com/pnmcguire480/cairntir/discussions/182#discussioncomment-19711541)
for tested versions, expected results, and commands you can run against your own
setup. Share your results in the discussion or open an issue if a check fails.

## Host support

| Surface | Support |
|---|---|
| Setup | Claude Code, Cline, Codex CLI, Copilot CLI, Cursor, Gemini CLI, OpenCode, Qwen Code |
| Transcript recovery | Claude Code, Codex, Qwen Code |
| Other MCP clients | Configure the `cairntir-mcp` stdio command manually |
| Cursor transcripts | Unsupported; an explicit receipt explains the limitation |

Transcript recovery is opt-in, separately budgeted, read-only, and untrusted.
It reads bounded host-owned transcript tails; it cannot recover text the host
never persisted. Saving a recovered request requires explicit selection with
`cairntir recover ... --write N`. Memory is not automatically made
authoritative merely because it appeared in a transcript or imported file.

## Data and safety

The authoritative store is local SQLite with `sqlite-vec`. Embeddings run
locally; first use may download the embedding model. Optional update checks
contact PyPI, and explicitly selected LLM adapters can contact their provider.
Cairntir is not a sandbox for the agent using it.

Portable JSONL verifies content hashes and optionally HMAC signatures through
the Python API. The CLI imports as untrusted and does not verify signatures.
Version 1 cannot safely import source-local history references; use a database
backup for linked history. Export/import also enforce the format's external-URL
restriction. See [data handling](docs/concept.md) for backup and trust boundaries.

## Build and integrate

The MCP server exposes **22 tools** over stdio. Stable Python protocols support
custom backends; see the [integration guide](docs/integration-guide.md).

```text
src/cairntir/
├── memory/       # SQLite storage, embeddings, retrieval
├── mcp/          # stdio server and backend
├── reason/       # prediction, experiment, observation
├── recipes/      # composable workflows
└── cli.py        # cairntir setup | init | handoff | recover | recall | replay | hotfix | doctor | export | import
tests/            # unit, integration, contract, property, evaluation
docs/             # guides, architecture, recipes, release evidence
```

[Contributing](CONTRIBUTING.md) documents the locked development environment
and required checks. Tests enforce at least 80% coverage of the measured
surface; transport entrypoints are excluded and tested separately. The
LongMemEval subset is a regression gate, not a general benchmark claim.

## Documentation

- [Getting started](docs/how-to-use.md)
- [Concepts and data handling](docs/concept.md)
- [Multi-host architecture](docs/architecture/multi-host-continuity.md)
- [Recipes](docs/index.md#recipes): CodeGlass, Decision Replay, Signal Reader,
  Bounded Hotfix, and Finalization Mode
- [Roadmap](docs/roadmap.md)
- [Security policy](SECURITY.md) · [release policy](docs/release-cadence.md)
- [Design principles](ETHOS.md) · [lineage](docs/lineage/brainstormer.md)

Cairntir (*CAIRN-teer*) combines a cairn, a waypoint of stacked stones, with a
seeing-stone. Maintained by Patrick McGuire. [MIT licensed](LICENSE).
