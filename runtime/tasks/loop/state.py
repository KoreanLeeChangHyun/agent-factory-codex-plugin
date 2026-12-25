"""The loop state machine's record.

Where a loop's state lives, how it is saved (each save bumps `stateRevision`, records the transition in the
parent's trace and republishes the progress projection), its public view, and how a child run's status maps
to a task status.
"""

from __future__ import annotations

import argparse
import copy
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import status as run_status
from tasks import progress as loop_progress


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def publish_progress(host, path, state):
    try:
        return {"status": "current", **loop_progress.publish(path, state, host.runs.atomic_write)}
    except (OSError, ValueError, TypeError, KeyError, host.runs.ContractError) as error:
        # A display failure must never undo a committed dispatch or block execution.
        print(f"Progress projection failed for {state.get('loopId')}: {error}", file=sys.stderr)
        return {"status": "stale", "error": str(error), "stateRevision": state.get("stateRevision", 0)}


def save_loop_state(host, path, state):
    state["stateRevision"] = state.get("stateRevision", 0) + 1
    host.runs.atomic_write_json(path, state)
    from runs.trace import loop_transition
    loop_transition(state)
    host.publish_progress(path, state)
    host.publish_screen(path)


def publish_screen(host, path):
    """Rewrite the screen snapshots this loop's state write marked (P8); a host without the service skips it."""
    try:
        service = host.screen
    except AttributeError:
        return []
    return service.publish_quietly(path=path)


def supervise(host, args, loop_id):
    """Record this loop's due supervision report; like progress, a report failure never affects the loop."""
    from tasks import supervision
    try:
        binding = host.runs.runtime_paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
        supervision.tick(binding["agentsRoot"], settings=supervision.load_settings(binding["runtimeRoot"]),
                         loop_id=loop_id, failure_class=host.failure_class)
    except (OSError, ValueError, KeyError, TypeError, host.runs.ContractError) as error:
        print(f"Supervision report failed for {loop_id}: {error}", file=sys.stderr)


