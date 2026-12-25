"""Human and Main actions on an existing loop.

Steer, revise, answer a decision, extend revisions, skip Verification, stop a task, close, retry
preparation, restart and status. Each checks the exact binding it acts on and records the authorization reference.
`execute` is the command entry point loop.py calls.

helper-ux HP (2026-12-04): `restart` starts a failed task again through the revise path (L17): the same task, worker
and settings, a new Work run, the failed run kept. One authorization reference restarts once; a second click with
another reference finds the task running and is refused (`revision_unavailable`), and a busy worker refuses it too.
`close` also ends a question whose chat run is gone (L4, `orphan_parent_missing`): a current child whose run record is
missing cannot still run. Closing keeps every record.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
from pathlib import Path
from typing import Any

from contracts import status as run_status


def retry_preparation(host, args):
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("preparation_retry_unauthorized", "Retry requires the Human's prerequisite resolution")
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if args.authorization_reference in state.get("preparationRetries", []):
            return host.public_state(state)
        pending = state.get("pendingDispatch") or {}
        if (state["execution"]["taskBinding"]["taskId"] != args.task_id or not pending
                or pending.get("attemptedAt") or state["status"] != "runtime-error"):
            raise host.runs.ContractError("preparation_retry_invalid", "Only this undispatched task's failed preparation can be retried")
        from system import containment
        value = state.get("taskWorkspaces", {}).get(args.task_id, {})
        for unit in value.get("repositories", []):
            operation = unit.get("dependencyPreparation") or {}
            if operation.get("status") in {"starting", "running", "interrupted"}:
                for key in ("owner", "child"):
                    if operation.get(key) and containment.process_identity_status(operation[key]) not in {"dead", "mismatch"}:
                        raise host.runs.ContractError("preparation_owner_active", "Observe or cancel the existing preparation owner before retrying")
            unit["preparationRevision"] = unit.get("preparationRevision", 0) + 1
        state.setdefault("preparationRetries", []).append(args.authorization_reference)
        state.update(status="active", controlPlaneError=None, phase="preparing")
        host.save_loop_state(path, state)
        return host.public_state(state)


def check_follow_up_profile(host, state, args):
    """A follow-up stays with this performer only when it needs the loop's own Work profile.

    Main must name the profile the correction or addition needs; a different profile (for example implementation sent
    to an explore loop) is refused so the work starts as a new loop with the fitting profile instead of reusing the
    session. The Human's own control-center follow-up may omit it (Human message 408bd9fb, 2026-11-01).
    """
    recorded = state["execution"].get("workProfile") or "work"
    declared = getattr(args, "work_profile", None)
    if declared is None and args.actor == "main":
        raise host.runs.ContractError("work_profile_required", f"Name the Work profile this follow-up needs with --work-profile; "
                                       f"this loop's performer has the {recorded} profile")
    if declared is not None and declared != recorded:
        raise host.runs.ContractError("work_profile_mismatch", f"This loop's performer has the {recorded} profile; work needing the "
                                       f"{declared} profile starts a new loop (loop.py start --work-profile {declared}) with a brief "
                                       "whose References name the earlier run")


def steer_loop(host, args):
    """Persist bounded additions without interrupting a live provider turn."""
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    if not args.authorization_reference.strip() or not args.decision_evidence.strip() or not args.message.strip():
        raise host.runs.ContractError("steering_evidence_required", "Provide the exact authorized addition and its reference")
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        task = state["execution"]["taskBinding"]
        if (args.task_id != task["taskId"] or state.get("latestWorkRunId") != args.run_id
                or state["status"] in run_status.CLOSED):
            raise host.runs.ContractError("steering_binding_invalid", "Addition must bind the current task and Work run")
        host.check_follow_up_profile(state, args)
        identity = hashlib.sha256((args.authorization_reference + "\0" + args.task_id).encode()).hexdigest()
        previous = next((item for item in state.get("steering", []) if item["id"] == identity), None)
        if previous:
            if previous["message"] != args.message:
                raise host.runs.ContractError("steering_conflict", "This reference already records a different addition")
        else:
            state.setdefault("steering", []).append({"id": identity, "taskId": args.task_id,
                "runId": args.run_id, "message": args.message, "actor": args.actor,
                "authorizationReference": args.authorization_reference, "evidence": args.decision_evidence,
                "status": "queued", "createdAt": host.now()})
            host.save_loop_state(path, state)
        return host.public_state(state)


def revise_loop(host, args):
    """Reopen one explicitly selected task with an authorized delta, retaining its accepted contract."""
    if not args.authorization_reference.strip() or not args.decision_evidence.strip() or not args.message.strip():
        raise host.runs.ContractError("revision_evidence_required", "Provide the exact authorized correction and its reference")
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    from tasks import binding as task_binding
    team = host.team
    with team.assignment_lock(host.runs, root), host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        workflow = state.get("workflow") or {}
        selected = next((item for item in workflow.get("tasks", []) if item["id"] == args.task_id), None)
        if workflow.get("id") != args.workflow_id or selected is None:
            raise host.runs.ContractError("revision_binding_invalid", "Correction must name the accepted workflow and task")
        host.check_follow_up_profile(state, args)
        identity = hashlib.sha256((args.authorization_reference + "\0" + args.workflow_id + "\0" + args.task_id).encode()).hexdigest()
        previous = next((item for item in state.get("userRevisions", []) if item["id"] == identity), None)
        if previous:
            if previous["message"] != args.message or previous["previousRunId"] != args.run_id:
                raise host.runs.ContractError("revision_conflict", "This reference already records a different correction")
            return host.public_state(state)  # Lost acknowledgement never creates A-2.
        if revision_reason(state, selected, args.run_id):
            raise host.runs.ContractError("revision_unavailable", "Correction must bind the selected task's latest ended Work run")
        work_agent = selected.get("workAgentId", state["workAgentId"])
        verification_agent = selected.get("verificationAgentId", state.get("verificationAgentId"))
        observation = team.observe(host.runs, root)
        held = team.holds(observation)
        verifies = state["execution"].get("taskMode", "work-verification") not in {"work", "plan-work"}
        for agent in (work_agent, verification_agent if verifies else None):
            if agent and team.availability(held.get(agent, [])) != "idle":
                raise host.runs.ContractError("revision_worker_busy", f"Worker {agent} still owns an active task or decision")
        document = host.runs.safe_read_json(Path(state["execution"]["taskListPath"]))
        binding = task_binding.validate(document, args.task_id, selected["requestHash"])
        expected = task_binding.validate({"id": workflow["id"], "title": workflow["title"], "tasks": workflow["tasks"]},
                                        args.task_id, selected["requestHash"])
        if binding != expected:
            raise host.runs.ContractError("task_binding_invalid", "The accepted task snapshot changed")
        plans = state["execution"].get("workspacePlans", {})
        if plans:
            state["execution"]["workspacePlan"] = plans.get(args.task_id, state["execution"].get("defaultWorkspacePlan") or {"mode": "shared"})
        from tasks import workspaces
        workspaces.reopen(state, selected)
        delta = host.write_request(path.parent, "user-revision-" + identity + ".md", args.message)
        previous_request_hash = host.runs.safe_read_json(host.runs.state_file(root, work_agent, args.run_id)).get("requestHash")
        selected["userRevisionCount"] = selected.get("userRevisionCount", 0) + 1
        state.setdefault("userRevisions", []).append({"id": identity, "taskId": args.task_id,
            "workflowId": args.workflow_id, "agentId": work_agent, "previousRunId": args.run_id, "message": args.message,
            "requestPath": str(delta), "actor": args.actor, "authorizationReference": args.authorization_reference,
            "decisionEvidence": args.decision_evidence, "number": selected["userRevisionCount"],
            "baseRequestRevision": selected.get("requestRevision"), "baseRequestHash": previous_request_hash,
            "originalRequestHash": selected["requestHash"],
            "deltaHash": hashlib.sha256(args.message.encode("utf-8")).hexdigest(),
            **({"kind": "restart"} if getattr(args, "restart", False) else {}),
            "status": "queued", "createdAt": host.now()})
        workflow["index"] = workflow["tasks"].index(selected)
        state["execution"]["taskBinding"] = binding
        state.update(originalRequestPath=selected["requestPath"], originalRequestHash=selected["requestHash"],
                     workAgentId=work_agent, verificationAgentId=verification_agent,
                     latestWorkRunId=args.run_id, latestVerificationRunId=None, lastVerificationDecision=None,
                     pendingFindingIds=[], revisionCount=0, currentChild=None, receiptRecovery=None,
                     userRevisionPending=identity, revisionOnlyTaskId=args.task_id, status="active",
                     terminalReason=None, controlPlaneError=None)
        for key in ("completion", "draftReview", "humanSkip", "revisionLimitFindings"):
            state.pop(key, None)
        selected.update(workStatus="pending", verificationStatus="pending")
        selected.pop("verificationRunId", None)  # Prior Verification remains in history, not the new round's state.
        host.prepare_dispatch(state, path, role="work", request_file=delta)
    # The durable intent holds the worker before the assignment lock is released.
    return host.reconcile_loop(args)


RESTART_MESSAGE = ("Restart this failed task. The previous Work run {run_id} ended with `{status}`{reason}. Read that run's "
                   "result and records first, keep what is already done and finish the original request with its "
                   "original scope and authority.")


def restart_loop(host, args):
    """Start the loop's failed task again (`canRestart`): the revise path with a fixed restart message."""
    if not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("revision_evidence_required", "Provide the restart's authorization reference and evidence")
    root = host.runs.resolve_project_root(args.project_root)
    _path, state = host.read_state(root, args.work_agent, args.loop_id)
    task = restart_task(state)
    workflow_id = (state.get("workflow") or {}).get("id")
    if task is not None and workflow_id:
        identity = hashlib.sha256((args.authorization_reference + "\0" + workflow_id + "\0" + task["id"]).encode()).hexdigest()
        if any(item.get("id") == identity for item in state.get("userRevisions", [])):
            return host.public_state(state)  # The same click again: acknowledged, never a second start.
    reason = restart_reason(state)
    if reason:
        from contracts import actions
        actions.require(actions.block(reason))
    error = state.get("controlPlaneError") if isinstance(state.get("controlPlaneError"), dict) else {}
    detail = f" ({error['code']}: {error.get('message') or ''})" if isinstance(error.get("code"), str) else ""
    revision = argparse.Namespace(**{**vars(args), "workflow_id": workflow_id, "task_id": task["id"],
                                     "run_id": task["workRunId"], "restart": True,
                                     "work_profile": (state.get("execution") or {}).get("workProfile") or "work",
                                     "message": RESTART_MESSAGE.format(run_id=task["workRunId"], status=state.get("status"), reason=detail)})
    return host.revise_loop(revision)


