#!/usr/bin/env python3
"""Manage provider-neutral resumable Agent execution and result persistence.

A thin CLI over runtime/runs: parse the arguments, call the runtime entry point, emit JSON. The script is
also a runs host (runtime/runs/host.py): the runtime modules receive it as `runtime` and read its names as
`runtime.<name>`, so callers and tests that patch this module keep working (see AGENTS.md).
"""

from __future__ import annotations

import os, sys
from pathlib import Path
from typing import Sequence

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from system import cache_bytecode
cache_bytecode()
from runs import host as run_host

# This module's globals become the host namespace; `_runtime` is its live view (formerly `_HostView()`).
_runtime = run_host.populate(globals(), Path(__file__))
_HostView = run_host.HostView
# Commands that change no run state, or run before a runtime exists, publish no screen snapshot.
SCREEN_SILENT = {"init", "location", "projects", "map-path", "rebind", "measure", "conversation-usage", "_standby", "_bootstrap"}


def main(argv: Sequence[str] | None = None) -> int:
    operation_token = _runtime.response_operation.set(None)
    args, platform_ready = None, False
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        if arguments and arguments[0] == "doctor":
            return _runtime.sandbox_diagnostics.main(arguments[1:])
        args = _runtime.parse_args(arguments)
        if not args.command.startswith("_"):
            _runtime.response_operation.set({"schemaVersion": 1, "provider": "agent-factory", "script": "exec.py", "action": args.command})
        _runtime.require_managed_platform()
        platform_ready = True
        if hasattr(args, "project_root") and args.command != "rebind":
            binding = _runtime.runtime_paths.resolve(args.project_root, create=args.command == "init" or (
                                                args.command == "docs-git" and args.docs_git_action == "apply"),
                                            home=args.runtime_home, project_id=args.project_id)
            os.environ["AGENT_FACTORY_HOME"] = binding["home"]
        if args.command in {"init", "location"}:
            _runtime.emit(binding)
            return 0
        if args.command == "docs-git":
            from storage import docs_git
            _runtime.emit(docs_git.act(args.docs_git_action, Path(binding["projectRoot"]),
                                       binding["runtimeRoot"] and Path(binding["runtimeRoot"]), args.mode))
            return 0
        if args.command == "map-path":
            _runtime.emit(_runtime.runtime_paths.map_evidence(args.project_root, args.path))
            return 0
        if args.command == "projects":
            _runtime.emit({"schemaVersion": 1, "kind": "runtime-projects", **_runtime.runtime_paths.registry(Path(binding["home"]))})
            return 0
        if args.command == "rebind":
            _runtime.emit(_runtime.runtime_paths.rebind(args.runtime_home, args.project_id, args.from_root, args.project_root))
            return 0
        if args.command == "measure":
            from execution.usage import compare_orchestration
            _runtime.emit(compare_orchestration(_runtime.safe_read_json(args.input), _runtime.safe_read_json))
            return 0
        if args.command == "handoff":
            from runs import handoff
            return handoff.command(_runtime, args)
        if args.command == "migrate":
            from execution.providers import migration as provider_migration
            _runtime.emit(provider_migration.migrate(sys.modules[__name__], args))
            return 0
        if args.command == "capabilities":
            _runtime.emit(_runtime.run_capabilities.describe(_runtime, args))
            return 0
        if args.command == "worktree":
            return _runtime.worktrees.command(sys.modules[__name__], args)
        if args.command == "goal":
            return _runtime.command_goal(args)
        if args.command == "permission":
            return _runtime.command_permission(args)
        if args.command == "changes":
            from execution.conversation import run_changes
            _runtime.emit(run_changes.command(_runtime, args))
            return 0
        if args.command == "extensions":
            from adapters.extensions import inventory as provider_extensions
            _runtime.emit(provider_extensions.command(_runtime, args))
            return 0
        if args.command == "intent":
            return _runtime.intents.command(_runtime, args)
        if args.command == "announce-tasks":
            from tasks import announcement as task_announcement
            _runtime.emit(task_announcement.prepare(sys.modules[__name__], args))
            return 0
        if args.command == "submit":
            _runtime.validate_submit_options(args)
            return _runtime.submit(args, True)
        if args.command == "send":
            return _runtime.submit(args, False)
        if args.command == "status":
            return _runtime.command_status(args)
        if args.command == "result":
            return _runtime.command_result(args)
        if args.command == "list":
            return _runtime.command_list(args)
        if args.command == "reset-conversation":
            return _runtime.command_reset_conversation(args)
        if args.command == "compact-conversation":
            from execution.conversation import compaction
            return compaction.command(_runtime, args)
        if args.command == "side-question":
            from execution.conversation import side_questions
            _runtime.emit(side_questions.ask(_runtime, args))
            return 0
        if args.command == "conversation-usage":
            from execution.conversation import usage_report
            _runtime.emit(usage_report.report(_runtime, args))
            return 0
        if args.command == "delete-task":
            from tasks import history as task_history
            _runtime.emit(task_history.delete(sys.modules[__name__], args))
            return 0
        if args.command == "delete-agent":
            from runs import deletion as agent_deletion
            _runtime.emit(agent_deletion.delete(sys.modules[__name__], args))
            return 0
        if args.command == "inbox":
            return _runtime.command_inbox(args)
        if args.command == "cancel":
            return _runtime.command_cancel(args)
        if args.command == "reconcile":
            return _runtime.command_reconcile(args)
        if args.command == "_worker":
            return _runtime.worker(args)
        if args.command == "_standby":
            from runs import handoff
            return handoff.prepare_standby(_runtime, args)
        if args.command == "_bootstrap":
            return _runtime.containment_bootstrap(args)
        raise _runtime.ContractError("invalid_command", "command is invalid")
    except _runtime.ContractError as error:
        _runtime.emit(_runtime.error_document(error.code, error.message))
        return 2
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        _runtime.emit(_runtime.error_document("runtime_failure", str(error)))
        return 1
    finally:
        _runtime.response_operation.reset(operation_token)
        if platform_ready and args.command not in SCREEN_SILENT and getattr(args, "project_root", None) is not None:
            # Rewrite the screen snapshots this command's state writes marked; never affects its result.
            _runtime.screen_publish.publish_quietly(args.project_root)


if __name__ == "__main__":
    raise SystemExit(main())
