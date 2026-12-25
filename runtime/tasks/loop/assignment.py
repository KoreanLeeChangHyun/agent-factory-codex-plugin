"""Assignment and dispatch.

Which Agent performs each role, and the two-phase dispatch of a Work or Verification run: a durable
`pendingDispatch` is prepared first, then completed against the exec child, so a lost answer never starts a
second run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # Annotation only; the engine uses the host's bound class.
    from tasks.loop.client import AgentRuntime


def validate_assignments(host, tasks, root, work_agent, verification_agent):
    work_ids, verification_ids = set(), set()
    for task in tasks:
        work_ids.add(task.get("workAgentId", work_agent))
        verifier = task.get("verificationAgentId", verification_agent)
        if verifier:
            verification_ids.add(verifier)
    if tasks[0].get("workAgentId", work_agent) != work_agent:
        raise host.runs.ContractError("task_assignment_invalid", "The first task must use --work-agent, the stable loop owner")
    if work_ids & verification_ids:
        raise host.runs.ContractError("agent_identity_conflict", "Work and Verification must use separate sessions across the entire list")
    for role, identifiers in (("work", work_ids), ("verification", verification_ids)):
        for agent_id in identifiers:
            try:
                session = host.runs.session_file(root, agent_id)
            except host.runs.ContractError as error:
                if error.code == "project_uninitialized":
                    continue
                raise
            if session.exists() and host.runs.safe_read_json(session).get("role") != role:
                raise host.runs.ContractError("agent_identity_conflict", "An assigned session has a different role")


INHERITED_OPTION_KEYS = ("permissionMode", "outputStyle")


def inherited_options(host, state: dict[str, Any]) -> dict[str, Any]:
    """The parent chat's options exec gives a helper run (execution/requests.py `requested_execution`)."""
    options = (host.runs.safe_read_json(Path(state["parentStatePath"])).get("executionOptions", {})
               if state.get("parentStatePath") else {})
    return {key: options[key] for key in INHERITED_OPTION_KEYS if options.get(key) is not None}