def resume_decision(host, state, path, decision, runtime):
    role = decision["role"]
    request = host.write_request(path.parent, decision["id"] + ".md",
        "Previous request reference: " + decision["requestPath"]
        + "\n\n[Bound decision — same task and session]\n" + json.dumps(decision, ensure_ascii=False)
        + "\nApply only this exact answer within captured authority. Preserve prior results. Complete the remaining authorized steps and submit this run's result.")
    state.update(decisionContinuationPending=decision["id"], status="active", controlPlaneError=None)
    host.prepare_dispatch(state, path, role=role, request_file=request,
                     verified_work_run_id=state.get("latestWorkRunId") if role == "verification" else None)
    host.complete_pending_dispatch(state, path, runtime)
    return host.public_state(state, state["currentChild"])


def answer_decision(host, args: argparse.Namespace) -> dict[str, Any]:
    """Resume the same Work session with an exact, durable Human answer."""
    from tasks import decisions
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    response = host.runs.safe_read_json(args.response_file) if args.response_file else json.loads(args.response_json)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        decision, fresh = decisions.accept(state, response, actor=args.actor,
                                          reference=args.authorization_reference, evidence=args.decision_evidence)
        if not fresh:
            return host.public_state(state)
        if not host.runs.session_file(root, decision["agentId"]).exists():
            raise host.runs.ContractError("decision_session_missing", "Preserve the original session before resuming Work")
        return host.resume_decision(state, path, decision, host.AgentRuntime(root, state.get("parentStatePath")))


