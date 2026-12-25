---
name: tool
description: Find the Agent Factory script and rules for a plugin operation. Use for plugin tool selection, not general-purpose CLIs.
metadata:
  specification-id: tool
---

# Agent Factory Tool

- `<plugin-root>` is the installed Agent Factory plugin directory that contains `skills/`,
  `runtime/` and `scripts/`; it is two levels above this `SKILL.md`.
- This catalog selects a function, not a role. Captured role and Human authority remain
  binding; the owning function's method, precondition and failure rules still apply.
- Run every tool as `python3 <plugin-root>/scripts/<script> ...`.
- Select one script, then read its generated usage/subcommand and the matching Rules
  reference. Reuse supplied guidance; other rows, usage files and role prompts are not
  additional required reads. Inspect role sources only when they are assigned task data.
- `exec.py` usage is a command index; read only the selected command's linked options page.

<a id="catalog"></a>

## 1. Plugin tools

| Script / usage | Operation | Rules |
|---|---|---|
| [`imagegen.py`](references/usage/imagegen.md) | Generate images through Codex's native tool and existing ChatGPT login, without API keys | [Image generation](references/image-generation.md) |
| [`artifact.py`](references/usage/artifact.md) | Versioned artifacts the chat shows beside the conversation: create, update (new version), list (records and plain docs/artifact files), show, comment, resolve, export | [Artifacts](../convention/references/artifacts.md#versioned-artifacts) |
| [`archify.py`](references/usage/archify.md) | Pinned Archify JSON validation, HTML delivery and external file opening | [Archify diagrams](../convention/references/archify.md) |
| [`exec.py`](references/usage/exec.md) | Managed runs; `intent show/update/ask/check`; `docs-git status/apply` | [Agent](../agent/SKILL.md), [Request understanding](../convention/references/interview.md#request-understanding) |
| [`coordination.py`](references/usage/coordination.md) | Append Main-owned contract control/decision records | [Coordination records](../agent/references/role-exceptions.md#coordination-records) |
| [`commit.py`](references/usage/commit.md) | Main-owned receipt-bound ordinary local commit | [Commit boundary](../agent/references/role-exceptions.md#ordinary-local-commit) |
| [`loop.py`](references/usage/loop.md) | Announced Work/Verification loop | [Agent](../agent/SKILL.md) |
| [`chat_queue.py`](references/usage/chat_queue.md) | Queue ledger: every owner or helper chat input waits until a run takes it | [Agent](../agent/SKILL.md) |
| [`messages.py`](references/usage/messages.md) | Provider-neutral teammate list, owner direct messages and mentions, owner and project rooms (claims, change notices, status board) and inbox | [Team messages](../agent/references/team-messages.md) |
| [`memory.py`](references/usage/memory.md) | Shared project memory: index, search, candidate entries, Human approval | [Shared memory](../agent/references/team-messages.md#memory) |
| [`fork.py`](references/usage/fork.md) | Fork an agent's conversation at one of its finished runs into a new agent (Claude and Codex fork their own sessions; other providers get the earlier conversation as text) | — |
| [`progress.py`](references/usage/progress.md) | Step progress of the calling run for providers without a wrapped to-do tool (Antigravity); the chat shows completed/total and the active step | — |
| [`screen.py`](references/usage/screen.md) | Screen snapshots the extension reads: refresh missing or stale ones, write a history page, show one. Agents do not call it | — |
| [`settings.py`](references/usage/settings.md) | Model, provider and execution settings the plugin owns: show, set, or import the extension's former settings once. Agents do not call it | — |
| [`background.py`](references/usage/background.md) | Background judgements a host timer calls: loop heal and sweep, result reports and background continuation, owner reservations, helper numbers. Idempotent, one job per project at a time. Agents do not call it | — |
| [`tools.py`](references/usage/tools.md) | The tools tree under the runtime home: managed software and test tool paths, and installing or repairing the managed environment. The plugin is its one writer; the extension only bootstraps the first install. Agents do not call it | — |
| [`rewind.py`](references/usage/rewind.md) | Preview or rewind a question's files and conversation to before one of an agent's runs, or undo such a rewind (snapshots live in the project's runtime storage, never in the user's repository) | — |
| [`tool_server.py`](references/usage/tool_server.md) | Local stdio tool server each provider starts per run; offers these actions as native tools. Agents call the tools, not this script | [Native tools](../agent/references/team-messages.md#native-tools) |
| [`evidence.py`](references/usage/evidence.md) | Screen capture with browser log, baseline-compared checks, shared environment holds | [Verification environment](../convention/references/verification-environment.md) |
| [`testing.py`](references/usage/testing.md) | Test dependency detection/setup, saved environments and catalog; persistent browser/command/VS Code sessions, real actions, frozen checks and human review | [Test harness](references/testing-harness.md) |
| [`operation_records.py`](references/usage/operation_records.md) | Read-only Task/Session/Decision/Observation lookup and record search | [Agent](../agent/SKILL.md) |
| [`experience.py`](references/usage/experience.md) | Search project run evidence and lesson lifecycles; read originals and pin execution input | [Experience reuse](../agent/references/experience-reuse.md) |
| [`lessons.py`](references/usage/lessons.md) | Lessons and published rules | [Lessons](../document/references/lessons-learned.md#lifecycle-cli) |
| [`migrate_runtime_lessons.py`](references/usage/migrate_runtime_lessons.md) | Merge legacy runtime captures by signature | [Lessons](../document/references/lessons-learned.md#runtime-capture) |
| [`sync_documents.py`](references/usage/sync_documents.md) | On-demand host synchronization | [Host sync](../document/references/host-sync.md#continuous-codex-synchronization) |
| [`export_documents.py`](references/usage/export_documents.md) | One-time host export | [Export](../document/references/host-sync.md#explicit-codex-export) |
| [`catalog_documents.py`](references/usage/catalog_documents.md) | Live Document catalog | [Catalog](../document/references/catalog-search.md) |
| [`search_documents.py`](references/usage/search_documents.md) | Search that catalog | [Search](../document/references/catalog-search.md) |
| [`migrate_document_paths.py`](references/usage/migrate_document_paths.md) | Document layout migration and contract-listed moves | [Migration](../document/references/migration.md) |
