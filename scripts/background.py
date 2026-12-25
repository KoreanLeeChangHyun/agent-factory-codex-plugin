#!/usr/bin/env python3
"""Background judgements of a project (refactoring unit P12): loop heal and sweep, result reports, owner reservations
and helper numbers.

The caller's timer (the extension host, or any scheduler) only decides when to call; the plugin decides what is due.
Each job is idempotent and runs under one project lease: a call while another job of the project runs answers
`busy` and changes nothing. No process stays behind. The last outcome of each job is published in the project
snapshot's companion file `screen/project-background.json` (performance H), without rewriting the project snapshot.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document  # noqa: E402
from tasks import helpers  # noqa: E402

JOBS = {
    "heal": "Advance each loop whose driver may be gone (at most every 15 seconds per loop) through loop.py heal",
    "sweep": "Settle each active loop whose current child already ended or lost its worker through loop.py sweep",
    "reports": "Queue each due workflow report and background continuation for the session that dispatched the work",
    "reservations": "Queue each due owner reservation for its owner; let one more than a day overdue go",
}


def build_parser():
    parser = JsonArgumentParser(prog="background.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in JOBS.items():
        add_project_argument(commands.add_parser(name, help=text))
    numbers = commands.add_parser("helpers", help="Helper numbers of every owner from the loop records; with --agent, "
                                                  "that owner's children from the run records (read-only, no lease)")
    add_project_argument(numbers)
    numbers.add_argument("--agent", help="Owner session whose children to list")
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        binding = runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
        if args.command == "helpers":
            emit({"kind": "background-helpers", "schemaVersion": helpers.SCHEMA_VERSION,
                  **helpers.view(Path(binding["agentsRoot"]), args.agent)})
            return 0
        # The jobs' modules load only for a job: `helpers` is read for every chat (performance N).
        from owners import reports
        from screen import publish
        result = reports.run(binding, args.command)
        if result["status"] == "done":
            publish.publish_quietly(binding["projectRoot"])
        emit(result)
        return 0
    except ContractError as error:
        emit(error_document(error.code, error.message))
        return 2
    except (OSError, ValueError) as error:
        emit(error_document("runtime_failure", str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