def extend_revisions(host, args: argparse.Namespace) -> dict[str, Any]:
    """Human-authorized continuation of a loop stopped on its revision limit."""
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("revision_extension_unauthorized", "Extending revisions requires Human authorization and evidence")
    if args.additional < 1:
        raise host.runs.ContractError("revision_limit_invalid", "--additional must be a positive integer")
    root = host.runs.resolve_project_root(args.project_root)
    path, _state = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        error = state.get("controlPlaneError")
        if (
            state.get("status") != "needs-human-decision" or state.get("pendingDispatch") is not None
            or not isinstance(error, dict) or error.get("code") != "revision_limit_reached"
        ):
            raise host.runs.ContractError("revision_extension_unavailable", "Loop is not stopped on its revision limit")
        current = state.get("currentChild")
        if (
            not isinstance(current, dict) or current.get("role") != "verification"
            or current.get("runId") != state.get("latestVerificationRunId")
        ):
            raise host.runs.ContractError("loop_state_invalid", "The revision limit must bind the failed latest Verification")
        host.upgrade_execution_policy(state, path, args, root)
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        child = runtime.status(current["agentId"], current["runId"])
        receipt = host.runs.validate_receipt(root, child, agent_id=current["agentId"], run_id=current["runId"])
        if receipt["decision"] != "fail":
            raise host.runs.ContractError("loop_state_invalid", "The bound Verification did not fail")
        state["execution"]["maxRevisions"] = int(state["execution"]["maxRevisions"]) + args.additional
        state.setdefault("revisionExtensions", []).append({
            "actor": "human",
            "authorizationReference": args.authorization_reference.strip(),
            "decisionEvidence": args.decision_evidence.strip(),
            "additional": args.additional,
            "recordedAt": host.now(),
        })
        if state.get("workflow"):
            state["workflow"]["tasks"][state["workflow"]["index"]]["verificationStatus"] = "pending"
        state.update({"status": "active", "controlPlaneError": None, "revisionLimitFindings": None,
                      "pendingFindingIds": [finding["id"] for finding in receipt["findings"]]})
        request = host.revision_request(state, child, receipt, path.parent)
        state["revisionCount"] = state.get("revisionCount", 0) + 1
        host.dispatch(state, path, runtime, role="work", request_file=request)
        return host.public_state(state, state["currentChild"])


