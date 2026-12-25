# `rewind.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`, `--apply`.

## `files`: Preview or restore files to their state before one of an agent's runs
Required: `--agent AGENT`, `--to-run TO_RUN`

## `conversation`: Continue an agent's conversation from before one of its runs
Required: `--agent AGENT`, `--to-run TO_RUN`
- `--edit-id EDIT_ID`: Stable edit request ID; replaying it never rewinds twice
- `--send-file SEND_FILE`: Edited message to queue after the rewind: {"text", "messageId"?, "attachments"?, "execution"?}; needs --edit-id and --apply

## `checkpoint`: Preview or rewind a question's files, conversation or both
Required: `--agent AGENT`, `--to-run TO_RUN`
- `--scope {files,conversation,both}`: What to rewind

## `undo`: Preview or undo one recorded rewind
Required: `--agent AGENT`, `--rewind-id REWIND_ID`
