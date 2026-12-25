"""The loop host: the namespace the loop engine's functions receive as `host`.

The loop engine (`tasks/loop/`) is a set of functions that take the host first and read every engine name
through it at call time: other engine functions (`host.reconcile_loop`), tunables
(`host.INTEGRATION_WAIT_ATTEMPTS`), the exec client class (`host.AgentRuntime`), the runs host (`host.runs`)
and the owner services (`host.team`, `host.control_center`). `populate(namespace, ...)` fills one module's
globals with these names, bound to a live view of that namespace, so a name patched on that module is observed
by the whole engine, as with the runs host (`runs/host.py`).

- `scripts/loop.py` is one host: its CLI, and the patch point of callers and tests.
- `create(...)` makes a standalone one for a runtime caller.

Public entry points (each takes the parsed loop.py arguments, as `argparse.Namespace`, and returns the JSON
document the CLI prints): `start_loop`, `status_loop`, `reconcile_loop`, `drive_loop`, `heal_loop`,
`sweep_loop`, `recover_receipt`, `skip_loop`, `close_loop`, `stop_task`, `refresh_progress`,
`extend_revisions`, `answer_decision`, `steer_loop`, `revise_loop`, `retry_preparation`, `review_draft` and
`handoff_loop`; `execute(args)` runs one of them by `args.command` with the driver follow-up the CLI applies.
"""

from __future__ import annotations

# Standard and runtime modules the engine namespace has always exposed (`loop.time`, `loop.subprocess`, ...).
import argparse, contextlib, copy, hashlib, json, os, subprocess, sys, time, uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Sequence

from contracts import status as run_status
from runs import host as run_host
from tasks import progress as loop_progress
from tasks.modes import WORK_PROFILES, check_designer_model
from tasks.loop import assignment, client, commands, driver, failures, handoff, reconcile, start, state
from tasks.loop.failures import (
    RETRY_EXHAUSTED_ERROR, DRIVER_ONLY_ERRORS, FAILURE_CLASSES, PRESERVED_INTEGRATION_ERRORS, RETIRED_FAILURE_CODES,
    SETTLEABLE_ERRORS, failure_class, settle_key, settleable,
)

SCHEMA_VERSION = "0.1.0"
CHILD_TERMINAL = run_status.RUN_TERMINAL
RECEIPT_RECOVERY_ERRORS = {
    "receipt_missing", "receipt_format_invalid", "receipt_path_contract_invalid",
}
LEGACY_PATH_CONTRACT_ERRORS = {
    "changedPaths must be bounded relative paths",
    "changedPaths must contain only project-root-relative paths",
}
# A failed Verification returns to Work at most this many times per task before a Human decides.
DEFAULT_MAX_REVISIONS = 3
# Reading a run's status has no side effect, so a transient failure is retried; a dispatch never is.
STATUS_READ_ATTEMPTS = 3
STATUS_READ_BACKOFF_SECONDS = 0.5
TRANSIENT_READ_ERRORS = {"child_runtime_failure", "runtime_failure"}
# A driver stops after this many consecutive failures of one transient code instead of retrying forever, so the
# screen shows an error and `heal` can take over. With the 2..30 s backoff below that is about 3.5 minutes plus
# each read's own retries and 30 s timeout, roughly five minutes (Human approval 2026-11-16: "10회, 약 5분";
# observed 2026-11-15: 568 silent retries over 4.7 hours after a plugin update removed the driver's copy).
TRANSIENT_RETRY_LIMIT = 10
# Tail of a failed child's redacted stderr kept in driver.log, enough for a traceback's last frames.
CHILD_STDERR_LOG_CHARS = 2000
# How often the driver asks exec to reconcile a child whose worker may have died.
STALE_CHECK_SECONDS = 30.0
# The driver's reconcile cycle. While a loop only waits for a running child, a write to the loop's or the child's
# state file wakes the driver at once (`system.watch`); both files are still compared every cycle, so a missed
# notification is seen within one cycle. Without a watch the driver reconciles every cycle as before.
RECONCILE_SECONDS = 2.0
# One bounded wait budget per task, retained across driver restarts/reconcile.
INTEGRATION_WAIT_ATTEMPTS = 150
INTEGRATION_WAIT_ERRORS = {"task_target_busy", "task_workspace_busy", "lock_busy"}


def retryable_error(error: BaseException) -> bool:
    """Whether a failed reconcile may run again on the same durable graph instead of stopping the loop for good.

    Coded waits and transient reads qualify, and so does a host file read that failed without a runtime code
    (OSError, ValueError): a permission or ownership change or a torn file that settles by itself. Observed
    2026-12-20: a helper left registry.json group-readable for minutes ("registry file must be private") and four
    loops stopped with `driver_error` while their Work runs kept going. A code bug (KeyError, TypeError) is not
    retried, and a dispatch is never repeated because reconcile first observes the accepted dispatch identity.
    """
    code = getattr(error, "code", None)
    if code is None:
        return isinstance(error, (OSError, ValueError)) and not isinstance(error, subprocess.SubprocessError)
    return code in INTEGRATION_WAIT_ERRORS | TRANSIENT_READ_ERRORS | {"dispatch_status_unavailable"}
