#!/usr/bin/env python3
"""Screen snapshots for the extension (refactoring unit P8): refresh them, write a history page, or show one.

`conversations` (single-uiux H) prints an agent's earlier conversations with their requests, for the chat's
conversation list; it writes no snapshot. `sessions` prints every Main session as the Agent sidebar and its restore
list show it (runtime/screen/sessions.py).

The plugin writes the snapshots under the project's runtime directory (`screen/`) whenever a command, a run worker
or a loop driver changes state; the extension only reads them. `refresh` rewrites the ones that are missing or
stale (after a reconnect, or when no snapshot exists yet). Contract: runtime/contracts/screen.py.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from contracts import screen as contract  # noqa: E402
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from screen import history, publish, store  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import AGENT_ID, emit, error_document  # noqa: E402

_REVISION = re.compile(r"[0-9a-f]{1,64}")


def build_parser():
    parser = JsonArgumentParser(prog="screen.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    refresh = commands.add_parser("refresh", help="Rewrite the missing or stale snapshots and print what was written")
    add_project_argument(refresh)
    refresh.add_argument("--agent", action="append", help="Refresh only this agent's snapshot (repeatable); "
                                                          "the project and catalog snapshots are always checked")
    refresh.add_argument("--force", action="store_true", help="Rewrite even the snapshots that are current")
    refresh.add_argument("--project-only", action="store_true",
                         help="Check only the project-wide snapshots (project, catalog, tasks), no agent snapshot; "
                              "pending change marks are still published")
    page = commands.add_parser("history", help="Write one page of an agent's conversation and print its path")
    add_project_argument(page)
    page.add_argument("--agent", required=True)
    page.add_argument("--before", help="Run ID the page ends before (the `page.next` of the previous page); "
                                       "omitted for the newest page")
    page.add_argument("--limit", type=int, default=history.DEFAULT_LIMIT, help="Runs per page")
    page.add_argument("--all", action="store_true", help="Every selected run in one page (no --limit)")
    page.add_argument("--conversation", help="Only the finished runs of this conversation: current, none or its ID "
                                             "(omitted: every run)")
    listed = commands.add_parser("conversations", help="Print an agent's earlier conversations with each finished "
                                                       "run's request (no snapshot is written)")
    add_project_argument(listed)
    listed.add_argument("--agent", required=True)
    listed_sessions = commands.add_parser("sessions", help="Print every Main session's run count, state, last activity, "
                                                           "first requests and working helpers for the Agent sidebar")
    add_project_argument(listed_sessions)
    listed_sessions.add_argument("--part", action="store_true",
                                 help="Print only what a reader holding the --known entries lacks: every listed agent ID "
                                      "in order with the entries it does not hold (screen-sessions-part), or "
                                      "screen-sessions-unchanged when it holds exactly this list")
    listed_sessions.add_argument("--known", action="append", default=None, metavar="AGENT=REVISION",
                                 help="With --part, an entry the reader holds and its revision; repeatable")
    asked = commands.add_parser("runs", help="Print runs, latest runs and sessions as the extension reads them "
                                               "(runtime/screen/runs.py)")
    add_project_argument(asked)
    asked.add_argument("--run", action="append", default=[], metavar="AGENT/RUN", help="A run (repeatable)")
    asked.add_argument("--latest", action="append", default=[], metavar="AGENT", help="An agent's newest run (repeatable)")
    asked.add_argument("--session", action="append", default=[], metavar="AGENT", help="An agent's session (repeatable)")
    asked.add_argument("--loop-state", action="append", default=[], metavar="WORKER/LOOP",
                       help="A task loop's state file path (repeatable)")
    asked.add_argument("--card", action="store_true", help="Add each run's card evidence (receipt, error, report beginning)")
    asked.add_argument("--request", action="store_true", help="Add each run's request text")
    asked.add_argument("--result", action="store_true", help="Add each run's report text")
    asked.add_argument("--files", action="store_true", help="Add each run's record files")
    asked.add_argument("--loop", action="store_true", help="Add the task loop each run's task binding names")
    found = commands.add_parser("find-runs", help="Find the runs carrying message references or engine reports")
    add_project_argument(found)
    found.add_argument("--agent", action="append", default=[], help="A Main session to search, in order (repeatable)")
    found.add_argument("--message", action="append", default=[], help="A message reference ID (repeatable)")
    found.add_argument("--report-parent", action="append", default=[], help="An owner run an engine report continues (repeatable)")
    logs = commands.add_parser("log-catalog", help="Print every run with its state, receipt, request and result "
                                                    "for the run-log screens (runtime/screen/run_logs.py)")
    add_project_argument(logs)
    logs.add_argument("--analysis", action="store_true", help="Add each run's read skills and documents")
    records = commands.add_parser("log-records", help="Print the log sources of runs for the run-log screens")
    add_project_argument(records)
    records.add_argument("--run", action="append", default=[], metavar="AGENT/RUN", help="A run (repeatable)")
    records.add_argument("--search", help="Pre-select lines that contain this text (case-insensitive)")
    records.add_argument("--event", help="Pre-select lines whose event contains this text (case-insensitive)")
    records.add_argument("--errors-only", action="store_true", help="Pre-select lines that can be errors")
    records.add_argument("--low-level", action="store_true", help="Include the provider wire transcript's lines")
    referenced = commands.add_parser("log-requests", help="Print the runs whose request names a chat message reference")
    add_project_argument(referenced)
    referenced.add_argument("--reference", required=True, help="The chat message reference ID")
    show = commands.add_parser("show", help="Print one snapshot (for events, the lines after --after)")
    add_project_argument(show)
    show.add_argument("--kind", required=True, choices=contract.KINDS)
    show.add_argument("--agent", help="Agent ID for the agent, history and events kinds")
    show.add_argument("--run-id", help="Run ID for the events kind")
    show.add_argument("--after", type=int, default=0, help="Show events with a larger seq")
    return parser


def _run_logs(args, location):
    """The run-log screens' reads (`log-catalog`, `log-records`, `log-requests`)."""
    from screen import run_logs  # Imported by the commands that use it (performance D1: CLI start).
    try:
        if args.command == "log-catalog":
            return run_logs.logs_catalog(location, analysis=args.analysis)
        if args.command == "log-requests":
            return run_logs.requests(location, args.reference)
        selected = [tuple(value.split("/", 1)) for value in args.run]
        if any(len(run) != 2 for run in selected):
            raise ValueError("--run must be AGENT/RUN")
        selection = run_logs.Selection(search=args.search, event=args.event, errors_only=args.errors_only,
                                       low_level=args.low_level)
        return run_logs.logs_records(location, selected, selection)
    except run_logs.Unsafe as error:
        raise ContractError("runtime_path_unsafe", run_logs.UNSAFE) from error
    except ValueError as error:
        raise ContractError("invalid_arguments", str(error)) from error


