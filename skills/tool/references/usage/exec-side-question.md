# `exec.py side-question` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

## `side-question`: Answer a side question (/btw) or a one-line recap (/recap) from the conversation so far, without tools and without adding to the conversation; works while a run is active
Required: `--agent AGENT`
- `--project-root PROJECT_ROOT`
- `--runtime-home RUNTIME_HOME`
- `--project-id PROJECT_ID`
- `--question QUESTION`: The side question; omitted with --recap
- `--recap`: A one-line summary of the session (at most 400 characters)