def status_loop(host, args: argparse.Namespace) -> dict[str, Any]:
    root = host.runs.resolve_project_root(args.project_root)
    _path, state = host.read_state(root, args.work_agent, args.loop_id)
    child = None
    if isinstance(state.get("currentChild"), dict) and state["status"] not in run_status.CLOSED:
        current = state["currentChild"]
        child = host.AgentRuntime(root).status(current["agentId"], current["runId"])
    control_center = host.control_center
    result = host.public_state(state, child)
    result["controlCenter"] = control_center.snapshot(
        state, lambda agent, run: host.runs.find_run(root, agent, run))
    result["runUsage"] = loop_usage(host, root, state)
    return result


def loop_usage(host, root: Path, state: dict[str, Any]) -> dict[str, Any]:
    """The helper's tokens and cost: every run it dispatched, Work and Verification (design-main-chat 32.4)."""
    from execution.usage import dispatched_usage, sum_runs
    return sum_runs(dispatched_usage(state, lambda agent, run: host.runs.find_run(root, agent, run)))


def status_many(host, args: argparse.Namespace) -> dict[str, Any]:
    """`loop.py status` of several loops in one process (helper-ux HP L19): a chat's first helper list read one process
    per loop. Each entry is that loop's `status` document, or its error; the order is the request's."""
    loops = []
    for item in args.loop:
        worker, _, loop_id = item.partition("/")
        entry: dict[str, Any] = {"workAgentId": worker, "loopId": loop_id}
        try:
            if not (worker and loop_id) or "/" in loop_id:
                raise host.runs.ContractError("invalid_arguments", "--loop must be WORK_AGENT/LOOP_ID")
            entry["status"] = host.status_loop(argparse.Namespace(**{**vars(args), "work_agent": worker, "loop_id": loop_id}))
        except host.runs.ContractError as error:
            entry["error"] = {"code": error.code, "message": error.message}
        loops.append(entry)
    return {"kind": "loop-status-batch", "schemaVersion": 1, "loops": loops}


