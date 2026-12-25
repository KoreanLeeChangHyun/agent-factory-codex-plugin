"""Argument parser and option validation for the public exec.py CLI."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Callable, Sequence

from execution import policy as execution_policy
from contracts.modes import TASK_MODES, WORK_PROFILES
from storage.errors import ContractError

ACTORS = ("main", "human")
HUMAN_APPROVAL_POLICIES = ("required", "bypass")


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ContractError("invalid_arguments", message)


class _SkippedParser:
    """Stands for a command parser this parse does not need: every call on it does nothing and returns it."""

    def __getattr__(self, name):
        return lambda *args, **kwargs: self


class CommandParsers(argparse._SubParsersAction):
    """Command sub-parsers that build only the parser of `only` when it is given (performance O).

    Every CLI call starts a new process and parses one command, so building the parsers of all the others (hundreds of
    arguments, each formatting its help) only costs time. `built` tells whether `only` was among the commands; when it
    was not, `parse_command` builds every parser so the answer (unknown command, help) is the one the full parser gives.
    """

    def __init__(self, *args, only: str | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.only, self.built = only, False

    def add_parser(self, name, **kwargs):
        if self.only is not None and name != self.only:
            return _SkippedParser()
        self.built = self.built or name == self.only
        return super().add_parser(name, **kwargs)


def parse_command(build: Callable[[str | None], argparse.ArgumentParser], argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse `argv` (argparse's own default when None) with `build(only)`, a parser whose commands are `CommandParsers`.

    Only the parser of the command named first is built; when there is none, or it is not a command, every parser is.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and not arguments[0].startswith("-"):
        parser = build(arguments[0])
        if any(isinstance(action, CommandParsers) and action.built for action in parser._actions):
            return parser.parse_args(arguments)
    return build(None).parse_args(arguments)


def add_project_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--runtime-home", type=Path)
    parser.add_argument("--project-id")


def add_read_page_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--field", help="Select a JSON Pointer before paging; strings are returned verbatim")
    parser.add_argument("--offset", type=int, help="Zero-based Unicode character offset (enables paging)")
    parser.add_argument("--length", type=int, help="Characters per page, default 4000; no total document limit")
    parser.add_argument("--revision", help="Require the SHA-256 returned by the first page; changed data fails closed")


def add_request_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--intent-answer", help="Explicit question binding JSON (agentId, requestId, questionId, revision); carries no approval")
    parser.add_argument("--task-workspace-file", type=Path, help="Runtime-owned task Work Unit binding captured by loop.py")
    parser.add_argument("--task-list-file", type=Path)
    parser.add_argument("--task-id")
    context = parser.add_mutually_exclusive_group()
    context.add_argument("--document-context-file", type=Path, help="Explicit per-request document query, scope, required sources and selections JSON; does not grant authority")
    context.add_argument("--document-context-json", help="Inline versioned document, lesson and run evidence selections; does not grant authority")
    request = parser.add_mutually_exclusive_group()
    request.add_argument("--request-file", type=Path)
    request.add_argument("--message")
    request.add_argument(
        "--input-file", type=Path,
        help="versioned agent-input JSON with sibling, file-backed images",
    )
    parser.add_argument("--actor", choices=ACTORS, default="main")
    parser.add_argument(
        "--human-approval-policy", choices=HUMAN_APPROVAL_POLICIES,
        help="Main delegation approval policy; omitted sends preserve the session policy",
    )
    parser.add_argument("--task-mode", choices=TASK_MODES, help="Captured execution route; new Main requests default to orchestrate")
    parser.add_argument("--work-profile", choices=WORK_PROFILES, help="Work profile Main chose (work = Expert, workLight = Worker, explore = Explorer, scribe = Scribe, designer = Designer); selects no model or permission")
    parser.add_argument("--model")
    parser.add_argument("--provider", choices=("codex", "claude", "antigravity"))
    parser.add_argument("--reasoning-effort", choices=("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"))
    parser.add_argument("--agent-permissions", help="Captured Human-selected role permission overrides as JSON")
    parser.add_argument("--agent-models", help="Captured Human-selected role model settings as JSON; a role may list candidates for Main to choose from")
    parser.add_argument("--work-isolation", choices=("on", "off"), help="Captured Human-selected Work isolation toggle; on requires AI-chosen task Work Units for delegated Work")
    parser.add_argument("--permission-mode", choices=("default", "acceptEdits", "plan", "auto", "bypassPermissions"),
                        help="Captured Human-selected Claude Code permission mode of the chat; managed child runs inherit their parent's")
    parser.add_argument("--output-style", help="The chat's Claude Code output style (default, Explanatory, a custom style); managed child runs inherit their parent's")
    parser.add_argument("--fast", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--goal-mode", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--goal-objective", help="Native persisted nonempty objective; omitted on send preserves the existing objective")
    parser.add_argument(
        "--receipt-request-hash",
        help="SHA-256 identity the role receipt must bind (defaults to this run request)",
    )
    parser.add_argument(
        "--response-contract", type=int, choices=(1, 2),
        help="Work response contract: 1 = the Agent writes receipt.json, 2 = receipt fields in the structured "
             "final output (default where the provider attaches the schema to the final turn)",
    )
    parser.add_argument(
        "--verified-work-run-id",
        help="exact Work run checked by a Verification Agent (required for Verification runs)",
    )
    parser.add_argument("--dispatch-id", help="optional idempotency key: dispatch-[A-Za-z0-9][A-Za-z0-9._:-]{0,127}; generated when omitted; reuse the same key only for recovery of the same request")
    parser.add_argument("--handoff-experiment", action="store_true", help="Opt a newly created Main experiment into two-session handoff; never resets an existing conversation")
    parser.add_argument("--handoff-preparation-for", help="Main-owned read preparation for an opted-in experiment; grants no response or task-assignment authority")
    parser.add_argument(
        "--capability-binding-file", type=Path,
        help="strict Agent capability/authority/effects binding to preserve in this run",
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return parse_command(build_parser, argv)


def build_parser(only: str | None = None) -> JsonArgumentParser:
    """The exec.py parser; with `only`, the other commands' parsers are not built."""
    parser = JsonArgumentParser(prog="exec.py")
    commands = parser.add_subparsers(dest="command", required=True, action=CommandParsers, only=only)

    for name in ("init", "location", "projects", "rebind", "map-path"):
        location_parser = commands.add_parser(name)
        add_project_argument(location_parser)
        if name == "map-path":
            location_parser.add_argument("--path", type=Path, required=True)
        if name == "rebind":
            location_parser.add_argument("--from-root", type=Path, required=True)

    docs_git_parser = commands.add_parser("docs-git", help="Report or prepare Git handling of the managed docs/ tree")
    add_project_argument(docs_git_parser)
    docs_git_parser.add_argument("docs_git_action", choices=("status", "apply", "unignore", "init", "untrack"),
                                 help="unignore removes the reported project rule that ignores docs/ in project mode; "
                                      "init creates the project repository when none exists; untrack removes the "
                                      "reported tracked-but-ignored docs files from the index, keeping them on disk")
    docs_git_parser.add_argument("--mode", choices=("project", "separate", "local"),
                                 help="apply: docs in the project repository, its own repository, or local only")

    commands.add_parser("doctor", help="Inspect host sandbox prerequisites; use doctor --help for options")

    intent_parser = commands.add_parser("intent", help="Persist request understanding, linked questions and completion evidence")
    intent_commands = intent_parser.add_subparsers(dest="intent_action", required=True)
    for name in ("show", "update", "ask", "check"):
        intent_command = intent_commands.add_parser(name)
        add_project_argument(intent_command)
        intent_command.add_argument("--agent", required=True)
        intent_command.add_argument("--request-id", required=name != "show")
        if name != "show":
            intent_command.add_argument("--run-id", required=True, help="Current captured Main run providing provenance")
            intent_command.add_argument("--expected-revision", required=True, type=int)
            intent_command.add_argument("--input-file", required=True, type=Path)

    announcement_parser = commands.add_parser("announce-tasks", help="Prepare one Main-owned task list for presentation and dispatch")
    add_project_argument(announcement_parser)
    announcement_parser.add_argument("--task-list-file", type=Path, required=True)

    submit_parser = commands.add_parser("submit")
    add_project_argument(submit_parser)
    add_request_arguments(submit_parser)
    submit_parser.add_argument("--agent", required=True)
    submit_parser.add_argument("--role", required=True)
    submit_parser.add_argument("--codex", default="codex")
    submit_parser.add_argument("--claude", default="claude")
    submit_parser.add_argument("--agy", default="agy")
    execution_policy.add_policy_arguments(submit_parser)
    submit_parser.add_argument("--heartbeat-interval", type=float, default=5.0)
    submit_parser.add_argument("--heartbeat-timeout", type=float, default=20.0)
    submit_parser.add_argument("--start-timeout", type=float, default=0.0)
    submit_parser.add_argument("--turn-timeout", type=float, default=0.0)
    submit_parser.add_argument("--max-attempts", type=int, default=2)

    send_parser = commands.add_parser("send")
    add_project_argument(send_parser)
    add_request_arguments(send_parser)
    send_parser.add_argument("--agent", required=True)
    send_parser.add_argument("--codex")
    send_parser.add_argument("--provider-move-reference",
                             help="Source of the Human decision (e.g. message:<id>) to move an idle Main conversation to --model's "
                                  "provider in this same send; the move is returned when the run is refused")
    execution_policy.add_policy_arguments(send_parser)

    for name in ("status", "result", "cancel"):
        command_parser = commands.add_parser(name)
        add_project_argument(command_parser)
        command_parser.add_argument("--agent", required=True)
        if name == "status":
            # Without either, the agent's run lifecycle and allowed actions (kind agent-status, unit P9).
            identity = command_parser.add_mutually_exclusive_group()
            identity.add_argument("--run-id", help="Omit it and --dispatch-id to report the agent's active run, open decision, "
                                                   "Goal wait and allowed actions (kind agent-status)")
            identity.add_argument("--dispatch-id")
            command_parser.add_argument("--document", choices=("state", "request", "result", "receipt", "capability", "loop", "trace", "trace-error", "events", "provider-events"),
                                        help="Read a document as lossless Unicode text pages (default page: 4000 characters)")
            add_read_page_arguments(command_parser)
        else:
            command_parser.add_argument("--run-id", required=True)
        if name == "result":
            command_parser.add_argument("--ack", action="store_true")

    capability_parser = commands.add_parser("capabilities")
    add_project_argument(capability_parser)
    capability_parser.add_argument("--codex")
    capability_parser.add_argument("--claude", default="claude")
    capability_parser.add_argument("--agy", default="agy")
    capability_parser.add_argument("--provider", choices=("codex", "claude", "antigravity"))
    capability_parser.add_argument("--model")
    capability_parser.add_argument("--agent")

    measurement_parser = commands.add_parser("measure", help="Compare same-input orchestration observations without launching models")
    measurement_parser.add_argument("--input", type=Path, required=True, help="JSON cases with original input, completion criteria and before/after messages and run state paths")

    handoff_parser = commands.add_parser("handoff", help="Inspect or control an explicitly opted-in Main handoff experiment; launches no sessions")
    add_project_argument(handoff_parser)
    handoff_parser.add_argument("--agent", required=True)
    handoff_parser.add_argument("action", choices=("status", "configure", "ready", "switch", "event"))
    handoff_parser.add_argument("--input", type=Path)
    add_read_page_arguments(handoff_parser)

    migrate_parser = commands.add_parser("migrate", help="Move an idle Main conversation to a model on another provider; the next send starts the new provider session with the recorded conversation")
    add_project_argument(migrate_parser)
    migrate_parser.add_argument("--agent", required=True)
    migrate_parser.add_argument("--to-model", required=True, help="Model on the target provider")
    migrate_parser.add_argument("--reasoning-effort", help="Reasoning effort for the new provider session")
    migrate_parser.add_argument("--authorization-reference", required=True, help="Source of the Human decision, e.g. message:<id>")

    permission_parser = commands.add_parser("permission", help="Record the Human's answer to a run's open permission request")
    add_project_argument(permission_parser)
    permission_parser.add_argument("--agent", required=True)
    permission_parser.add_argument("--run-id", required=True)
    permission_parser.add_argument("--request-id", required=True)
    permission_parser.add_argument("--decision", required=True,
                                   choices=("allow", "deny", "always", "acceptEdits", "default", "keepPlanning", "answer", "decline"))
    permission_parser.add_argument("--message", help="Reason for a denial or the plan change the Human asks for")
    permission_parser.add_argument("--answers", help="JSON object of a question request's answers: question id to a list of answers")

    changes_parser = commands.add_parser("changes", help="Files one run changed, from its checkpoints, or one file's content before or after the run")
    add_project_argument(changes_parser)
    changes_parser.add_argument("--agent", required=True)
    changes_parser.add_argument("--run-id", required=True)
    changes_parser.add_argument("--path", help="Repository path of one changed file; with --side returns its content")
    changes_parser.add_argument("--side", choices=("before", "after"), help="The file's content before the run or after it (now, while it runs)")
    changes_parser.add_argument("--hunks", action="store_true", help="With --path: the run's change to that file as hunks")
    changes_parser.add_argument("--review", choices=("accept", "revert"),
                                help="With --path: the Human keeps the run's change to that file (or --hunk) or takes it back; "
                                     "a revert that overlaps a later change writes nothing and returns the conflict")
    changes_parser.add_argument("--hunk", type=int, help="With --review: the index of one hunk from --hunks")

    from execution.providers import extensions as provider_extensions
    provider_extensions.add_parser(commands, add_project_argument)

    goal_parser = commands.add_parser("goal")
    add_project_argument(goal_parser)
    goal_parser.add_argument("--agent", required=True)
    goal_parser.add_argument("action", choices=("get", "refresh", "pause", "cancel", "clear", "disable", "resume", "reopen"))

    worktree_parser = commands.add_parser("worktree", help="Manage a conversation's isolated Git worktree")
    add_project_argument(worktree_parser)
    worktree_parser.add_argument("--agent", required=True)
    worktree_parser.add_argument("action", choices=("status", "create", "merge", "repositories", "branch", "merge-preview"))
    worktree_parser.add_argument("--changes", choices=("reject", "keep", "copy"), default="reject")
    worktree_parser.add_argument("--path", type=Path)
    worktree_parser.add_argument("--repository", type=Path)
    worktree_parser.add_argument("--name")
    worktree_parser.add_argument("--branch")
    worktree_parser.add_argument("--base")
    worktree_parser.add_argument("--target")
    worktree_parser.add_argument("--codex", default="codex")
    worktree_parser.add_argument("--claude", default="claude")
    worktree_parser.add_argument("--agy", default="agy")
    worktree_parser.add_argument("--model")
    worktree_parser.add_argument("--human-approval-policy", choices=HUMAN_APPROVAL_POLICIES)
    execution_policy.add_policy_arguments(worktree_parser)

    list_parser = commands.add_parser("list")
    add_project_argument(list_parser)
    add_read_page_arguments(list_parser)
    list_parser.add_argument("--known-revision", help="The list revision the caller holds; when it is still current "
                             "only an agent-list-unchanged answer is printed")
    list_parser.add_argument("--part", action="store_true", help="Print only the records of the --agent sessions, with "
                             "the whole list's revision and watch (agent-list-part); unchanged when none is named and "
                             "--known-revision is current")
    list_parser.add_argument("--agent", action="append", dest="part_agents", default=None,
                             help="With --part, an agent whose session record to print; repeatable")

    reset_parser = commands.add_parser(
        "reset-conversation",
        help="Start a fresh provider conversation while preserving the Agent and run history",
    )
    add_project_argument(reset_parser)
    reset_parser.add_argument("--agent", required=True)

    compact_parser = commands.add_parser(
        "compact-conversation",
        help="Compact an idle Agent's provider conversation in place; it keeps its session and the gist of the conversation",
    )
    add_project_argument(compact_parser)
    compact_parser.add_argument("--agent", required=True)
    compact_parser.add_argument("--instructions", help="Optional summary focus, as `/compact [instructions]` (providers that take it)")

    side_parser = commands.add_parser("side-question", help="Answer a side question (/btw) or a one-line recap (/recap) from the conversation "
                                      "so far, without tools and without adding to the conversation; works while a run is active")
    add_project_argument(side_parser)
    side_parser.add_argument("--agent", required=True)
    side_parser.add_argument("--question", help="The side question; omitted with --recap")
    side_parser.add_argument("--recap", action="store_true", help="A one-line summary of the session (at most 400 characters)")

    usage_parser = commands.add_parser("conversation-usage", help="One conversation's reported tokens and cost by answer, "
                                       "by helper and in total, as `/cost` shows them (design-main-chat 32.4)")
    add_project_argument(usage_parser)
    usage_parser.add_argument("--agent", required=True)
    usage_parser.add_argument("--conversation", help="Another conversation of the agent; default its current one")

    delete_parser = commands.add_parser("delete-task", help="Physically delete one ended task's private runtime history")
    add_project_argument(delete_parser)
    delete_parser.add_argument("--main-agent", required=True)
    delete_parser.add_argument("--workflow-id", required=True)
    delete_parser.add_argument("--task-id", required=True)
    delete_parser.add_argument("--actor", choices=("human",), required=True)
    delete_parser.add_argument("--authorization-reference", required=True)

    agent_delete_parser = commands.add_parser("delete-agent", help="Permanently delete one inactive Main agent's private runtime records")
    add_project_argument(agent_delete_parser)
    agent_delete_parser.add_argument("--agent", required=True)
    agent_delete_parser.add_argument("--actor", choices=("human",), required=True)
    agent_delete_parser.add_argument("--authorization-reference", required=True)
    agent_delete_parser.add_argument("--with-tasks", action="store_true",
                                     help="Also delete the ended task histories this Main dispatched")
    agent_delete_parser.add_argument("--preview", action="store_true",
                                     help="Check deletability and count dispatched tasks without deleting")

    inbox_parser = commands.add_parser("inbox")
    add_project_argument(inbox_parser)
    inbox_parser.add_argument("--agent")
    inbox_parser.add_argument("--ack", action="store_true")

    reconcile_parser = commands.add_parser("reconcile")
    add_project_argument(reconcile_parser)
    reconcile_parser.add_argument("--agent")


    worker_parser = commands.add_parser("_worker", help=argparse.SUPPRESS)
    add_project_argument(worker_parser)
    worker_parser.add_argument("--agent", required=True)
    worker_parser.add_argument("--run-id", required=True)

    standby_parser = commands.add_parser("_standby", help=argparse.SUPPRESS)
    add_project_argument(standby_parser)
    standby_parser.add_argument("--agent", required=True)
    standby_parser.add_argument("--standby-id", required=True)

    bootstrap_parser = commands.add_parser("_bootstrap", help=argparse.SUPPRESS)
    bootstrap_parser.add_argument("--ready-fd", required=True, type=int)
    bootstrap_parser.add_argument("--release-fd", required=True, type=int)
    bootstrap_parser.add_argument("target", nargs=argparse.REMAINDER)

    return parser


def validate_submit_options(args: argparse.Namespace) -> None:
    positive = {
        "heartbeat interval": args.heartbeat_interval,
        "heartbeat timeout": args.heartbeat_timeout,
    }
    for label, value in positive.items():
        if value <= 0:
            raise ContractError("invalid_timeout", f"{label} must be positive")
    if args.heartbeat_timeout <= args.heartbeat_interval:
        raise ContractError(
            "invalid_timeout", "heartbeat timeout must exceed heartbeat interval"
        )
    if args.max_attempts < 1 or args.max_attempts > 10:
        raise ContractError("invalid_attempts", "max attempts must be between 1 and 10")
