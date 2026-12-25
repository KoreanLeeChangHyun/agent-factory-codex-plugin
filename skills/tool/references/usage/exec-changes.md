# `exec.py changes` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

## `changes`: Files one run changed, from its checkpoints, or one file's content before or after the run
Required: `--agent AGENT`, `--run-id RUN_ID`
- `--project-root PROJECT_ROOT`
- `--runtime-home RUNTIME_HOME`
- `--project-id PROJECT_ID`
- `--path PATH`: Repository path of one changed file; with --side returns its content
- `--side {before,after}`: The file's content before the run or after it (now, while it runs)
- `--hunks`: With --path: the run's change to that file as hunks
- `--review {accept,revert}`: With --path: the Human keeps the run's change to that file (or --hunk) or takes it back; a revert that overlaps a later change writes nothing and returns the conflict
- `--hunk HUNK`: With --review: the index of one hunk from --hunks
