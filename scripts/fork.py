#!/usr/bin/env python3
"""Fork an agent's conversation at one of its finished runs into a new agent.

The new agent copies the source agent's settings. Its first run continues from the end of the chosen run in a
forked provider session (Claude `--fork-session`, Codex `thread/fork`); a provider without session forking gets
the conversation up to that run as text. The source agent and its session never change. Send the new agent its
first request with `exec.py send`. Without `--agent` the plugin names the new agent (`main-<uuid>`, unit P10, K11).
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from execution.conversation import fork as conversation_fork  # noqa: E402
from execution.cli import JsonArgumentParser, add_project_argument  # noqa: E402
from storage import paths as runtime_paths  # noqa: E402
from storage.errors import ContractError  # noqa: E402
from storage.files import emit, error_document  # noqa: E402
from system.containment import now  # noqa: E402


def build_parser():
    parser = JsonArgumentParser(prog="fork.py", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create a new agent that continues another agent's conversation from one run")
    add_project_argument(create)
    create.add_argument("--from-agent", required=True, help="Source agent ID")
    create.add_argument("--from-run", required=True, help="Source run ID; the fork includes this run and everything before it")
    create.add_argument("--agent", help="New agent ID; omitted, the plugin creates one")
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
        project_root = args.project_root.resolve()
        binding = runtime_paths.resolve(project_root, home=args.runtime_home, project_id=args.project_id)
        if not binding["registered"]:
            raise ContractError("project_uninitialized", "project has no registered runtime")
        result = conversation_fork.create(Path(binding["agentsRoot"]), project_root, args.from_agent, args.from_run,
                                          args.agent or f"main-{uuid.uuid4()}", now())
        emit({"schemaVersion": 1, "kind": "fork-result", **result}, sys.stdout)
        return 0
    except (ContractError, OSError, ValueError) as error:
        emit(error_document(getattr(error, "code", "fork_failed"), str(error)), sys.stdout)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
