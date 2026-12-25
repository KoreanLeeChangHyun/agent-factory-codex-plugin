"""The runs host: the namespace that runtime functions receive as `runtime`.

Runs-layer functions (and the task, loop and owner services built on them) take a host as their first
argument and read every shared name from it as `runtime.<name>` at call time. A host is the namespace of one
module: `populate(namespace, script)` fills it with the names below and binds the domain functions to a live
view of that same namespace. So a name patched on that module is observed by every function bound there.

- `scripts/exec.py` is one host: its CLI, and the historical patch point of callers and tests.
- `create()` makes a standalone host for runtime callers that must not import a script, such as the loop
  engine (`tasks/loop`). Runtime packages never import `scripts` (design-workspace-architecture).

Task-layer services are reached through the host as `runtime.task_modes` and the other `LAZY_MODULES`,
loaded on first use, because runs (layer 6) may not import tasks (layer 7).
"""

from __future__ import annotations

# Standard modules stay reachable as `runtime.<module>` for existing callers and tests.
import argparse, contextlib, hashlib, json, os, queue, re, signal, stat, subprocess, sys, threading, time, uuid
from functools import partial
from pathlib import Path
from typing import Any, Callable, IO, Iterator, Sequence

SCHEMA_VERSION = "0.1.0"
AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ROLE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
DISPATCH_ID = re.compile(r"^dispatch-[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
# Constants owned by runtime modules, re-exported under their historical names.
from execution.cli import ACTORS, HUMAN_APPROVAL_POLICIES
from execution.policy import SANDBOXES
from storage.files import VALID_ROLES
from system.transport import MAX_REQUEST_BYTES, MAX_EVENT_BYTES, MAX_EVENTS_BYTES, MAX_STDERR_BYTES
from contracts.receipts import CHANGED_PATH_PATTERN, MAX_RECEIPT_BYTES, CAPABILITY_OUTCOMES
from contracts.capabilities import MAX_CAPABILITY_BINDING_BYTES, CAPABILITY_ID, AUTHORITY_KINDS
from system.containment import (
    PROCESS_TERM_TIMEOUT, PROCESS_KILL_TIMEOUT, CONTAINMENT_START_TIMEOUT, CONTAINMENT_QUERY_TIMEOUT, SYSTEMD_UNIT,
    SYSTEMD_DESCRIPTION_PREFIX, SYSTEMD_REQUIRED_OPTIONS, ENVIRONMENT_NAME, CGROUP_ROOT,
)
from system import sandbox as sandbox_diagnostics
from execution.context import lessons as lesson_capture
from storage.files import response_operation
from execution import policy as execution_policy
from storage.errors import ContractError
from execution.usage import UsageAccumulator, record_attempt
from system import portable
from system import containment as process_containment
from system.containment import (
    require_managed_platform, now, parse_time, linux_boot_id, linux_process_identity, process_identity,
    process_identity_status, systemd_command as _systemd_command, systemd_environment_supported,
    cgroup_v2_available, systemd_manager_usable, create_systemd_environment_file, systemd_unit_name,
    validate_containment, systemd_cgroup_populated, query_systemd_containment, wait_containment_empty,
    containment_is_empty, request_containment_stop, force_containment_stop, containment_bootstrap,
    spawn_contained_process, release_contained_process, abort_contained_process,
)
from storage import files as runtime_storage
from storage.files import (
    emit, error_document, validate_id, resolve_project_root, ensure_directory,
    reject_symlink, atomic_write, find_project_anchor, atomic_write_json,
    safe_read_bytes, safe_read_json, agent_root, agent_directory, run_directory,
    file_lock, update_json, role_path, read_request, new_run_id, session_file,
    dispatch_reservation_file, state_file,
)
from contracts import capabilities as capability_contracts, status as run_status
from contracts.capabilities import validate_capability_bindings, read_capability_bindings, safe_read_caller_file
from contracts import receipts as receipt_contracts
from contracts.receipts import receipt_schema_document, validate_receipt, publish_structured_receipt
from system import transport as process_transport
from execution.prompts import build_prompt, build_prompt_parts
from system.transport import (
    AttemptFailure, build_codex_command,
    response_schema_document, inline_result, validate_terminal_result, publish_terminal_result,
    structured_receipt, work_outcome,
    stderr_reports_sandbox_unavailable, process_exit_failure,
    missing_result_failure, result_publication_failure, append_bounded,
    EventLogWriter, append_event, read_process_lines, stream_stderr, process_group_exists,
    terminate_attempt_group, terminate_verified_group,
)
from storage.public_state import public_state as project_public_state
from runs import attempt as run_attempt
from runs import worker as run_worker
from runs import capabilities as run_capabilities
from runs import commands as run_commands
from runs import heartbeat as run_heartbeat
from runs import launch as run_launch
from runs import records as run_records
from runs import submit as run_submit
from execution import requests as execution_requests
from execution import intents
from execution.cli import (
    JsonArgumentParser, add_project_argument, add_request_arguments, parse_args,
    validate_submit_options,
)

# Diagnostic/refusal paths must load even where runtime imports cannot.
if sys.platform in portable.SUPPORTED_PLATFORMS:
    from execution import worktrees
    import adapters
    from storage import paths as runtime_paths
    from execution import images as image_input


def public_state(state: dict[str, Any]) -> dict[str, Any]:
    # Live count of this run's error captures the project does not hold yet. They never gate
    # completion; a later run that may write the project records them.
    return {**project_public_state(state), "pendingLessons": lesson_capture.pending_count(state)}


LAZY_MODULES = {
    # Lazy compatibility exports for existing Python integrations. Execution
    # itself accesses providers only through adapters.
    "native_codex": "adapters.codex.transport",
    "execution_preflight": "adapters.codex.preflight",
    "runtime_permissions": "adapters.codex.policy",
    # Task-layer services the runs package reaches through this host: runs may not import tasks.
    "task_modes": "tasks.modes",
    "task_binding": "tasks.binding",
    "task_announcement": "tasks.announcement",
    "task_allocation": "tasks.allocation",
    "task_workspaces": "tasks.workspaces",
    "task_model_candidates": "tasks.models.candidates",
    "task_model_settings": "tasks.models.settings",
    # The queue ledger (layer 8): a refused send of a queue batch is recorded there (refactoring unit P10, K2).
    "queue_sends": "owners.queue.sends",
    # Team context of a run (execution/context/team.py): the project rooms and the outbox relay (layer 8, unit P5).
    "owner_rooms": "owners.rooms",
    "performer_outbox": "owners.outbox",
    # Work Unit rules (layer 8) for `exec.py worktree`: branch name, check, merge preview, default-branch evidence (unit P15).
    "work_units": "owners.work_units",
    # Screen snapshots (layer 9): entry points publish what their state writes marked (refactoring unit P8).
    "screen_publish": "screen.publish",
}

# Domain functions that take the host first; `populate` binds each to the host's view.
BOUND = {
    "submit": run_submit.submit,
    "Heartbeat": run_heartbeat.Heartbeat,
    "create_run": run_records.create_run,
    "create_session": run_records.create_session,
    "load_session": run_records.load_session,
    "require_agent": run_records.require_agent,
    "managed_parent_identity": run_records.managed_parent_identity,
    "require_current_parent_conversation": run_records.require_current_parent_conversation,
    "validate_state_containment_fields": run_records.validate_state_containment_fields,
    "_validate_state_containment": run_records._validate_state_containment,
    "find_run": run_records.find_run,
    "iter_agent_directories": run_records.iter_agent_directories,
    "iter_run_states": run_records.iter_run_states,
    "_launch_systemd_worker": run_launch._launch_systemd_worker,
    "_launch_fallback_worker": run_launch._launch_fallback_worker,
    "spawn_worker": run_launch.spawn_worker,
    "pid_alive": run_launch.pid_alive,
    "cancel_requested": run_attempt.cancel_requested,
    "run_codex_attempt": run_attempt.run_codex_attempt,
    "capture_lesson": run_worker.capture_lesson,
    "mark_terminal": run_worker.mark_terminal,
    "worker": run_worker.worker,
    "command_status": run_commands.command_status,
    "command_result": run_commands.command_result,
    "command_list": run_commands.command_list,
    "command_reset_conversation": run_commands.command_reset_conversation,
    "command_inbox": run_commands.command_inbox,
    "command_cancel": run_commands.command_cancel,
    "heartbeat_stale": run_commands.heartbeat_stale,
    "event_stream_has_start_marker": run_commands.event_stream_has_start_marker,
    "durably_never_started": run_commands.durably_never_started,
    "command_reconcile": run_commands.command_reconcile,
    "request_native_pause": run_commands.request_native_pause,
    "record_goal_uncertainty": run_commands.record_goal_uncertainty,
    "wait_native_pause": run_commands.wait_native_pause,
    "command_goal": run_commands.command_goal,
    "command_permission": run_commands.command_permission,
    "resolve_execution_policy": execution_requests.resolve_execution_policy,
    "resolve_human_approval_policy": execution_requests.resolve_human_approval_policy,
    "requested_execution": execution_requests.requested_execution,
}

# The installed exec.py of this plugin copy: workers and standby processes are started through it.
EXEC_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "exec.py"


class HostView:
    """Live view of one host namespace, read at call time.

    Later definitions and test patches applied to the host module are observed without importing it again.
    A missing name goes to the namespace's module-level `__getattr__` (lazily loaded modules), as attribute
    access on the module itself would.
    """
    __slots__ = ("_namespace",)

    def __init__(self, namespace: dict[str, Any]) -> None:
        object.__setattr__(self, "_namespace", namespace)

    def __getattr__(self, name):
        namespace = object.__getattribute__(self, "_namespace")
        try:
            return namespace[name]
        except KeyError:
            pass
        fallback = namespace.get("__getattr__")
        if fallback is None:
            raise AttributeError(name)
        return fallback(name)


def lazy_module(name: str):
    """A LAZY_MODULES entry, imported on first use; the module-level `__getattr__` of every host."""
    import importlib
    if name in LAZY_MODULES:
        return importlib.import_module(LAZY_MODULES[name])
    raise AttributeError(name)


_MACHINERY = {"BOUND", "EXEC_SCRIPT", "HostView", "lazy_module", "populate", "create", "_MACHINERY", "_SHARED"}
# Every other global of this module is a host name, shared by value.
_SHARED = {name: value for name, value in globals().items() if not name.startswith("__") and name not in _MACHINERY}


def populate(namespace: dict[str, Any], script: Path | str = EXEC_SCRIPT) -> HostView:
    """Fill `namespace` (a module's globals) with the runs host names and return its live view.

    `script` is the exec.py this host starts workers through (`SCRIPT_PATH`). The domain functions in BOUND are
    bound to the returned view, and `__getattr__` serves LAZY_MODULES, so the module behaves as the host.
    """
    script_path = Path(script).resolve()
    namespace.update(_SHARED)
    namespace.update(
        SCRIPT_PATH=script_path, PLUGIN_ROOT=script_path.parents[1],
        PROMPTS=script_path.parents[1] / "skills" / "agent" / "prompt",
        # Read by runtime modules as runtime.ACTIVE_STATES / TERMINAL_STATES; each host owns its sets.
        ACTIVE_STATES=set(run_status.RUN_ACTIVE), TERMINAL_STATES=set(run_status.RUN_TERMINAL),
        __getattr__=lazy_module,
    )
    view = HostView(namespace)
    namespace.update({name: partial(function, view) for name, function in BOUND.items()})
    return view


def create(script: Path | str = EXEC_SCRIPT):
    """A new standalone runs host module, for runtime callers that must not import scripts/exec.py."""
    import types
    module = types.ModuleType("agent_factory_runs_host", "Standalone runs host (runtime/runs/host.py).")
    populate(module.__dict__, script)
    return module
