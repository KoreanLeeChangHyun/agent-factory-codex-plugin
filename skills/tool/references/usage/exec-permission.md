# `exec.py permission` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

## `permission`: Record the Human's answer to a run's open permission request
Required: `--agent AGENT`, `--run-id RUN_ID`, `--request-id REQUEST_ID`, `--decision {allow,deny,always,acceptEdits,default,keepPlanning,answer,decline}`
- `--project-root PROJECT_ROOT`
- `--runtime-home RUNTIME_HOME`
- `--project-id PROJECT_ID`
- `--message MESSAGE`: Reason for a denial or the plan change the Human asks for
- `--answers ANSWERS`: JSON object of a question request's answers: question id to a list of answers