def skip_loop(host, args: argparse.Namespace) -> dict[str, Any]:
    if args.actor != "human":
        raise host.runs.ContractError("human_skip_unauthorized", "Verification skip requires actor human")
    if not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("human_skip_evidence_missing", "Verification skip requires authorization reference and decision evidence")
    root = host.runs.resolve_project_root(args.project_root)
    path, _state = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if state.get("execution", {}).get("taskMode") in ("work", "plan-work"):
            raise host.runs.ContractError("verification_not_requested", "This mode has no separate Verification to skip")
        if state["status"] in run_status.CLOSED:
            return host.public_state(state)
        current = state.get("currentChild")
        if not isinstance(current, dict) or current.get("role") != "work":
            raise host.runs.ContractError("verification_already_started", "Human skip is available only before Verification starts")
        state.update({
            "status": "active",
            "humanSkip": {
                "actor": "human",
                "authorizationReference": args.authorization_reference.strip(),
                "decisionEvidence": args.decision_evidence.strip(),
                "recordedAt": host.now(),
            },
            "updatedAt": host.now(),
        })
        host.save_loop_state(path, state)
        return host.public_state(state, current)


def stop_task(host, args):
    """Stop one single-task engine before cancelling its child through exec."""
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("loop_stop_unauthorized", "Stopping requires Human authorization and evidence")
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        workflow = state.get("workflow") or {}
        tasks = workflow.get("tasks", [])
        if workflow.get("id") != args.workflow_id or not tasks or tasks[0].get("id") != args.task_id:
            raise host.runs.ContractError("loop_stop_scope", "Only an exactly bound single-task Loop can be stopped")
        # The task's `canStop` on the screen (unit P9); an ended task is acknowledged without change.
        reason = stop_reason(state)
        if reason == "loop_closed":
            return host.public_state(state)
        if reason:
            raise host.runs.ContractError(reason, STOP_MESSAGES[reason])
        current = state.get("currentChild")
        from tasks import checks
        for value in state.get("taskWorkspaces", {}).values():
            for unit in value["repositories"]:
                for field in ("workCheckOperation", "integrationCheckOperation", "dependencyPreparation"):
                    operation = unit.get(field) or {}
                    if operation.get("status") in {"starting", "running"}:
                        checks.cancel(operation["statePath"])
        state.update(status="cancelled", phase="ended", stopPending=True, updatedAt=host.now(), terminalReason={
            "code": "human-stopped-task", "message": "Human stopped this task",
            "actor": args.actor, "authorizationReference": args.authorization_reference.strip(),
            "decisionEvidence": args.decision_evidence.strip(), "recordedAt": host.now(),
        })
        # The engine lock serializes this transition with dispatch/reconcile. Persist first:
        # a cancellation failure must never restart Work or dispatch Verification.
        host.save_loop_state(path, state)
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        if current:
            child = runtime.status(current["agentId"], current["runId"])
            if child["status"] not in host.CHILD_TERMINAL:
                try:
                    runtime.call(["cancel", "--agent", current["agentId"], "--run-id", current["runId"]])
                except host.runs.ContractError as error:
                    if error.code != "run_terminal":
                        raise
        for key in ("workStatus", "verificationStatus"):
            if tasks[0].get(key) not in run_status.OUTCOMES | {None}:
                tasks[0][key] = "cancelled"
        state.update(stopPending=False, updatedAt=host.now())
        host.save_loop_state(path, state)
        return host.public_state(state)


def close_loop(host, args):
    """Close a stopped failed workflow without rewriting its execution evidence."""
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("loop_close_unauthorized", "Closing requires Human authorization and evidence")
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if state["status"] == "cancelled":
            return host.public_state(state)
        if close_reason(state):
            raise host.runs.ContractError("loop_close_not_stopped", "Only failed workflows without uncertain dispatches can be closed")
        current = state.get("currentChild")
        if current:
            try:
                child = host.AgentRuntime(root).status(current["agentId"], current["runId"])
            except host.runs.ContractError as error:
                # An orphaned question (L4): the child's run record is gone, so it cannot still run.
                if error.code != "file_not_found":
                    raise
                child = {"status": "missing"}
            if child["status"] != "missing" and child["status"] not in host.CHILD_TERMINAL:
                raise host.runs.ContractError("loop_close_child_active", "The current child must stop before closing the workflow")
        workflow = state.get("workflow")
        if workflow:
            for task in workflow["tasks"][workflow["index"]:]:
                for key in ("workStatus", "verificationStatus"):
                    if task.get(key) not in run_status.OUTCOMES | {None}:
                        task[key] = "cancelled"
        state.update(status="cancelled", phase="ended", updatedAt=host.now(), terminalReason={
            "code": "human-closed", "message": "Human closed the failed workflow",
            "actor": args.actor, "authorizationReference": args.authorization_reference.strip(),
            "decisionEvidence": args.decision_evidence.strip(), "recordedAt": host.now(),
        })
        host.save_loop_state(path, state)
        return host.public_state(state)


