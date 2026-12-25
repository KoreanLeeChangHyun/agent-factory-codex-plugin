# `exec.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Read the selected command's linked options before running it.

## `init`
- [Options](exec-init.md)

## `location`
- [Options](exec-location.md)

## `projects`
- [Options](exec-projects.md)

## `rebind`
- [Options](exec-rebind.md)

## `map-path`
- [Options](exec-map-path.md)

## `docs-git`: Report or prepare Git handling of the managed docs/ tree
- [Options](exec-docs-git.md)

## `doctor`: Inspect host sandbox prerequisites; use doctor --help for options
- [Options](exec-doctor.md)

## `intent`: Persist request understanding, linked questions and completion evidence
- [Options](exec-intent.md)

## `announce-tasks`: Prepare one Main-owned task list for presentation and dispatch
- [Options](exec-announce-tasks.md)

## `submit`
- [Options](exec-submit.md)

## `send`
- [Options](exec-send.md)

## `status`
- [Options](exec-status.md)

## `result`
- [Options](exec-result.md)

## `cancel`
- [Options](exec-cancel.md)

## `capabilities`
- [Options](exec-capabilities.md)

## `measure`: Compare same-input orchestration observations without launching models
- [Options](exec-measure.md)

## `handoff`: Inspect or control an explicitly opted-in Main handoff experiment; launches no sessions
- [Options](exec-handoff.md)

## `migrate`: Move an idle Main conversation to a model on another provider; the next send starts the new provider session with the recorded conversation
- [Options](exec-migrate.md)

## `permission`: Record the Human's answer to a run's open permission request
- [Options](exec-permission.md)

## `changes`: Files one run changed, from its checkpoints, or one file's content before or after the run
- [Options](exec-changes.md)

## `extensions`: Skills, MCP servers and hooks of the provider, read from its own configuration; --mcp-server with --enabled switches a server there (design-main-chat 30)
- [Options](exec-extensions.md)

## `goal`
- [Options](exec-goal.md)

## `worktree`: Manage a conversation's isolated Git worktree
- [Options](exec-worktree.md)

## `list`
- [Options](exec-list.md)

## `reset-conversation`: Start a fresh provider conversation while preserving the Agent and run history
- [Options](exec-reset-conversation.md)

## `compact-conversation`: Compact an idle Agent's provider conversation in place; it keeps its session and the gist of the conversation
- [Options](exec-compact-conversation.md)

## `side-question`: Answer a side question (/btw) or a one-line recap (/recap) from the conversation so far, without tools and without adding to the conversation; works while a run is active
- [Options](exec-side-question.md)

## `conversation-usage`: One conversation's reported tokens and cost by answer, by helper and in total, as `/cost` shows them (design-main-chat 32.4)
- [Options](exec-conversation-usage.md)

## `delete-task`: Physically delete one ended task's private runtime history
- [Options](exec-delete-task.md)

## `delete-agent`: Permanently delete one inactive Main agent's private runtime records
- [Options](exec-delete-agent.md)

## `inbox`
- [Options](exec-inbox.md)

## `reconcile`
- [Options](exec-reconcile.md)
