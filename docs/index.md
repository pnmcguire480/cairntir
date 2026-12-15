# Cairntir

Cairntir helps your next coding session find what the last one tried.
It saves project records on your machine. Connected agents can reopen
the same evidence through the Model Context Protocol (MCP).

## Start with one question

- **Can my agent pick up where I left off?** [Install Cairntir](how-to-use.md)
  and [check a saved task in a new chat](how-to-use.md#check-it-worked).
- **Where does a memory go?** [Walk through one test](https://github.com/pnmcguire480/cairntir/blob/85868b338c6b22d33b9a4556cd4120259a24e565/tests/integration/test_seams.py#L123-L154).
  Find the prediction, the observation and the line that links the two.
- **What stays private?** [Read how storage, backup and access work](concept.md).
- **What is changing in v2?** [Join the preview](https://github.com/pnmcguire480/cairntir/issues/198)
  to try repeated predictions in a disposable folder. The published package and preview are separate.
- **Stuck or curious?** [Tell us what happened](how-to-use.md#share-feedback-or-ask-for-help).
  A first impression is enough.

## Work with your records

[Set up Obsidian with Cairntir](obsidian-setup.md) with an agent-first prompt,
manual installation steps, and ideas for your own project dashboards.

[Task-aware continuity](context-demo.md), [portable evidence](portable-evidence.md),
[evaluated procedures](evaluated-procedures.md), and [scoped sharing](scoped-sharing.md)
have separate usage guides and acceptance evidence.

## Recipes

- [CodeGlass](recipes/codeglass/README.md): preserve evidence-cited code understanding.
- [Decision Replay](recipes/decision-replay/README.md): revisit predictions against outcomes.
- [Signal Reader](recipes/signal-reader/README.md): record analysis as falsifiable evidence.
- [Bounded Hotfix](recipes/bounded-hotfix/README.md): bind repair attempts to authority and verification.
- [Finalization Mode](recipes/finalization-mode/README.md): finish against frozen acceptance criteria.

## Developers

The [integration guide](integration-guide.md) documents the stable Python
protocols. [Multi-host continuity](architecture/multi-host-continuity.md)
defines adapter boundaries. [Landed commitments](landed-commitments.md) records
the executable regression contracts.

See the [roadmap](roadmap.md), [release policy](release-cadence.md),
[publishing checklist](publish-checklist.md), and
[deprecation policy](deprecation-policy.md).
The [change and adoption record](CHANGE-STATUS.md) separates unreleased repairs
from installed and actual-host-verified behavior.

## Release evidence

Latest published: [1.14.2](release/v1.14.2.md). Also see
[1.14.1](release/v1.14.1.md),
[1.14.0](release/v1.14.0.md),
[1.13.0](release/v1.13.0.md), [1.12.4](release/v1.12.4.md),
[1.12.3](release/v1.12.3.md), [1.12.2](release/v1.12.2.md),
[1.12.1](release/v1.12.1.md) and [1.11.0](release/v1.11.0.md).

[1.10.0](release/v1.10.0.md) · [1.9.0](release/v1.9.0.md) · [1.8.0](release/v1.8.0.md) ·
[1.7.1](release/v1.7.1.md) · [1.7.0](release/v1.7.0.md) ·
[1.2.0 candidate](release/v1.2.0-rc.md)

The [GitHub repository](https://github.com/pnmcguire480/cairntir) carries the
source, changelog, contribution guide, security policy, and MIT license.