def prepare_dispatch(
    host,
    state: dict[str, Any], path: Path, *, role: str, request_file: Path,
    verified_work_run_id: str | None = None,
    recovery_of_run_id: str | None = None,
) -> None:
    if role not in {"work", "verification"}:
        raise host.runs.ContractError("graph_role_invalid", "dispatch role is outside the graph")
    if isinstance(state.get("pendingDispatch"), dict):
        raise host.runs.ContractError("dispatch_intent_exists", "a durable dispatch intent already exists")
    if role == "verification" and state.get("execution", {}).get("taskMode") in ("work", "plan-work"):
        raise host.runs.ContractError("graph_transition_invalid", "This mode does not request separate Verification")
    if role == "verification" and (
        not isinstance(state.get("latestWorkRunId"), str)
        or verified_work_run_id != state.get("latestWorkRunId")
    ):
        raise host.runs.ContractError("graph_transition_invalid", "Verification must bind the latest Work run")
    if recovery_of_run_id is not None and (
        role != "work" or recovery_of_run_id != state.get("latestWorkRunId")
    ):
        raise host.runs.ContractError("receipt_recovery_binding_invalid", "Receipt recovery must bind the failed latest Work run")
    if (
        role == "work" and state.get("latestWorkRunId") is not None
        and state.get("lastVerificationDecision") != "fail"
        and recovery_of_run_id is None
        and not state.get("integrationRevisionPending")
        and not state.get("decisionContinuationPending")
        and not state.get("steeringContinuationPending")
        and not state.get("handoffContinuationPending")
        and not state.get("userRevisionPending")
    ):
        raise host.runs.ContractError("graph_transition_invalid", "a Work revision requires failed Verification")
    agent_id = host.assigned_agent(state, role)
    root = Path(state["projectRoot"])
    if role == "work":
        from tasks import workspaces
        workspaces.prepare(host.runs, state, path, lambda: host.save_loop_state(path, state))
    operation = "send" if host.runs.session_file(root, agent_id).exists() else "submit"
    if recovery_of_run_id is not None and operation != "send":
        raise host.runs.ContractError("receipt_recovery_session_invalid", "Receipt recovery requires the existing Work session")
    content = host.runs.safe_read_bytes(request_file, host.runs.MAX_REQUEST_BYTES)
    context = None
    trigger = "initial" if state.get("latestWorkRunId") is None else "verification-revision"
    if recovery_of_run_id is not None:
        trigger = "receipt-recovery"
    elif state.get("userRevisionPending"):
        trigger = "user-revision"
    elif state.get("decisionContinuationPending"):
        trigger = "decision-answer"
    elif state.get("handoffContinuationPending"):
        trigger = "handoff"
    elif state.get("integrationRevisionPending"):
        trigger = "integration-repair"
    elif state.get("steeringContinuationPending"):
        trigger = "steering"
        # The accepted original is already in the session; the queued additions
        # below are the only new request content.
        content = b"Apply the bound additions below."
    queued = [item for item in state.get("steering", []) if item["status"] == "queued"
              and item["taskId"] == state["execution"]["taskBinding"]["taskId"]]
    if role == "work" and queued:
        trigger = "steering" if trigger == "initial" else trigger
        request_file = host.write_request(path.parent, "steering-" + uuid.uuid4().hex + ".md",
            content.decode("utf-8") + "\n\n[Bound additions to this task; preserve captured authority]\n"
            + json.dumps(queued, ensure_ascii=False, separators=(",", ":")))
        content = host.runs.safe_read_bytes(request_file, host.runs.MAX_REQUEST_BYTES)
    if (role == "work" and state.get("latestWorkRunId") and recovery_of_run_id is None
            and not state.get("handoffContinuationPending")
            and state.get("execution", {}).get("taskBinding")):
        from tasks import revisions
        text, context = revisions.request(host.runs, state, content.decode("utf-8"),
            agent_id=agent_id, previous_run_id=state["latestWorkRunId"])
        request_file = host.write_request(path.parent, "continuation-" + uuid.uuid4().hex + ".md", text)
        content = host.runs.safe_read_bytes(request_file, host.runs.MAX_REQUEST_BYTES)
    workflow = state.get("workflow")
    if (role == "work" and workflow and recovery_of_run_id is None and not state.get("decisionContinuationPending")
            and (queued or state.get("userRevisionPending") or (not state.get("handoffContinuationPending")
                            and (state.get("integrationRevisionPending") or state.get("lastVerificationDecision") == "fail")))):
        # A rework or a delivered change request raises the task's revision; recovery, answers and handoffs do not.
        # Tasks accepted before revisions were recorded keep no number rather than a guessed one.
        task = workflow["tasks"][workflow["index"]]
        if "requestRevision" in task:
            task["requestRevision"] += 1
    role_binding = state.get("capabilityBindings", {}).get(role, {})
    state["pendingDispatch"] = {
        "dispatchId": f"dispatch-{uuid.uuid4().hex}",
        "operation": operation,
        "agentId": agent_id,
        "role": role,
        "workGoal": role == "work",
        "requestPath": str(request_file),
        "requestHash": hashlib.sha256(content).hexdigest(),
        "receiptRequestHash": state["originalRequestHash"],
        "verifiedWorkRunId": verified_work_run_id,
        "capabilityBindingPath": role_binding.get("path"),
        "capabilityBindingHash": role_binding.get("hash"),
        "steeringIds": [item["id"] for item in queued] if role == "work" else [],
        "trigger": trigger if role == "work" else "verification",
        "context": context,
        "requestRevision": workflow["tasks"][workflow["index"]].get("requestRevision") if workflow else None,
        # The single's permission mode and output style exec will bind, as the parent holds them now.
        "inheritedOptions": inherited_options(host, state),
    }
    if state.get("userRevisionPending"):
        state["pendingDispatch"]["userRevisionId"] = state.pop("userRevisionPending")
        revision = next(item for item in state["userRevisions"]
                        if item["id"] == state["pendingDispatch"]["userRevisionId"])
        state["pendingDispatch"]["userRevisionNumber"] = revision["number"]
    if recovery_of_run_id is not None:
        state["pendingDispatch"]["recoveryOfRunId"] = recovery_of_run_id
    state["phase"] = f"{role}-dispatching"
    state.pop("integrationRevisionPending", None)
    state.pop("steeringContinuationPending", None)
    if state.get("decisionContinuationPending"):
        state["pendingDispatch"]["decisionId"] = state.pop("decisionContinuationPending")
    if state.get("handoffContinuationPending"):
        state["pendingDispatch"]["handoffId"] = state.pop("handoffContinuationPending")
    state["updatedAt"] = host.now()
    host.save_loop_state(path, state)