# Allowed task actions (unit P9, K20). Pure functions of loop states, without a host: the commands above check them and
# the project and agent screens show them (`actions.canStop`, `actions.workerCommand`).

STOP_MESSAGES = {"loop_stop_scope": "Only an exactly bound single-task Loop can be stopped",
                 "loop_stop_dispatch_uncertain": "Resolve the uncertain dispatch before stopping this task"}


def stop_reason(state: dict[str, Any]) -> str | None:
    """Why `loop.py stop-task` would not stop this loop now, or None (`loop_closed`: it already ended)."""
    tasks = (state.get("workflow") or {}).get("tasks") or []
    if len(tasks) != 1:
        return "loop_stop_scope"
    pending = state.get("pendingDispatch")
    if pending and (pending.get("attemptedAt") or state.get("phase") != "preparing"):
        return "loop_stop_dispatch_uncertain"
    if state.get("status") in run_status.CLOSED and not state.get("stopPending"):
        return "loop_closed"
    return None


def close_reason(state: dict[str, Any]) -> str | None:
    """Why `loop.py close` would refuse this loop by its state alone, or None (the command also checks the child)."""
    if state.get("status") == "cancelled":
        return "loop_closed"
    if state.get("status") not in {run_status.RUNTIME_ERROR, run_status.DECISION} or state.get("pendingDispatch"):
        return "loop_close_not_stopped"
    return None


def restart_task(state: dict[str, Any]) -> dict[str, Any] | None:
    """The loop's current task when it has a Work run to start again from."""
    task_id = ((state.get("execution") or {}).get("taskBinding") or {}).get("taskId")
    task = next((item for item in (state.get("workflow") or {}).get("tasks") or []
                 if isinstance(item, dict) and item.get("id") == task_id), None)
    return task if task is not None and isinstance(task.get("workRunId"), str) else None


def restart_reason(state: dict[str, Any]) -> str | None:
    """Why `loop.py restart` cannot start this loop's task again now, or None (`canRestart`)."""
    if state.get("status") not in run_status.FAULTED:
        return "restart_not_failed"
    task = restart_task(state)
    if task is None:
        return "worker_command_not_ready"
    return revision_reason(state, task, task["workRunId"])


def revision_reason(state: dict[str, Any], task: dict[str, Any], run_id: Any) -> str | None:
    """Why `loop.py revise` cannot reopen this task from `run_id`, or None."""
    if (state.get("status") not in run_status.FAULTED | {run_status.COMPLETED}
            or not run_id or task.get("workRunId") != run_id or state.get("pendingDispatch")):
        return "revision_unavailable"
    return None


def worker_command(loops: list[dict[str, Any]], rework: dict[str, Any] | None = None) -> dict[str, Any]:
    """The command a Human instruction to one worker applies, as the worker's `workerCommand` verdict.

    `loops` are the worker's own loop states. One active task receives an addition (`steer`); `rework` names an ended
    task of this worker to correct (`revise`, only while the worker runs nothing); otherwise the instruction starts a new
    task with the settings of the worker's latest one (`start`). The allowed verdict names the command and its target.
    """
    from contracts import actions

    def newest(values):
        return sorted(values, key=lambda loop: str(loop.get("createdAt") or ""), reverse=True)

    active = [loop for loop in loops if loop.get("status") == "active"]
    if len(active) > 1:
        return actions.block("worker_command_ambiguous")
    if rework is not None:
        if active:
            return actions.block("worker_rework_busy")
        workflow_id, task_id = rework.get("workflowId"), rework.get("taskId")
        origin, task = None, None
        for loop in newest(loops):
            workflow = loop.get("workflow") or {}
            task = next((item for item in workflow.get("tasks") or [] if item.get("id") == task_id), None)
            if workflow.get("id") == workflow_id and task is not None:
                origin = loop
                break
        if origin is None:
            return actions.block("worker_rework_scope")
        run_id = task.get("workRunId") or origin.get("latestWorkRunId")
        if not run_id:
            return actions.block("worker_command_not_ready")
        reason = revision_reason(origin, task, run_id)
        if reason:
            return actions.block(reason)
        return {"allowed": True, "command": "revise", "loopId": origin.get("loopId"), "workflowId": workflow_id,
                "taskId": task_id, "runId": run_id}
    if active:
        loop = active[0]
        task_id = ((loop.get("execution") or {}).get("taskBinding") or {}).get("taskId")
        run_id = loop.get("latestWorkRunId")
        if not isinstance(run_id, str) or not isinstance(task_id, str):
            return actions.block("worker_command_not_ready")
        return {"allowed": True, "command": "steer", "loopId": loop.get("loopId"), "taskId": task_id, "runId": run_id}
    latest = newest(loops)
    if not latest:
        return actions.block("worker_command_unsupported")
    return {"allowed": True, "command": "start", "sourceLoopId": latest[0].get("loopId")}


