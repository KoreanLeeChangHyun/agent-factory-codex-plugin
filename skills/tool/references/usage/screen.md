# `screen.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `refresh`: Rewrite the missing or stale snapshots and print what was written
- `--agent AGENT`: Refresh only this agent's snapshot (repeatable); the project and catalog snapshots are always checked
- `--force`: Rewrite even the snapshots that are current
- `--project-only`: Check only the project-wide snapshots (project, catalog, tasks), no agent snapshot; pending change marks are still published

## `history`: Write one page of an agent's conversation and print its path
Required: `--agent AGENT`
- `--before BEFORE`: Run ID the page ends before (the `page.next` of the previous page); omitted for the newest page
- `--limit LIMIT`: Runs per page
- `--all`: Every selected run in one page (no --limit)
- `--conversation CONVERSATION`: Only the finished runs of this conversation: current, none or its ID (omitted: every run)

## `conversations`: Print an agent's earlier conversations with each finished run's request (no snapshot is written)
Required: `--agent AGENT`

## `sessions`: Print every Main session's run count, state, last activity, first requests and working helpers for the Agent sidebar
- `--part`: Print only what a reader holding the --known entries lacks: every listed agent ID in order with the entries it does not hold (screen-sessions-part), or screen-sessions-unchanged when it holds exactly this list
- `--known AGENT=REVISION`: With --part, an entry the reader holds and its revision; repeatable

## `runs`: Print runs, latest runs and sessions as the extension reads them (runtime/screen/runs.py)
- `--run AGENT/RUN`: A run (repeatable)
- `--latest AGENT`: An agent's newest run (repeatable)
- `--session AGENT`: An agent's session (repeatable)
- `--loop-state WORKER/LOOP`: A task loop's state file path (repeatable)
- `--card`: Add each run's card evidence (receipt, error, report beginning)
- `--request`: Add each run's request text
- `--result`: Add each run's report text
- `--files`: Add each run's record files
- `--loop`: Add the task loop each run's task binding names

## `find-runs`: Find the runs carrying message references or engine reports
- `--agent AGENT`: A Main session to search, in order (repeatable)
- `--message MESSAGE`: A message reference ID (repeatable)
- `--report-parent REPORT_PARENT`: An owner run an engine report continues (repeatable)

## `log-catalog`: Print every run with its state, receipt, request and result for the run-log screens (runtime/screen/run_logs.py)
- `--analysis`: Add each run's read skills and documents

## `log-records`: Print the log sources of runs for the run-log screens
- `--run AGENT/RUN`: A run (repeatable)
- `--search SEARCH`: Pre-select lines that contain this text (case-insensitive)
- `--event EVENT`: Pre-select lines whose event contains this text (case-insensitive)
- `--errors-only`: Pre-select lines that can be errors
- `--low-level`: Include the provider wire transcript's lines

## `log-requests`: Print the runs whose request names a chat message reference
Required: `--reference REFERENCE`

## `show`: Print one snapshot (for events, the lines after --after)
Required: `--kind {agent,events,history,project,catalog,tasks}`
- `--agent AGENT`: Agent ID for the agent, history and events kinds
- `--run-id RUN_ID`: Run ID for the events kind
- `--after AFTER`: Show events with a larger seq
