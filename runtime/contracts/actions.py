"""Allowed actions: their names, shape and reason codes (refactoring unit P9, K1, K3, K14, K20).

The plugin owns the state, so it also decides what may be done with it. Each target a screen shows (a run, a decision,
a question, a task, the agent) carries `actions.<name>`, either `{"allowed": true}` or
`{"allowed": false, "reason": "<code>"}`. A command checks the same verdict, computed by the same function, at the moment
it runs and refuses with the verdict's reason as its error `code` (`require`), so a screen and a command never judge the
same state differently (docs/skills/design-plugin-extension-boundary, "허용 동작").

A screen localizes `reason` and draws nothing else from it. An action a target does not list is blocked; unknown names are
ignored. Reasons reuse the commands' existing error codes where one exists.
"""
from __future__ import annotations

from typing import Any, Mapping

from storage.errors import ContractError

NAMES = ("canAnswer", "canApprove", "canCancel", "canStop", "canDelete", "canWithdraw", "canEdit", "canFork",
         "canReset", "canCompact", "canGoal", "canRename", "canAddOwner", "canHandoff",
         # Unit P13: closing an owner session; helper-ux HP: closing an orphaned task question.
         "canClose",
         # helper-ux HP (L17): starting a failed task again (`loop.py restart`).
         "canRestart")
# The command a Human instruction to a worker applies (`loop.py steer|revise|start`), carried by a task's actions.
WORKER_COMMANDS = ("steer", "revise", "start")

# Why an action is blocked. A screen localizes these codes; commands raise them as their error `code`.
REASONS = {
    # Runs
    "run_terminal": "the run already ended, or a live task loop holds its decision",
    # Decisions and questions
    "decision_answered": "a later message in the conversation already answered this decision",
    "decision_not_open": "the run is not waiting for a decision",
    "decision_not_approval": "the decision asks for an answer, not an approval",
    "decision_irreversible": "the response names irreversible operations; reply and name the ones you approve",
    "decision_stale": "the task loop is no longer waiting for this decision",
    "intent_stale": "the question belongs to an earlier conversation or request revision",
    "intent_answer_conflict": "the question already has an answer",
    "intent_invalid": "the request the question belongs to is closed",
    # Queue ledger inputs (unit P10)
    "queue_item_dispatching": "the input already left with a batch that is being sent",
    "queue_item_started": "a run already took the input",
    "queue_item_withdrawn": "the input was already withdrawn",
    # Goal
    "goal_role_invalid": "Goal controls belong to Main",
    "goal_control_pending": "an earlier Goal control is still being applied to the running turn",
    "session_busy": "more than one run is active",
    # Tasks and worker commands
    "loop_closed": "the task already ended",
    "loop_stop_scope": "only a single-task workflow can be stopped",
    "loop_stop_dispatch_uncertain": "an uncertain dispatch must be resolved first",
    "revision_unavailable": "the task has no ended Work run to revise",
    # helper-ux HP: restarting a failed task (L17) and closing an orphaned question (L4)
    "restart_not_failed": "only a failed task can be started again",
    "loop_close_not_stopped": "only a failed or waiting task without an uncertain dispatch can be closed",
    "orphan_parent_missing": "the chat run that started the task is gone, so no chat can answer it; close the task to end the wait",
    "worker_command_ambiguous": "the worker has more than one active task",
    "worker_command_not_ready": "the running task has no Work run to receive an addition yet",
    "worker_command_unsupported": "the worker has no recorded task to take its settings from",
    "worker_rework_busy": "the worker is running another task",
    "worker_rework_scope": "the task does not belong to this worker",
    # The recorded owner set (unit P13)
    "owner_limit_reached": "the open owners already reach the project's owner limit",
    "owner_primary": "the chat's primary session stays open",
    "owner_closed": "the owner is already closed",
    "owner_not_started": "the owner session has no run yet",
}


def allow() -> dict[str, Any]:
    return {"allowed": True}


def block(reason: str) -> dict[str, Any]:
    if reason not in REASONS:
        raise ValueError(f"unknown action reason: {reason}")
    return {"allowed": False, "reason": reason}


def verdict(reason: str | None) -> dict[str, Any]:
    """`allow()` without a reason, `block(reason)` with one."""
    return allow() if reason is None else block(reason)


def require(value: Mapping[str, Any], message: str | None = None) -> None:
    """Refuse a command the way its screen shows it: the verdict's reason becomes the error code."""
    if not value.get("allowed"):
        reason = str(value.get("reason"))
        raise ContractError(reason, message or REASONS.get(reason, reason))


def validate(actions: Mapping[str, Any]) -> list[str]:
    """Contract errors of one target's `actions`; empty when it conforms."""
    errors = []
    for name, value in actions.items():
        if name == "workerCommand":
            if not isinstance(value, Mapping) or not isinstance(value.get("allowed"), bool):
                errors.append("workerCommand must be a verdict")
            elif value["allowed"] and value.get("command") not in WORKER_COMMANDS:
                errors.append(f"unknown worker command: {value.get('command')!r}")
            elif not value["allowed"] and value.get("reason") not in REASONS:
                errors.append(f"unknown reason for workerCommand: {value.get('reason')!r}")
            continue
        if name not in NAMES:
            errors.append(f"unknown action: {name}")
            continue
        if not isinstance(value, Mapping) or not isinstance(value.get("allowed"), bool):
            errors.append(f"{name} must be a verdict")
        elif value["allowed"] and set(value) - {"allowed", "via"}:
            errors.append(f"{name} allows with unexpected fields")
        elif not value["allowed"] and value.get("reason") not in REASONS:
            errors.append(f"unknown reason for {name}: {value.get('reason')!r}")
    return errors
