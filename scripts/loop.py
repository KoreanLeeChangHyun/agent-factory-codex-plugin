#!/usr/bin/env python3
"""Orchestrate the Agent Factory Work/Verification loop.

A thin CLI over runtime/tasks/loop: parse the arguments, call the engine entry point, emit JSON. The script is
also a loop host (tasks/loop/host.py): the engine reads its names as `host.<name>` at call time, so callers and
tests that patch this module keep working. Its runs host (`runs`) comes from runtime/runs/host.py; the script
never imports exec.py.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from runs import host as run_host
from execution.cli import CommandParsers, JsonArgumentParser, parse_command
from tasks.loop import host as loop_host
from tasks.modes import WORK_PROFILES

# Owner and screen services the engine reaches through the host (`host.team`); the tasks layer may not import them.
SERVICES = {"team": "owners.team", "control_center": "owners.control_center", "screen": "screen.publish"}
# This module's globals become the loop host and `_host` is its live view; LOOP_SCRIPT is this file.
_host = loop_host.populate(globals(), runs=run_host.create(), services=SERVICES, script=Path(__file__))


def build_parser(only: str | None = None) -> JsonArgumentParser:
    """The loop.py parser; with `only`, the other commands' parsers are not built (`execution.cli.parse_command`)."""
    parser = _host.runs.JsonArgumentParser(prog="loop.py")
    commands = parser.add_subparsers(dest="command", required=True, action=CommandParsers, only=only)
    start = commands.add_parser("start")
    _host.runs.add_project_argument(start)
    start.add_argument("--task-list-file", type=Path, help="Announced task list; omitted for an orchestrator brief, which becomes a single runtime-derived task")
    start.add_argument("--task-id", help="Selected task in --task-list-file")
    start.add_argument("--allocation-file", type=Path, help="Optional schemaVersion 1 allocation evidence for a single brief; stored in its taskBinding, selects no model or authority")
    start.add_argument("--model-catalog-file", type=Path,
                       help="Host-supplied modelCatalog JSON; with allocation taskType the runtime records a detected-model recommendation and applies it only when no Work model is specified")
    start.add_argument("--request-file", type=Path, required=True)
    start.add_argument("--acceptance-id", help="Explicit idempotency key for the same initial acceptance; distinct keys or new brief starts are distinct tasks even for identical text")
    start.add_argument("--workspace-file", type=Path, help="Captured code/shared/read-only plan with exact repositories, target branches and integration check argv arrays")
    start.add_argument("--work-isolation", action=argparse.BooleanOptionalAction, default=None,
                       help="Work isolation toggle; inherited from the managed Main run when captured there. On requires --workspace-file "
                            "(code or read-only), defaults targets to each repository's current branch and preserves unmergeable branches without a Human wait")
    start.add_argument("--work-agent", required=True)
    start.add_argument("--requested-by", choices=("human",),
                       help="Recorded sender when the Human sent this request directly (control center); omitted for Main dispatch")
    start.add_argument("--task-mode", choices=("work", "plan-work", "work-verification", "plan-work-verification"), default="work-verification")
    start.add_argument("--verification-agent")
    start.add_argument("--codex", default="codex")
    _host.runs.execution_policy.add_policy_arguments(start)
    start.add_argument("--model")
    for role in ("work", "verification"):
        start.add_argument("--" + role + "-model")
        start.add_argument("--" + role + "-provider", choices=("codex", "claude", "antigravity"))
        start.add_argument("--" + role + "-execution-policy-file", type=Path, help="Exact captured role policy; preserves sandbox independently from Human approval")
        start.add_argument("--" + role + "-human-approval-policy", choices=("bypass", "required"))
        start.add_argument("--" + role + "-reasoning-effort", choices=("none", "low", "medium", "high", "xhigh", "max"))
        start.add_argument("--" + role + "-fast", action=argparse.BooleanOptionalAction, default=None)
        start.add_argument("--" + role + "-execution-mode", choices=("cli-default", "workspace-write", "danger-full-access", "bypass"))
        start.add_argument("--" + role + "-model-reason",
                           help="Why this registered candidate fits the task; required when the role's candidates are chosen by Main")
    start.add_argument("--work-image-need", choices=("image-tool", "code-drawing", "none"),
                       help="image-tool: the task needs an image-generation tool (availability recorded, never inferred from a provider name); "
                            "code-drawing: SVG, Canvas or CSS drawn in code, which needs no image tool")
    start.add_argument("--work-profile", choices=WORK_PROFILES,
                       help="Work profile Main chose (work = Expert, workLight = Worker, explore = Explorer, scribe = Scribe, designer = Designer, OpenAI or Google models only); selects no model or permission")
    start.add_argument("--work-capability-binding-file", type=Path)
    start.add_argument("--verification-capability-binding-file", type=Path)
    start.add_argument("--max-revisions", type=int, default=_host.DEFAULT_MAX_REVISIONS,
                       help="Work revisions per task after failed Verification before the loop stops for a Human decision; 0 is unlimited")
    start.add_argument("--receipt-recovery", choices=("auto", "manual"), default="auto",
                       help="auto gives Work one repair turn for an allowlisted receipt failure; manual stops for recover-receipt")
    start.add_argument("--retry-of", metavar="WORK_AGENT/LOOP_ID",
                       help="This Main's failed loop whose task this loop takes over; the chat then shows that failure as handed over")
    for name in ("status", "heal", "sweep", "reconcile", "recover-receipt", "skip", "drive", "close", "stop-task", "refresh-progress", "extend-revisions", "answer", "steer", "revise", "retry-preparation", "review", "handoff", "restart", "workspace"):
        command = commands.add_parser(name)
        _host.runs.add_project_argument(command)
        if name in {"heal", "sweep", "reconcile", "recover-receipt", "drive", "extend-revisions"}:
            _host.runs.execution_policy.add_policy_arguments(command)
        command.add_argument("--work-agent", required=True)
        command.add_argument("--loop-id", required=True)
        if name in {"skip", "close", "stop-task", "extend-revisions", "answer", "steer", "revise", "retry-preparation", "review", "handoff", "restart", "workspace"}:
            command.add_argument("--actor", choices=_host.runs.ACTORS, required=True)
            command.add_argument("--authorization-reference", required=True)
            command.add_argument("--decision-evidence", required=True)
        if name == "answer":
            response = command.add_mutually_exclusive_group(required=True)
            response.add_argument("--response-file", type=Path, help="Exact decision identity and Human answer JSON")
            response.add_argument("--response-json", help="Inline exact decision identity and Human answer JSON")
        if name == "steer":
            command.add_argument("--task-id", required=True)
            command.add_argument("--run-id", required=True)
            command.add_argument("--message", required=True, help="Authorized in-scope addition, delivered at the next safe Work turn boundary")
        if name == "revise":
            command.add_argument("--workflow-id", required=True)
            command.add_argument("--task-id", required=True)
            command.add_argument("--run-id", required=True, help="Latest ended Work run of this exact task")
            command.add_argument("--message", required=True, help="Only the authorized correction, problem and acceptance checks; preserves original scope and authority")
        if name in {"steer", "revise"}:
            command.add_argument("--work-profile", choices=WORK_PROFILES,
                                 help="Work profile this follow-up needs; required for actor main and must equal the loop's profile, "
                                      "otherwise start a new loop with that profile")
        if name == "retry-preparation":
            command.add_argument("--task-id", required=True)
        if name == "stop-task":
            command.add_argument("--workflow-id", required=True)
            command.add_argument("--task-id", required=True)
        if name == "review":
            command.add_argument("--decision", choices=_host.DRAFT_REVIEW_DECISIONS, required=True,
                                 help="Optional Human decision on a legacy pending Scribe draft review; records only, never commits or reverts files")
            command.add_argument("--note", help="The Human's requested changes or reason")
        if name == "workspace":
            command.add_argument("--action", choices=("merge", "discard"), required=True,
                                 help="The Human merges an owner's isolated helper worktree into its target branch (a conflict "
                                      "stops with the files listed) or discards the worktree and its runtime-made branch")
        if name == "handoff":
            command.add_argument("--to-agent", required=True, help="New Work session that takes over the current and remaining tasks")
            command.add_argument("--to-model", required=True, help="Exact model of the new session; its provider must differ or the model must change")
            command.add_argument("--to-reasoning-effort", choices=("none", "low", "medium", "high", "xhigh", "max"))
            command.add_argument("--to-fast", action=argparse.BooleanOptionalAction, default=None)
            command.add_argument("--reason", help="Why the task moves, recorded in the handoff bundle")
            command.add_argument("--trigger", choices=("human", "quota"), default="human",
                                 help="quota: the provider's usage limit ran out; Main may then hand off to another provider itself")
        if name == "extend-revisions":
            command.add_argument("--additional", type=int, default=1,
                                 help="Further Work revisions the Human authorizes after the limit stopped the loop")
    # `status` of several loops in one process (helper-ux HP L19); each entry is one loop's status document or error.
    status_many = commands.add_parser("status-many")
    _host.runs.add_project_argument(status_many)
    status_many.add_argument("--loop", action="append", required=True, help="WORK_AGENT/LOOP_ID; repeat for each loop")
    # Read-only team views for Control Center and Main; they schedule nothing and accept no work.
    team_roster = commands.add_parser("team-roster", help="Workers with availability, current, queued, waiting and failed tasks")
    team_candidates = commands.add_parser("team-candidates", help="Existing workers that fit a new task and every exclusion reason; Main still decides")
    team_history = commands.add_parser("team-history", help="One worker's tasks with every run's exact request, result and receipt")
    from execution.cli import add_read_page_arguments
    for command in (team_roster, team_candidates, team_history):
        _host.runs.add_project_argument(command)
        add_read_page_arguments(command)
    team_candidates.add_argument("--role", choices=("work", "verification"), required=True)
    team_candidates.add_argument("--provider")
    team_candidates.add_argument("--model", help="Exact model; workers are compared one by one, never merged by model name")
    team_candidates.add_argument("--reasoning-effort", choices=("none", "low", "medium", "high", "xhigh", "max"))
    team_candidates.add_argument("--fast", action=argparse.BooleanOptionalAction, default=None)
    team_candidates.add_argument("--work-profile", choices=WORK_PROFILES)
    team_candidates.add_argument("--human-approval-policy", choices=("required", "bypass"))
    team_candidates.add_argument("--sandbox")
    team_history.add_argument("--agent", required=True)
    team_history.add_argument("--parent-agent", help="Owning Main agent of the selected task")
    team_history.add_argument("--workflow-id")
    team_history.add_argument("--task-id")
    return parser