# Human-invoked commands that return a stopped loop to `active`.
RESUMING_COMMANDS = {"recover-receipt", "extend-revisions", "answer", "steer", "revise", "retry-preparation", "handoff", "restart"}
# Commands after which an active loop must have a driver; one is launched only when none holds the driver lock.
DRIVER_ENSURING_COMMANDS = RESUMING_COMMANDS | {"reconcile", "skip"}
# A handoff waits this long for a cancelled Work run to end before the new session may write.
HANDOFF_STOP_POLLS = 30
HANDOFF_STOP_POLL_SECONDS = 0.5
# Private systemd EnvironmentFile kept beside the loop so Restart=on-failure can reread it.
DRIVER_ENVIRONMENT_FILE = "driver.env"
DRAFT_REVIEW_DECISIONS = ("accepted", "changes-requested", "discarded")

# The installed loop.py of this plugin copy: a driver is started, and restarted after a plugin update, through it.
LOOP_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "loop.py"

# Engine functions that take the host first, by module; `populate` binds each to the host's view.
BOUND = {
    "client": (
        "log_child_failure",
    ),
    "state": (
        "publish_progress", "publish_screen", "save_loop_state", "supervise", "refresh_progress", "loop_directory", "state_path",
        "read_state", "upgrade_execution_policy", "public_state", "write_request",
    ),
    "assignment": (
        "validate_assignments", "prepare_dispatch", "complete_pending_dispatch", "dispatch", "work_isolation",
    ),
    "start": (
        "start_loop", "resolve_role_models", "record_model_recommendations", "accept_loop", "start_loop_captured",
        "_start_loop_captured", "retry_origin",
    ),
    "reconcile": (
        "verification_request", "revision_request", "receipt_recovery_request", "recover_receipt",
        "prepare_receipt_recovery", "automatic_receipt_recovery", "preserve_integration", "finish_workflow_task",
        "review_draft", "reconcile_loop", "hold_for_review", "review_workspace", "end_cancelled_child",
    ),
    "commands": (
        "retry_preparation", "check_follow_up_profile", "steer_loop", "revise_loop", "resume_decision",
        "answer_decision", "extend_revisions", "status_loop", "skip_loop", "stop_task", "close_loop", "execute",
        "restart_loop", "status_many",
    ),
    "handoff": (
        "handoff_bundle", "handoff_loop",
    ),
    "driver": (
        "settle_stale_child", "drive_loop", "waits_for_child", "await_change", "replace_driver", "stop_retrying",
        "stop_on_error", "driverless",
        "heal_loop", "sweep_loop", "driver_running", "ensure_driver", "launch_driver", "settle_ended_child",
    ),
}
# Engine functions that need no host; shared as they are.
PLAIN = {
    "client": (
        "installed_script",
    ),
    "state": (
        "now", "role_model_options", "observed_task_status", "revision_pause", "assigned_agent",
    ),
    "driver": (
        "driver_command", "open_watch", "waited_files", "status_hint", "wait_basis",
    ),
}
_MODULES = {"client": client, "state": state, "assignment": assignment, "start": start, "reconcile": reconcile,
            "commands": commands, "handoff": handoff, "driver": driver}
_MACHINERY = {"BOUND", "PLAIN", "populate", "create", "service_loader", "assignment", "client", "commands", "driver",
              "failures", "handoff", "reconcile", "start", "state", "run_host", "partial"}
# Every other global of this module is an engine name, shared by value.
_SHARED = {name: value for name, value in globals().items()
           if not name.startswith("_") and name not in _MACHINERY}


def service_loader(services: dict[str, Any]):
    """The host's module-level `__getattr__`: a service given as a module name is imported on first use."""
    def load(name: str):
        if name not in services:
            raise AttributeError(name)
        value = services[name]
        if isinstance(value, str):
            import importlib
            value = importlib.import_module(value)
        return value
    return load


def populate(namespace: dict[str, Any], *, runs: Any, services: dict[str, Any], script: Path | str = LOOP_SCRIPT):
    """Fill `namespace` (a module's globals) with the loop engine and return its live view.

    - `runs`: the runs host the engine reads exec-layer names from (`runs.host.create()`); stored as `runs`.
    - `services`: the owner services `team` and `control_center`, as modules or module names, and optionally
      `screen` (`screen.publish`), which rewrites the screen snapshots after each loop state write. The tasks
      layer may not import them, so the caller supplies them; names are imported on first use.
    - `script`: the loop.py a driver runs (`LOOP_SCRIPT`).
    """
    namespace.update(_SHARED)
    view = run_host.HostView(namespace)
    namespace.update(runs=runs, LOOP_SCRIPT=Path(script).resolve(), __getattr__=service_loader(dict(services)))
    for module, names in PLAIN.items():
        namespace.update({name: getattr(_MODULES[module], name) for name in names})
    for module, names in BOUND.items():
        namespace.update({name: partial(getattr(_MODULES[module], name), view) for name in names})
    # The exec client reads the host through its class, so instances made by the engine or by callers see it.
    namespace["AgentRuntime"] = type("AgentRuntime", (client.AgentRuntime,), {
        "host": view, "__module__": namespace.get("__name__", __name__), "__doc__": client.AgentRuntime.__doc__})
    return view


def create(*, runs: Any = None, services: dict[str, Any], script: Path | str = LOOP_SCRIPT):
    """A new standalone loop host module; `runs` defaults to a new runs host."""
    import types
    module = types.ModuleType("agent_factory_loop_host", "Standalone loop host (runtime/tasks/loop/host.py).")
    populate(module.__dict__, runs=run_host.create() if runs is None else runs, services=services, script=script)
    return module
