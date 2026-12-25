"""The one home of the run and loop status vocabulary (refactoring unit P0).

Run statuses live in each run's state.json `status`, loop statuses in each loop's state.json `status`. Every module that
judges whether a run or loop is active, ended or waiting reads the sets and predicates here instead of spelling its
own, so two places cannot judge the same state differently (docs/skills/design-workspace-architecture, "판단은 한 곳에서").

Storage and system modules rank below contracts and keep their own literals (see the boundary ratchet baseline).
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
CANCELLING = "cancelling"
RUNTIME_ERROR = "runtime-error"
# A run or loop that stopped to ask the Human; its owner (a loop, or the Main conversation) continues it.
DECISION = "needs-human-decision"

# A run whose process may still be working (exec.py ACTIVE_STATES).
RUN_ACTIVE = frozenset({"accepted", "queued", "starting", "running", CANCELLING})
# Statuses a run's own worker writes when it ends (exec.py TERMINAL_STATES).
RUN_TERMINAL = frozenset({COMPLETED, DECISION, FAILED, CANCELLED})
# Nothing is running any longer: a terminal status or a runtime failure recorded by the control plane.
RUN_FINISHED = RUN_TERMINAL | {RUNTIME_ERROR}
# Ended with nothing left to answer. Applies to runs and loops alike; a decision is not ended while it is held.
ENDED = frozenset({COMPLETED, FAILED, CANCELLED, RUNTIME_ERROR})
# The three final outcomes of a delegation, a task stage, a team loop or an owner attempt.
OUTCOMES = frozenset({COMPLETED, FAILED, CANCELLED})
# Ended without success.
UNSUCCESSFUL = frozenset({FAILED, CANCELLED})
# Failed, by the work itself or by the runtime; a retry may follow.
FAULTED = frozenset({FAILED, RUNTIME_ERROR})
# Closed for good: completed, or stopped or closed by the Human (loops and owner requests).
CLOSED = frozenset({COMPLETED, CANCELLED})
# A loop that stopped before completing: it waits for the Human, failed, or was cancelled.
HALTED = frozenset({DECISION, RUNTIME_ERROR, FAILED, CANCELLED})
# A run that produced a result to continue from (a forkable conversation point).
RUN_ANSWERED = frozenset({COMPLETED, DECISION})
# Runs a loop dispatches and may hold while it waits for a Human decision.
CHILD_ROLES = frozenset({"work", "verification"})


def run_identity(run: Mapping[str, Any]) -> tuple[Any, Any]:
    return run.get("agentId"), run.get("runId")


def loop_holds(loop: Mapping[str, Any], run: Mapping[str, Any]) -> bool:
    """Whether a loop that has not ended still owns this run.

    A live loop holds its current child, every run its tasks record, and every run bound to one of its tasks
    (earlier revisions included): it may still answer, retry or report them.
    """
    if loop.get("status") in ENDED:
        return False
    identity = run_identity(run)
    current = loop.get("currentChild")
    if isinstance(current, Mapping) and (current.get("agentId"), current.get("runId")) == identity:
        return True
    workflow = loop.get("workflow") if isinstance(loop.get("workflow"), Mapping) else {}
    tasks = [task for task in workflow.get("tasks") or [] if isinstance(task, Mapping)]
    for task in tasks:
        for stage in ("work", "verification"):
            if (task.get(stage + "AgentId", loop.get(stage + "AgentId")), task.get(stage + "RunId")) == identity:
                return True
    binding = run.get("taskBinding") if isinstance(run.get("taskBinding"), Mapping) else {}
    return bool(binding.get("workflowId") and binding.get("workflowId") == workflow.get("id")
                and any(task.get("id") == binding.get("taskId") for task in tasks))


def loop_awaits(loop: Mapping[str, Any], run_id: Any) -> bool:
    """Whether a loop stopped on a Human decision waits for the answer to exactly this child run (`loop.py answer`)."""
    pending = loop.get("pendingDecisionId")
    decisions = loop.get("decisions") if isinstance(loop.get("decisions"), Mapping) else {}
    decision = decisions.get(pending) if pending else None
    child = loop.get("currentChild") if isinstance(loop.get("currentChild"), Mapping) else {}
    return bool(loop.get("status") == DECISION and isinstance(decision, Mapping) and decision.get("runId") == run_id
                and child.get("runId") == run_id and not loop.get("pendingDispatch"))


def decision_released(run: Mapping[str, Any], loops: Iterable[Mapping[str, Any]]) -> bool:
    """A dispatched run waiting for a Human decision that no live loop holds any longer.

    Nothing can answer it any more, so the Human may end it: cancel ends it as `cancelled`, and task and agent
    deletion treat it as ended (사용자님 decision 2026-12-01, message a8dce6ae). A held or running run stays protected.
    Main runs are not dispatched children; their decisions are answered in the Main conversation itself.
    """
    return (run.get("status") == DECISION and run.get("role") in CHILD_ROLES
            and not any(loop_holds(loop, run) for loop in loops))


def run_ended(run: Mapping[str, Any], loops: Iterable[Mapping[str, Any]]) -> bool:
    """Whether a dispatched run is over: ended, or a decision that no live loop holds."""
    return run.get("status") in ENDED or decision_released(run, loops)