def complete_pending_dispatch(
    host,
    state: dict[str, Any], path: Path, runtime: AgentRuntime,
) -> dict[str, Any]:
    pending = state.get("pendingDispatch")
    if not isinstance(pending, dict):
        raise host.runs.ContractError("dispatch_intent_missing", "durable dispatch intent is missing")
    if pending.get("recoveryOfRunId") is not None:
        recovery = state.get("receiptRecovery")
        if (
            not isinstance(recovery, dict)
            or recovery.get("failedWorkRunId") != pending["recoveryOfRunId"]
            or recovery.get("requestPath") != pending.get("requestPath")
            or recovery.get("requestHash") != pending.get("requestHash")
        ):
            raise host.runs.ContractError("receipt_recovery_binding_invalid", "Receipt recovery intent binding is invalid")
    try:
        run = runtime.status_dispatch(pending["agentId"], pending["dispatchId"])
    except host.runs.ContractError as error:
        if error.code != "dispatch_not_found":
            raise
        if state.get("lifecycleVersion"):
            from tasks import preparation
            if not preparation.ready(host.runs, state, path, lambda: host.save_loop_state(path, state)):
                state["phase"] = "preparing"
                host.save_loop_state(path, state)
                return None
        pending["attemptedAt"] = host.now()
        host.save_loop_state(path, state)
        acknowledgement = runtime.dispatch(
            operation=pending["operation"],
            agent_id=pending["agentId"],
            role=pending["role"],
            request_file=Path(pending["requestPath"]),
            request_hash=pending["receiptRequestHash"],
            dispatch_id=pending["dispatchId"],
            verified_work_run_id=pending["verifiedWorkRunId"],
            execution=state["execution"],
            capability_binding_file=(
                Path(pending["capabilityBindingPath"])
                if pending.get("capabilityBindingPath") else None
            ),
            human_approval_policy="required",
        )
        run = runtime.status(pending["agentId"], str(acknowledgement["runId"]))
    role_permission = state["execution"].get("agentPermissions", {}).get(pending["role"], {})
    expected_tuple = {
        "agentId": pending["agentId"],
        "role": pending["role"],
        "actor": "main",
        "requestHash": pending["requestHash"],
        "receiptRequestHash": pending["receiptRequestHash"],
        "verifiedWorkRunId": pending["verifiedWorkRunId"],
        "operation": pending["operation"],
        "humanApprovalPolicy": role_permission.get("humanApprovalPolicy", "required"),
    }
    if "executionPolicy" in state["execution"] and not (
        pending.get("legacyPolicyUnbound") and "executionPolicy" not in run.get("dispatchTuple", {})
    ):
        expected_tuple["executionPolicy"] = role_permission.get("policy", state["execution"]["executionPolicy"])
        if state["execution"].get("taskWorkspacePath"):
            workspace = host.runs.safe_read_json(Path(state["execution"]["taskWorkspacePath"]))
            expected_tuple["executionPolicy"] = host.runs.worktrees.relocate_policy(expected_tuple["executionPolicy"], Path(state["projectRoot"]), Path(workspace["path"]))
            expected_tuple["taskWorkspaceId"] = workspace["id"]
    model_options = host.role_model_options(state["execution"], pending["role"], pending["operation"])
    if model_options:
        expected_tuple["executionOptions"] = model_options
    # exec gives a helper its single's permission mode and output style (design-main-chat 26.6, 31.2),
    # read from the parent state when it accepts the run. The Human may switch the chat's mode between the
    # intent and this check (a recovered dispatch is checked later), so the value captured with the intent
    # and the parent's current value both bind; any other value does not.
    parent_options = inherited_options(host, state)
    captured = pending.get("inheritedOptions") or {}
    accepted = (run.get("dispatchTuple") or {}).get("executionOptions") or {}
    for key in INHERITED_OPTION_KEYS:
        value = accepted.get(key) if accepted.get(key) in (parent_options.get(key), captured.get(key)) else parent_options.get(key)
        if value is not None:
            expected_tuple.setdefault("executionOptions", {})[key] = value
    if pending["role"] == "work" and state["execution"].get("taskMode"):
        expected_tuple.setdefault("executionOptions", {})["taskMode"] = state["execution"]["taskMode"]
    if pending.get("capabilityBindingHash") is not None:
        expected_tuple["capabilityBindingHash"] = pending["capabilityBindingHash"]
    if pending["role"] == "work" and state["execution"].get("workProfile"):
        expected_tuple["workProfile"] = state["execution"]["workProfile"]
    if state["execution"].get("taskBinding"):
        expected_tuple["taskBinding"] = state["execution"]["taskBinding"]
        if "documentContext" in state["execution"]["taskBinding"]:
            expected_tuple.setdefault("executionOptions", {})["documentContext"] = state["execution"]["taskBinding"]["documentContext"]
    if pending.get("workGoal"):
        from tasks.modes import work_goal_options
        content = host.runs.safe_read_bytes(Path(pending["requestPath"]), host.runs.MAX_REQUEST_BYTES)
        if hashlib.sha256(content).hexdigest() != pending["requestHash"]:
            raise host.runs.ContractError("dispatch_identity_mismatch", "Pending Work request changed")
        expected_tuple["executionOptions"] = work_goal_options(
            expected_tuple.get("executionOptions", {}), content.decode("utf-8"))
    actual_tuple = run.get("dispatchTuple")
    # Parent linkage is added by exec, independently of the loop's dispatch
    # intent. Validate it against the accepted run, not the current caller:
    # reconciliation can be performed by another Main run or the extension.
    parent_keys = ("parentAgentId", "parentRunId")
    if isinstance(actual_tuple, dict) and any(key in actual_tuple or key in run for key in parent_keys):
        for key in parent_keys:
            value = actual_tuple.get(key)
            if not isinstance(value, str) or not host.runs.AGENT_ID.fullmatch(value) or run.get(key) != value:
                raise host.runs.ContractError("dispatch_binding_invalid", "managed parent linkage does not match accepted run")
            expected_tuple[key] = value
    if isinstance(actual_tuple, dict) and "humanApprovalPolicy" not in actual_tuple:
        # Historical managed runs predate this tuple field; omission represented
        # the only then-supported behavior, which is today's required default.
        actual_tuple = {**actual_tuple, "humanApprovalPolicy": "required"}
    if isinstance(actual_tuple, dict) and "taskWorkspaceId" in expected_tuple and "taskWorkspaceId" not in actual_tuple:
        # Runs accepted before the tuple carried the workspace still recorded the
        # exec-validated binding itself; accept only that exact workspace.
        recorded = host.runs.safe_read_json(
            host.runs.state_file(Path(state["projectRoot"]), pending["agentId"], str(run["runId"]))).get("taskWorkspace")
        if isinstance(recorded, dict) and recorded.get("id") == expected_tuple["taskWorkspaceId"] and recorded.get("path") == workspace["path"]:
            actual_tuple = {**actual_tuple, "taskWorkspaceId": recorded["id"]}
    if run.get("dispatchId") != pending["dispatchId"] or actual_tuple != expected_tuple:
        raise host.runs.ContractError("dispatch_binding_invalid", "managed run does not match durable dispatch intent")
    role = pending["role"]
    run_id = str(run["runId"])
    state["currentChild"] = {"role": role, "agentId": pending["agentId"], "runId": run_id}
    state["phase"] = f"{role}-running"
    if state.get("workflow"):
        task = state["workflow"]["tasks"][state["workflow"]["index"]]
        if role == "verification":
            # The Work receipt was validated before this dispatch intent. A
            # recovered control-plane failure may have projected it as blocked.
            task["workStatus"] = "completed"
        task["workStatus" if role == "work" else "verificationStatus"] = host.observed_task_status(run)
        task[role + "RunId"] = run_id
        task[role + "AgentId"] = pending["agentId"]
    if role == "work":
        state["latestWorkRunId"] = run_id
    else:
        state["latestVerificationRunId"] = run_id
    state["pendingDispatch"] = None
    state["controlPlaneError"] = None
    state["status"] = "active"
    if pending.get("recoveryOfRunId") is not None:
        recovery = state.get("receiptRecovery")
        if not isinstance(recovery, dict) or recovery.get("failedWorkRunId") != pending["recoveryOfRunId"]:
            raise host.runs.ContractError("receipt_recovery_binding_invalid", "Receipt recovery audit linkage is invalid")
        recovery.update({"recoveryWorkRunId": run_id, "dispatchedAt": host.now()})
    state["updatedAt"] = host.now()
    if pending.get("decisionId"):
        decision = state["decisions"][pending["decisionId"]]
        decision.update(status="resumed", continuationRunId=run_id, dispatchId=pending["dispatchId"])
        state["pendingDecisionId"] = None
    if pending.get("handoffId"):
        # The new session's first run is linked back to the handoff record and the original session.
        handoff = next(item for item in state["handoffs"] if item["id"] == pending["handoffId"])
        handoff.update(toRunId=run_id, dispatchId=pending["dispatchId"])
    for item in state.get("steering", []):
        if item["id"] in pending.get("steeringIds", []):
            item.update(status="delivered", continuationRunId=run_id, dispatchId=pending["dispatchId"])
    if pending.get("userRevisionId"):
        item = next(item for item in state["userRevisions"] if item["id"] == pending["userRevisionId"])
        item.update(status="delivered", continuationRunId=run_id, dispatchId=pending["dispatchId"])
    state.setdefault("dispatchHistory", []).append({
        "runId": run_id, "agentId": pending["agentId"], "role": role,
        "workflowId": state["execution"].get("taskBinding", {}).get("workflowId"),
        "taskId": state["execution"].get("taskBinding", {}).get("taskId"),
        "trigger": pending.get("trigger"), "context": pending.get("context"),
        "requestRevision": pending.get("requestRevision"),
        "userRevisionNumber": pending.get("userRevisionNumber"),
        "requestPath": pending["requestPath"], "requestHash": pending["requestHash"],
        "receiptRequestHash": pending["receiptRequestHash"], "dispatchId": pending["dispatchId"],
    })
    host.save_loop_state(path, state)
    return run


def dispatch(
    host,
    state: dict[str, Any], path: Path, runtime: AgentRuntime, *, role: str,
    request_file: Path, verified_work_run_id: str | None = None,
    recovery_of_run_id: str | None = None,
) -> dict[str, Any]:
    host.prepare_dispatch(
        state, path, role=role, request_file=request_file,
        verified_work_run_id=verified_work_run_id,
        recovery_of_run_id=recovery_of_run_id,
    )
    return host.complete_pending_dispatch(state, path, runtime)


def work_isolation(host, args: argparse.Namespace) -> bool:
    """The Human's Work isolation toggle captured on the managed parent; a direct CLI start may pass the flag."""
    requested = getattr(args, "work_isolation", None)
    locator = os.environ.get(host.runs.execution_policy.PARENT_STATE_ENV)
    captured = host.runs.safe_read_json(Path(locator)).get("executionOptions", {}).get("workIsolation") if locator else None
    if captured is not None and requested is not None and requested != captured:
        raise host.runs.ContractError("work_isolation_mismatch", "Work isolation differs from the captured Human selection")
    return (captured if captured is not None else requested) is True