def task_actions(loop: dict[str, Any], worker_loops: list[dict[str, Any]]) -> dict[str, Any]:
    """A task's (one loop's) `canStop` and `workerCommand`: steer it while it runs, otherwise revise its bound task."""
    from contracts import actions
    stop = stop_reason(loop)
    if loop.get("status") == "active":
        command = worker_command(worker_loops)
    else:
        task_id = ((loop.get("execution") or {}).get("taskBinding") or {}).get("taskId")
        command = (worker_command(worker_loops, {"workflowId": (loop.get("workflow") or {}).get("id"), "taskId": task_id})
                   if task_id else actions.block("worker_command_not_ready"))
    return {"canStop": actions.verdict(stop), "workerCommand": command, "canRestart": actions.verdict(restart_reason(loop))}


# loop.py command → the engine entry point that runs it.
COMMAND_HANDLERS = {
    "start": "start_loop", "status": "status_loop", "heal": "heal_loop", "sweep": "sweep_loop",
    "reconcile": "reconcile_loop", "recover-receipt": "recover_receipt", "skip": "skip_loop", "drive": "drive_loop",
    "close": "close_loop", "stop-task": "stop_task", "refresh-progress": "refresh_progress",
    "extend-revisions": "extend_revisions", "answer": "answer_decision", "steer": "steer_loop", "revise": "revise_loop",
    "retry-preparation": "retry_preparation", "review": "review_draft", "handoff": "handoff_loop",
    "restart": "restart_loop", "status-many": "status_many", "workspace": "review_workspace",
}


def execute(host, args: argparse.Namespace) -> dict[str, Any]:
    """Run one loop command by `args.command` and return the JSON document loop.py prints.

    After the command, a loop that must keep moving gets a driver: a stopped driver's loop is resumed by
    `ensure_driver`, and a newly accepted loop gets one launched. A launch failure after acceptance keeps the
    accepted loop and stops it as `runtime-error` (`driver_launch_failed`).
    """
    result = getattr(host, COMMAND_HANDLERS[args.command])(args)
    if args.command == "drive":
        # A stop for a decision or an error is reported at once, before the driver leaves.
        host.supervise(args, args.loop_id)
        # The loop is no longer active, so systemd will not restart this driver.
        with contextlib.suppress(OSError):
            (Path(result["statePath"]).parent / host.DRIVER_ENVIRONMENT_FILE).unlink()
    if args.command in host.DRIVER_ENSURING_COMMANDS or (args.command == "start" and getattr(args, "accepted_existing_loop", False)):
        # The driver left when the loop stopped, or a retried start found the accepted loop:
        # launch one only when none runs, and never stop the loop because of it.
        host.ensure_driver(args, result)
    elif args.command == "start" and result.get("status") == "active":
        try:
            host.launch_driver(args, result)
        except OSError as error:
            # Acceptance already happened: retain its identity and stop explicitly.
            path = Path(result["statePath"])
            with host.runs.file_lock(path.parent / ".loop.lock"):
                state = host.runs.safe_read_json(path)
                if state["status"] != "cancelled":
                    state.update(status="runtime-error", controlPlaneError={"code": "driver_launch_failed", "message": str(error)})
                    host.save_loop_state(path, state)
                result = host.public_state(state, state.get("currentChild"))
    return result