def refresh_progress(host, args):
    root = host.runs.resolve_project_root(args.project_root)
    path = host.state_path(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        return {"loopId": state["loopId"], "projection": host.publish_progress(path, state)}


def role_model_options(execution: dict[str, Any], role: str, operation: str) -> dict[str, Any]:
    """Bind role overrides on every turn; retain the legacy shared submit model."""
    profile = execution.get("agentModels", {}).get(role, {})
    options = dict(profile)
    if operation == "submit" and not options.get("model") and execution.get("model"):
        options["model"] = execution["model"]
    return options


def loop_directory(host, root: Path, work_agent: str, loop_id: str, *, create: bool = False) -> Path:
    host.runs.validate_id(work_agent, host.runs.AGENT_ID, "agent_id")
    host.runs.validate_id(loop_id, host.runs.AGENT_ID, "loop_id")
    directory = host.runs.agent_directory(root, work_agent, create=create) / "loops" / loop_id
    if create:
        host.runs.ensure_directory(directory, host.runs.find_project_anchor(directory))
    return directory


def state_path(host, root: Path, work_agent: str, loop_id: str) -> Path:
    return host.loop_directory(root, work_agent, loop_id) / "state.json"


def read_state(host, root: Path, work_agent: str, loop_id: str) -> tuple[Path, dict[str, Any]]:
    path = host.state_path(root, work_agent, loop_id)
    return path, host.runs.safe_read_json(path)


def upgrade_execution_policy(host, state: dict[str, Any], path: Path, args: argparse.Namespace, root: Path) -> None:
    """Upgrade only operational loop metadata using current authority."""
    execution = state.get("execution")
    if not isinstance(execution, dict):
        raise host.runs.ContractError("loop_state_invalid", "Loop execution settings are missing")
    if execution.get("executionPolicy") is not None and execution.get("executionPolicyPath"):
        return
    policy_args = argparse.Namespace(**vars(args))
    policy_args.codex = execution.get("codex", "codex")
    if getattr(policy_args, "sandbox", None) is None:
        policy_args.sandbox = execution.get("sandbox")
    if execution.get("executionPolicy") is None:
        policy = host.runs.resolve_execution_policy(policy_args, root)
    else:
        try:
            policy = host.runs.execution_policy.normalize(execution["executionPolicy"])
        except ValueError as error:
            raise host.runs.ContractError("execution_policy_invalid", str(error)) from error
    if execution.get("sandbox") is not None and execution["sandbox"] != policy["sandboxPolicy"]["type"]:
        raise host.runs.ContractError("execution_policy_mismatch", "Legacy loop sandbox differs from current authorized policy")
    policy_path = path.parent / "execution-policy.json"
    host.runs.atomic_write_json(policy_path, policy)
    execution.update(executionPolicy=policy, executionPolicyPath=str(policy_path))
    if isinstance(state.get("pendingDispatch"), dict):
        # An already accepted historical run retains its original immutable tuple.
        state["pendingDispatch"]["legacyPolicyUnbound"] = True
    state["updatedAt"] = host.now()
    host.save_loop_state(path, state)


def observed_task_status(child):
    status = child.get("status")
    if status == "needs-human-decision":
        return "blocked"
    if status in run_status.UNSUCCESSFUL:
        return status
    # Completion still requires the selected route's receipt processing.
    return "running"


def revision_pause(state: dict[str, Any]) -> dict[str, Any] | None:
    """A stop on the revision limit as data a host can render and a Human decides on."""
    error = state.get("controlPlaneError")
    if (state.get("status") != "needs-human-decision" or not isinstance(error, dict)
            or error.get("code") != "revision_limit_reached"):
        return None
    return {
        "code": "revision_limit_reached",
        "revisionCount": state.get("revisionCount", 0),
        "maxRevisions": state.get("execution", {}).get("maxRevisions"),
        "pendingFindingIds": list(state.get("pendingFindingIds", [])),
        # Summaries exist only for loops stopped by a runtime that records them.
        "findings": copy.deepcopy(state.get("revisionLimitFindings") or []),
    }


def public_state(host, state: dict[str, Any], child: dict[str, Any] | None = None) -> dict[str, Any]:
    workflow = copy.deepcopy(state.get("workflow"))
    if workflow and child and state.get("status") == "active":
        task = workflow["tasks"][workflow["index"]]
        current = state.get("currentChild") or {}
        role = current.get("role")
        if (role in {"work", "verification"} and current.get("runId") == child.get("runId")
                and current.get("agentId") == child.get("agentId")
                and task.get(role + "RunId") == child.get("runId")
                and task.get(role + "AgentId") == child.get("agentId")):
            task[role + "Status"] = host.observed_task_status(child)
    return {
        "schemaVersion": host.SCHEMA_VERSION,
        "kind": "work-verification-loop",
        "taskWorkspaces": copy.deepcopy(state.get("taskWorkspaces", {})),
        **({"taskWorkspaceHistory": copy.deepcopy(state["taskWorkspaceHistory"])} if state.get("taskWorkspaceHistory") else {}),
        "loopId": state["loopId"],
        "workflow": workflow,
        "contract": copy.deepcopy(state.get("contract")),
        "createdAt": state.get("createdAt"),
        "updatedAt": state.get("updatedAt"),
        "stateRevision": state.get("stateRevision", 0),
        "progressPath": str(Path(state["statePath"]).parent / "progress.md"),
        "progressProjection": loop_progress.health(Path(state["statePath"]), state),
        "taskMode": state.get("execution", {}).get("taskMode", "work-verification"),
        # Present only when Main recorded its choice at start; older loops keep their shape.
        **({"workProfile": state["execution"]["workProfile"]} if state.get("execution", {}).get("workProfile") else {}),
        # The detected-model recommendation and provider handoffs; absent on loops without them.
        **({"modelRecommendation": copy.deepcopy(state["execution"]["taskBinding"]["allocation"]["modelRecommendation"])}
           if "modelRecommendation" in ((state.get("execution", {}).get("taskBinding") or {}).get("allocation") or {}) else {}),
        **({"handoffs": copy.deepcopy(state["handoffs"])} if state.get("handoffs") else {}),
        # The failed loop this one took over (`loop.py start --retry-of`); absent on other loops.
        **({"retryOf": copy.deepcopy(state["retryOf"])} if isinstance(state.get("retryOf"), dict) else {}),
        # A completed Scribe's uncommitted draft and the Human's review decision.
        **({"draftReview": copy.deepcopy(state["draftReview"])} if state.get("draftReview") else {}),
        # Reused or new workers checked at start; absent on loops accepted before team assignment.
        **({"teamAssignment": copy.deepcopy(state["teamAssignment"])} if state.get("teamAssignment") else {}),
        **({"dispatchHistory": copy.deepcopy(state["dispatchHistory"])} if state.get("dispatchHistory") else {}),
        **({"userRevisions": copy.deepcopy(state["userRevisions"])} if state.get("userRevisions") else {}),
        "status": state["status"],
        "phase": state["phase"],
        "workAgentId": state["workAgentId"],
        "verificationAgentId": state["verificationAgentId"],
        "latestWorkRunId": state.get("latestWorkRunId"),
        "latestVerificationRunId": state.get("latestVerificationRunId"),
        "humanSkip": state.get("humanSkip"),
        "pendingDispatch": state.get("pendingDispatch"),
        "controlPlaneError": state.get("controlPlaneError"),
        "integrationWait": copy.deepcopy(state.get("integrationWait")),
        "pendingDecision": copy.deepcopy(state.get("decisions", {}).get(state.get("pendingDecisionId"))),
        "recovery": copy.deepcopy(state.get("recovery")),
        "completion": copy.deepcopy(state.get("completion")),
        "preflight": copy.deepcopy(state.get("preflight")),
        "steering": copy.deepcopy(state.get("steering", [])),
        "failureClass": host.failure_class(state.get("controlPlaneError")),
        "receiptRecovery": state.get("receiptRecovery"),
        "revisionCount": state.get("revisionCount", 0),
        "maxRevisions": state.get("execution", {}).get("maxRevisions"),
        "pause": host.revision_pause(state),
        "currentChild": child,
        "stopPending": state.get("stopPending", False),
        "terminalReason": state.get("terminalReason"),
        "statePath": state["statePath"],
    }


def write_request(host, directory: Path, name: str, content: str) -> Path:
    path = directory / name
    host.runs.atomic_write(path, content.encode("utf-8"))
    return path


def assigned_agent(state: dict[str, Any], role: str) -> str:
    """Keep the loop storage owner stable while routing each task to its assignee."""
    workflow = state.get("workflow")
    task = workflow["tasks"][workflow["index"]] if workflow else {}
    return task.get(role + "AgentId", state[role + "AgentId"])