def team_roster(args):
    from owners import team
    return team.roster(_host.runs, _host.runs.resolve_project_root(args.project_root))


def team_candidates(args):
    from owners import team
    requirements = {"role": args.role, "provider": args.provider, "model": args.model,
                    "reasoningEffort": args.reasoning_effort, "fast": args.fast, "workProfile": args.work_profile,
                    "humanApprovalPolicy": args.human_approval_policy, "sandbox": args.sandbox}
    return team.candidates(_host.runs, _host.runs.resolve_project_root(args.project_root),
                           {key: value for key, value in requirements.items() if value is not None})


def team_history(args):
    from owners import team
    return team.history(_host.runs, _host.runs.resolve_project_root(args.project_root), args.agent,
                        workflow_id=args.workflow_id, task_id=args.task_id, parent_agent=args.parent_agent)


TEAM_COMMANDS = {"team-roster": team_roster, "team-candidates": team_candidates, "team-history": team_history}


def emit(value: dict[str, Any]) -> None:
    _host.runs.emit(value)


def main(argv: Sequence[str] | None = None) -> int:
    runs = _host.runs
    operation_token = runs.response_operation.set(None)
    try:
        args = parse_command(build_parser, argv)
        runs.response_operation.set({"schemaVersion": 1, "provider": "agent-factory", "script": "loop.py", "action": args.command})
        runs.require_managed_platform()
        runs.runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if args.command in TEAM_COMMANDS:
            result = TEAM_COMMANDS[args.command](args)
            # Lossless Unicode pages (--offset/--length/--revision) like exec.py status; whole JSON otherwise.
            from runs import commands as run_commands
            run_commands.emit_read_page(runs, args, result)
            return 0
        emit(_host.execute(args))
        return 0
    except runs.ContractError as error:
        emit(runs.error_document(error.code, error.message))
        return 2
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        emit(runs.error_document("runtime_failure", str(error)))
        return 1
    finally:
        runs.response_operation.reset(operation_token)


if __name__ == "__main__":
    raise SystemExit(main())