def _known_sessions(args) -> dict[str, str] | None:
    """The entries a `sessions --part` reader holds (agent → revision); None for a full list."""
    if args.known and not args.part:
        raise ContractError("invalid_arguments", "--known requires --part")
    if not args.part:
        return None
    known: dict[str, str] = {}
    for value in args.known or []:
        agent_id, separator, revision = value.partition("=")
        if not separator or not AGENT_ID.fullmatch(agent_id) or not _REVISION.fullmatch(revision) or agent_id in known:
            raise ContractError("invalid_arguments", f"--known must be a distinct AGENT=REVISION: {value}")
        known[agent_id] = revision
    return known


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
        root = Path(binding["projectRoot"])
        if args.command == "refresh":
            emit(publish.refresh(root, agents=[] if args.project_only else args.agent, force=args.force))
        elif args.command == "runs":
            from screen import runs
            emit(runs.runs(root, runs_asked=args.run, latest=args.latest, sessions=args.session, loop_states=args.loop_state,
                           with_card=args.card, request=args.request, result=args.result, with_files=args.files,
                           loop=args.loop))
        elif args.command == "find-runs":
            from screen import runs
            emit(runs.find_runs(root, agents=args.agent, messages=args.message, report_parents=args.report_parent))
        elif args.command in {"log-catalog", "log-records", "log-requests"}:
            emit(_run_logs(args, store.locate(root)))
        elif args.command == "history":
            emit(publish.history_page(root, args.agent, before=args.before, limit=None if args.all else args.limit,
                                      conversation=args.conversation))
        elif args.command == "sessions":
            from screen import sessions
            emit(sessions.sessions(root, known=_known_sessions(args)))
        elif args.command == "conversations":
            emit(history.conversation_requests(store.locate(root), args.agent))
        else:
            if args.kind in {"agent", "history", "events"} and not args.agent:
                raise ContractError("invalid_arguments", f"--agent is required for the {args.kind} kind")
            if args.kind == "events" and not args.run_id:
                raise ContractError("invalid_arguments", "--run-id is required for the events kind")
            emit(publish.show(root, args.kind, agent_id=args.agent, run_id=args.run_id, after=args.after))
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError) as error:
        emit(error_document("runtime_failure", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
