#!/usr/bin/env python3
"""Step progress of the calling agent run, for providers without a to-do tool the runtime can wrap.

Claude and Codex runs report progress through their own to-do tools (Claude TaskCreate/TaskUpdate, Codex
update_plan), which the adapters wrap. Other providers, such as Antigravity, use this command: the agent lists
the steps of its current request and sends the whole list again whenever a step starts or finishes. The run's state keeps completed/total and the active step, which the chat and the Control Center
show. Only an agent run has progress; outside one this command fails.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from adapters.plan_progress import MAX_STEPS, plan_progress  # noqa: E402
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from screen import publish as screen_publish  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage import team_messages  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document, update_json  # noqa: E402

STATUSES = ("pending", "in_progress", "completed")
MAX_STEP_CHARACTERS = 500


def build_parser():
    parser = JsonArgumentParser(prog="progress.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("update", help="Replace this run's step list; send every step each time")
    add_project_argument(update)
    update.add_argument("--steps", required=True,
                        help='JSON array of {"step": TEXT, "status": "pending"|"in_progress"|"completed"}, in order')
    return parser


def parse_steps(text):
    try:
        steps = json.loads(text)
    except ValueError as error:
        raise ContractError("progress_steps_invalid", f"--steps is not JSON: {error}") from error
    if not isinstance(steps, list) or not 0 < len(steps) <= MAX_STEPS:
        raise ContractError("progress_steps_invalid", f"--steps must be a JSON array of 1 to {MAX_STEPS} steps")
    parsed = []
    for position, step in enumerate(steps, 1):
        if not isinstance(step, dict) or set(step) - {"step", "status"}:
            raise ContractError("progress_steps_invalid", f"Step {position} must be an object with only step and status")
        text, status = step.get("step"), step.get("status")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_STEP_CHARACTERS:
            raise ContractError("progress_steps_invalid", f"Step {position} needs step text of 1 to {MAX_STEP_CHARACTERS} characters")
        if status not in STATUSES:
            raise ContractError("progress_steps_invalid", f"Step {position} status must be one of {', '.join(STATUSES)}")
        parsed.append({"step": " ".join(text.split()), "status": status})
    return parsed


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime")
        identity = team_messages.caller(Path(binding["agentsRoot"]))
        if identity is None:
            raise ContractError("progress_caller_required", "Step progress belongs to an agent run; call it from inside one")
        steps = parse_steps(args.steps)
        event = plan_progress(steps, text_keys=("step",))
        progress = {"completed": event["completed"], "total": event["total"]}
        state_path = Path(identity["runDirectory"]) / "state.json"

        def record(value):
            value["planProgress"] = progress
            if event.get("current"):
                value["activity"] = event["current"]
        update_json(state_path, state_path.parent / ".state.lock", record)
        screen_publish.publish_quietly(path=state_path)
        emit({"schemaVersion": 1, "kind": "progress-result", "command": args.command, **progress,
              **({"current": event["current"]} if event.get("current") else {})}, sys.stdout)
        return 0
    except (ContractError, OSError, ValueError) as error:
        emit(error_document(getattr(error, "code", "progress_failed"), str(error)), sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
