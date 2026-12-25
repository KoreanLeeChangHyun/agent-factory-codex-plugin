# `background.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `heal`: Advance each loop whose driver may be gone (at most every 15 seconds per loop) through loop.py heal

## `sweep`: Settle each active loop whose current child already ended or lost its worker through loop.py sweep

## `reports`: Queue each due workflow report and background continuation for the session that dispatched the work

## `reservations`: Queue each due owner reservation for its owner; let one more than a day overdue go

## `helpers`: Helper numbers of every owner from the loop records; with --agent, that owner's children from the run records (read-only, no lease)
- `--agent AGENT`: Owner session whose children to list
