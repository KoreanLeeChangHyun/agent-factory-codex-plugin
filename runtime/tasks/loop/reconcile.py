"""Reconcile: advance a loop from its children's recorded results.

Receipt checks and receipt recovery, Verification and revision requests, integration of isolated work and
the end of a workflow task. `reconcile_loop` is the driver's step.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from contracts import status as run_status

if TYPE_CHECKING:  # Annotation only; the engine uses the host's bound class.
    from tasks.loop.client import AgentRuntime


def verification_request(
    host,
    state: dict[str, Any], work: dict[str, Any], directory: Path,
    addressed_finding_ids: Sequence[str] = (),
) -> Path:
    revision_context = ""
    if addressed_finding_ids:
        # Context only: the verifier still judges the whole request. Stable ids let Work,
        # the Human and the revision limit tell an unresolved finding from a new one.
        revision_context = f"""
Revision context:
- This Work run revises the Work that failed your Verification run {state.get('latestVerificationRunId')}.
- Finding IDs Work reports as addressed: {json.dumps(list(addressed_finding_ids), ensure_ascii=False)}
- Check each of them first, then regressions the revision may have caused and the rest of the request.
- A finding that is still unresolved keeps its original id; use a new id only for a new defect.
"""
    recovery_evidence = ""
    recovery = state.get("receiptRecovery")
    if isinstance(recovery, dict) and recovery.get("recoveryWorkRunId") == work.get("runId"):
        recovery_evidence = f"""
Receipt recovery evidence:
- Failed Work run: {recovery['failedWorkRunId']}
- Preserved failed result: {recovery['failedResultPath']}
- Preserved failed receipt: {recovery['failedReceiptPath']}
"""
    binding = state.get("execution", {}).get("taskBinding") or {}
    additions = [item for item in state.get("userRevisions", [])
                 if item.get("taskId") == binding.get("taskId") and item.get("status") == "delivered"]
    additions += [item for item in state.get("steering", [])
                  if item.get("taskId") == binding.get("taskId") and item.get("status") == "delivered"]
    addition_context = ("\nAccepted additions to this same task (check these as well as the original completion criteria):\n"
                        + json.dumps(additions, ensure_ascii=False, separators=(",", ":"))) if additions else ""
    return host.write_request(directory, f"verification-{work['runId']}.md", f"""Verify this Work result.

Original request: {state['originalRequestPath']}
Work run: {work['runId']}
Work result: {work['resultPath']}
Work receipt: {work['receiptPath']}
{revision_context}{recovery_evidence}{addition_context}
""")


def revision_request(host, state: dict[str, Any], verification: dict[str, Any], receipt: dict[str, Any], directory: Path) -> Path:
    findings = json.dumps(receipt["findings"], ensure_ascii=False, separators=(",", ":"))
    return host.write_request(directory, f"revision-{verification['runId']}.md", f"""Address these failed Verification findings.

Original request: {state['originalRequestPath']}
Previous Work run: {state['latestWorkRunId']}
Verification result: {verification['resultPath']}
Findings:
{findings}
""")


def receipt_recovery_request(
    host,
    state: dict[str, Any], failed: dict[str, Any], error: dict[str, Any], directory: Path,
) -> Path:
    finding_ids = json.dumps(state.get("pendingFindingIds", []), ensure_ascii=False)
    return host.write_request(directory, f"receipt-recovery-{failed['runId']}.md", f"""Recover from a receipt publication or validation failure without repeating Work effects.

Original request: {state['originalRequestPath']}
Failed Work run: {failed['runId']}
Preserved result: {failed['resultPath']}
Preserved receipt (absent when none was published): {failed['receiptPath']}
Failure: {error['code']}: {error['message']}
Required addressed finding IDs: {finding_ids}

Do not repeat any already performed tool effect, external action, or project modification.
Do not modify the failed run or its artifacts. Use the preserved evidence to return a
fresh result and a corrected receipt for this recovery run, delivered the way this
run's instructions require. In `changedPaths`, report
only project-root-relative paths changed by the failed Work; report runtime-only
artifacts in the detailed result and use an empty array when the project was untouched.
Capability outcomes must describe this recovery run; do not re-invoke a capability
merely to reproduce an earlier outcome.
""")


def recover_receipt(host, args: argparse.Namespace) -> dict[str, Any]:
    root = host.runs.resolve_project_root(args.project_root)
    path, _state = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if state["status"] == "cancelled":
            return host.public_state(state)
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        recovery = state.get("receiptRecovery")
        if isinstance(recovery, dict):
            if isinstance(state.get("pendingDispatch"), dict):
                child = host.complete_pending_dispatch(state, path, runtime)
                return host.public_state(state, child)
            if recovery.get("recoveryWorkRunId") is None:
                content = host.runs.safe_read_bytes(Path(recovery["requestPath"]), host.runs.MAX_REQUEST_BYTES)
                if hashlib.sha256(content).hexdigest() != recovery.get("requestHash"):
                    raise host.runs.ContractError("receipt_recovery_binding_invalid", "Receipt recovery request changed after intent publication")
                host.upgrade_execution_policy(state, path, args, root)
                host.dispatch(
                    state, path, runtime, role="work",
                    request_file=Path(recovery["requestPath"]),
                    recovery_of_run_id=recovery["failedWorkRunId"],
                )
                return host.public_state(state, state["currentChild"])
            if state.get("status") == "completed":
                return host.public_state(state)
            current = state.get("currentChild")
            recovery_is_current = (
                isinstance(current, dict)
                and current.get("runId") == recovery.get("recoveryWorkRunId")
            )
            verification_of_recovery_is_current = (
                isinstance(current, dict) and current.get("role") == "verification"
                and state.get("latestWorkRunId") == recovery.get("recoveryWorkRunId")
            )
            if not recovery_is_current and not verification_of_recovery_is_current:
                raise host.runs.ContractError("receipt_recovery_binding_invalid", "Recovery run no longer matches the loop child")
            child = runtime.status(current["agentId"], current["runId"])
            return host.public_state(state, child)
        request = host.prepare_receipt_recovery(state, path, runtime, root)
        # The accepted recovery intent is durable before any legacy policy publication.
        host.upgrade_execution_policy(state, path, args, root)
        host.dispatch(
            state, path, runtime, role="work", request_file=request,
            recovery_of_run_id=state["receiptRecovery"]["failedWorkRunId"],
        )
        return host.public_state(state, state["currentChild"])


def prepare_receipt_recovery(
    host,
    state: dict[str, Any], path: Path, runtime: AgentRuntime, root: Path, *, automatic: bool = False,
) -> Path:
    """Validate a loop stopped on an allowlisted receipt failure and durably record the recovery intent."""
    if state.get("status") != "runtime-error" or state.get("phase") != "control-plane-error":
        raise host.runs.ContractError("receipt_recovery_unavailable", "Loop is not stopped on a recoverable receipt failure")
    if state.get("pendingDispatch") is not None:
        raise host.runs.ContractError("receipt_recovery_ambiguous", "Loop has an unresolved dispatch intent")
    current = state.get("currentChild")
    if (
        not isinstance(current, dict) or current.get("role") != "work"
        or current.get("runId") != state.get("latestWorkRunId")
    ):
        raise host.runs.ContractError("receipt_recovery_binding_invalid", "Receipt recovery requires the failed latest Work child")
    failed = runtime.status(current["agentId"], current["runId"])
    error = state.get("controlPlaneError")
    if failed.get("status") != "failed" or not isinstance(error, dict) or failed.get("error") != error:
        raise host.runs.ContractError("receipt_recovery_unsafe", "Child state is active, ambiguous, or not an allowlisted receipt failure")
    error_code = error.get("code")
    legacy_path_error = (
        error_code == "receipt_invalid"
        and error.get("message") in host.LEGACY_PATH_CONTRACT_ERRORS
        and failed.get("capabilityBindingHash") is None
    )
    recoverable = error_code in host.RECEIPT_RECOVERY_ERRORS or legacy_path_error
    if error_code in {"receipt_missing", "receipt_format_invalid"} and failed.get("capabilityBindingHash") is not None:
        recoverable = False
    if not recoverable:
        raise host.runs.ContractError("receipt_recovery_unsafe", "Child receipt failure can contain unsafe test or capability evidence")
    session = host.runs.safe_read_json(host.runs.session_file(root, host.assigned_agent(state, "work")))
    if not isinstance(failed.get("sessionId"), str) or session.get("sessionId") != failed.get("sessionId"):
        raise host.runs.ContractError("receipt_recovery_session_invalid", "Failed Work run is not bound to the current Work session")
    request = host.receipt_recovery_request(state, failed, error, path.parent)
    request_hash = hashlib.sha256(host.runs.safe_read_bytes(request, host.runs.MAX_REQUEST_BYTES)).hexdigest()
    state["receiptRecovery"] = {
        "failedWorkRunId": failed["runId"],
        "failure": error,
        "failedResultPath": failed["resultPath"],
        "failedReceiptPath": failed["receiptPath"],
        "requestPath": str(request),
        "requestHash": request_hash,
        "recoveryWorkRunId": None,
        "requestedAt": host.now(),
        "dispatchedAt": None,
    }
    if automatic:
        state["receiptRecovery"]["automatic"] = True
    state["updatedAt"] = host.now()
    host.save_loop_state(path, state)
    return request


def automatic_receipt_recovery(
    host,
    state: dict[str, Any], path: Path, runtime: AgentRuntime, root: Path,
) -> dict[str, Any] | None:
    """Give Work one repair turn for a deterministic receipt defect instead of stopping the loop.

    Uses the explicit recovery's allowlist and durable dispatch. A task gets one recovery,
    automatic or explicit; a second receipt failure, or any other failure, stays stopped.
    """
    if state.get("execution", {}).get("receiptRecovery") != "auto" or state.get("receiptRecovery") is not None:
        return None
    try:
        request = host.prepare_receipt_recovery(state, path, runtime, root, automatic=True)
    except host.runs.ContractError:
        # Not an allowlisted, safely bound receipt failure: keep the recorded stop.
        return None
    host.dispatch(
        state, path, runtime, role="work", request_file=request,
        recovery_of_run_id=state["receiptRecovery"]["failedWorkRunId"],
    )
    return host.public_state(state, state["currentChild"])


def preserve_integration(host, state, path, code, message, files=None):
    """Work isolation: end the task without a Human wait, keeping every unmerged Work Unit branch and path."""
    value = state.get("taskWorkspaces", {}).get(state["execution"]["taskBinding"]["taskId"]) or {}
    preserved = [{"repositoryRoot": unit["repositoryRoot"], "targetBranch": unit["targetBranch"], "branch": unit["branch"],
                  "path": unit["path"], "phase": unit["phase"]} for unit in value.get("repositories", []) if unit["phase"] != "merged"]
    merged = [unit["repositoryRoot"] for unit in value.get("repositories", []) if unit["phase"] == "merged"]
    if value:
        value.update(preserved=True, preservedReason={"code": code, "message": message})
    workflow = state.get("workflow")
    if workflow:
        workflow["tasks"][workflow["index"]]["workStatus"] = "completed"
        # Later tasks may depend on the unmerged changes; they do not start.
        for remaining in workflow["tasks"][workflow["index"] + 1:]:
            remaining.update(workStatus="cancelled", verificationStatus="cancelled")
    summary = ("Work completed but was not merged (" + code + "): " + message + ". Preserved unmerged branches: "
               + "; ".join(item["branch"] + " at " + item["path"] + " (target " + item["targetBranch"] + " in " + item["repositoryRoot"] + ")" for item in preserved)
               + (". Already merged: " + ", ".join(merged) if merged else ""))
    if state.get("lifecycleVersion"):
        state["completion"] = {"work": "completed", "integration": "partial" if merged else "preserved",
                               "nextAction": "Resolve the recorded cause and reconcile the same loop"}
    state.update(status="runtime-error" if state.get("lifecycleVersion") else "completed", phase="ended", currentChild=None, controlPlaneError=None, updatedAt=host.now(),
                 terminalReason={"code": "integration_preserved", "message": summary, "cause": code,
                                 "preserved": preserved, "merged": merged, **({"files": files} if files else {})})
    host.save_loop_state(path, state)
    return host.public_state(state)


def hold_for_review(host, state, path) -> str | None:
    """An owner's isolated helper waits for the Human's merge or discard instead of integrating (workspace_review.py)."""
    if state["execution"].get("workReview") != "human":
        return None
    value = state.get("taskWorkspaces", {}).get(state["execution"]["taskBinding"]["taskId"])
    if not value:
        return None
    from tasks import workspace_review
    return workspace_review.hold(host.runs, state, value, lambda: host.save_loop_state(path, state))


def finish_workflow_task(host, state, path, runtime, reason):
    held = host.hold_for_review(state, path)
    if state.get("taskWorkspaces") and not held:
        state["phase"] = "integrating"
        if state.get("lifecycleVersion"):
            state["completion"] = {"work": "completed", "integration": "checking"}
        host.save_loop_state(path, state)
        from tasks import workspaces
        root = Path(state["projectRoot"])
        isolation = state["execution"].get("workIsolation") is True
        work = runtime.status(host.assigned_agent(state, "work"), state["latestWorkRunId"])
        receipt = host.runs.validate_receipt(root, work, agent_id=work["agentId"], run_id=work["runId"])
        if state.get("workflow") and work.get("status") == "completed":
            state["workflow"]["tasks"][state["workflow"]["index"]]["workStatus"] = "completed"
        try:
            outcome = workspaces.integrate(host.runs, state, work, receipt, lambda: host.save_loop_state(path, state))
        except host.runs.ContractError as error:
            if state.get("lifecycleVersion") and error.code == "task_integration_check_failed":
                units = state["taskWorkspaces"][state["execution"]["taskBinding"]["taskId"]]["repositories"]
                failed = [unit.get(stage + "CheckOperation") for unit in units for stage in ("work", "integration")
                          if (unit.get(stage + "CheckOperation") or {}).get("status") == "failed"]
                evidence = hashlib.sha256(json.dumps(failed, sort_keys=True).encode()).hexdigest()
                if failed and evidence not in state.get("integrationFailureRepairs", []):
                    state.setdefault("integrationFailureRepairs", []).append(evidence)
                    state.update(integrationRevisionPending=True, status="active", controlPlaneError=None)
                    request = host.write_request(path.parent, "check-repair-" + evidence + ".md",
                        host.runs.safe_read_bytes(Path(state["originalRequestPath"]), host.runs.MAX_REQUEST_BYTES).decode("utf-8")
                        + "\n\nRuntime integration checks failed. Repair these failures within the original scope, "
                        "rerun affected checks, and submit a new result. Preserve prior evidence.\n"
                        + json.dumps(failed, ensure_ascii=False))
                    host.dispatch(state, path, runtime, role="work", request_file=request)
                    return host.public_state(state, state["currentChild"])
            if error.code in host.INTEGRATION_WAIT_ERRORS:
                owners = getattr(error, "owners", [])
                verified_wait = bool(owners) and all(owner["evidence"] == "live" for owner in owners)
                attempts = state.get("integrationWaitAttempts", 0) + (0 if verified_wait else 1)
                state["integrationWaitAttempts"] = attempts
                state["integrationWait"] = {"code": error.code, "message": error.message,
                                            "attempts": attempts, "limit": host.INTEGRATION_WAIT_ATTEMPTS,
                                            "verifiedLive": verified_wait, "owners": owners}
                if attempts >= host.INTEGRATION_WAIT_ATTEMPTS and not state.get("lifecycleVersion"):
                    if isolation:
                        return host.preserve_integration(state, path, error.code + "_timeout", error.message)
                    state.update(status="runtime-error", controlPlaneError={"code": error.code + "_timeout", "message": error.message})
                else:
                    state.update(status="active", controlPlaneError=None, updatedAt=host.now())
                host.save_loop_state(path, state)
                return host.public_state(state)
            if isolation and error.code in host.PRESERVED_INTEGRATION_ERRORS:
                return host.preserve_integration(state, path, error.code, error.message, getattr(error, "files", None))
            raise
        state.pop("integrationWait", None)
        # Reconcile of a historical busy stop returns to the same completed Work.
        state.update(status="active", controlPlaneError=None)
        if outcome["status"] == "checking":
            host.save_loop_state(path, state)
            return host.public_state(state)
        if outcome["status"] == "target-changed":
            state["integrationRetries"] = state.get("integrationRetries", 0) + 1
            limit = state["execution"].get("maxRevisions") or host.DEFAULT_MAX_REVISIONS
            if state["integrationRetries"] > limit:
                if isolation:
                    return host.preserve_integration(state, path, "task_target_changed", "Target kept changing during checks")
                raise host.runs.ContractError("task_target_changed", "Target kept changing during checks; Work Units preserved for a decision")
            host.save_loop_state(path, state)
            return host.public_state(state)
        if outcome["status"] == "conflict":
            fingerprint = hashlib.sha256(host.runs.worktrees.git(outcome["unit"]["path"], "ls-files", "--unmerged", "-z").stdout).hexdigest()
            if state.get("lastIntegrationConflict") == fingerprint and isolation:
                return host.preserve_integration(state, path, "task_conflict_unresolved", "Conflict stages did not change after the Work revision", outcome["files"])
            if state.get("lastIntegrationConflict") == fingerprint:
                state.update(status="needs-human-decision", phase="waiting-human", controlPlaneError={"code": "task_conflict_unresolved", "message": "Conflict stages did not change after the Work revision; choose the unresolved semantics", "files": outcome["files"]})
                host.save_loop_state(path, state)
                return host.public_state(state)
            state["lastIntegrationConflict"] = fingerprint
            limit = state["execution"].get("maxRevisions")
            if limit and state.get("revisionCount", 0) >= limit and isolation:
                return host.preserve_integration(state, path, "task_conflict_revision_limit", "Conflict revision limit reached", outcome["files"])
            if limit and state.get("revisionCount", 0) >= limit:
                state.update(status="needs-human-decision", phase="waiting-human", controlPlaneError={"code": "task_conflict_revision_limit", "message": "Conflict revision limit reached; managed Work Units preserved", "files": outcome["files"]})
                host.save_loop_state(path, state)
                return host.public_state(state)
            unit = outcome["unit"]
            request = host.write_request(path.parent, "integration-revision-" + str(state.get("revisionCount", 0)) + ".md",
                host.runs.safe_read_bytes(Path(state["originalRequestPath"]), host.runs.MAX_REQUEST_BYTES).decode("utf-8")
                + "\n\nRuntime integration conflict in the SAME task/session. Repository: " + unit["repositoryRoot"]
                + "\nIsolated directory: " + unit["path"] + "\nCaptured base: " + unit["baseCommit"]
                + "\nLatest target: " + unit["targetBefore"] + "\nConflict files: " + json.dumps(outcome["files"])
                + "\nInspect Git stages 1/2/3 and the accepted original scope. Resolve only evidence-supported changes, explicitly git add the resolved files, and rerun the original checks. "
                + "Do not commit or choose ours/theirs blindly, overwrite whole unrelated files, weaken assertions, skip checks or change product/authority decisions. "
                + ("Work isolation is on: resolve the conflict yourself and never return needs-human-decision for it. Leave only semantically unresolvable files unstaged and explain them in the result; the runtime then preserves the unmerged branch. "
                   if isolation else "Return needs-human-decision with specific unresolved choices when necessary. ")
                + "Receipt paths stay original-project-relative. Runtime will commit, recheck and integrate.")
            state.update(integrationRevisionPending=True, revisionCount=state.get("revisionCount", 0) + 1,
                         latestVerificationRunId=None, lastVerificationDecision=None)
            host.save_loop_state(path, state)
            host.dispatch(state, path, runtime, role="work", request_file=request)
            return host.public_state(state, state["currentChild"])
    workflow = state.get("workflow")
    if workflow:
        task = workflow["tasks"][workflow["index"]]
        task["workStatus"] = "completed"
        if reason == "pass":
            task["verificationStatus"] = "completed"
        if not state.get("revisionOnlyTaskId") and workflow["index"] + 1 < len(workflow["tasks"]):
            workflow["index"] += 1
            next_task = workflow["tasks"][workflow["index"]]
            from tasks import binding as task_binding
            document = host.runs.safe_read_json(Path(state["execution"]["taskListPath"]))
            binding = task_binding.validate(document, next_task["id"], next_task["requestHash"])
            expected = task_binding.validate({"id": workflow["id"], "title": workflow["title"], "tasks": workflow["tasks"]}, next_task["id"], next_task["requestHash"])
            if binding != expected:
                raise host.runs.ContractError("task_binding_invalid", "The submitted task snapshot changed")
            state["execution"]["taskBinding"] = binding
            plans = state["execution"].get("workspacePlans", {})
            if plans:
                state["execution"]["workspacePlan"] = plans.get(next_task["id"], state["execution"].get("defaultWorkspacePlan") or {"mode": "shared"})
            state["execution"].pop("taskWorkspacePath", None)
            state.update(originalRequestPath=next_task["requestPath"], originalRequestHash=next_task["requestHash"],
                         latestWorkRunId=None, latestVerificationRunId=None, lastVerificationDecision=None,
                         pendingFindingIds=[], revisionCount=0, currentChild=None, humanSkip=None, receiptRecovery=None,
                         status="active", terminalReason=None)
            state.pop("lastIntegrationConflict", None)
            state.pop("integrationRetries", None)
            state.pop("integrationWait", None)
            state.pop("integrationWaitAttempts", None)
            host.dispatch(state, path, runtime, role="work", request_file=Path(next_task["requestPath"]))
            return host.public_state(state, state["currentChild"])
    state.update(status="completed", phase="ended", currentChild=None,
                 terminalReason={"code": reason, "message": "All submitted tasks completed"}, updatedAt=host.now())
    if state.pop("revisionOnlyTaskId", None):
        state["terminalReason"]["message"] = "The selected task revision completed; other task histories were preserved"
    if state.get("lifecycleVersion"):
        integration = {"pending": "review", "empty": "not-needed"}.get(held or "", "merged" if state.get("taskWorkspaces") else "not-requested")
        state["completion"] = {"work": "completed", "integration": integration,
                               "cleanupPending": any(u.get("cleanupPending") for v in state.get("taskWorkspaces", {}).values() for u in v["repositories"])}
    host.save_loop_state(path, state)
    return host.public_state(state)


def review_workspace(host, args: argparse.Namespace) -> dict[str, Any]:
    """`loop.py workspace --action merge|discard`: the Human's decision on a helper worktree waiting for review."""
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("workspace_review_unauthorized", "Merging or discarding a helper's worktree is the Human's decision")
    root = host.runs.resolve_project_root(args.project_root)
    path, _state = host.read_state(root, args.work_agent, args.loop_id)
    from tasks import workspace_review
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        value = state.get("taskWorkspaces", {}).get(state["execution"]["taskBinding"]["taskId"]) if state.get("execution", {}).get("taskBinding") else None
        if state.get("status") not in run_status.CLOSED or not value:
            raise host.runs.ContractError("workspace_review_unavailable", "This helper's worktree is not waiting for a merge or discard")
        save = lambda: host.save_loop_state(path, state)  # noqa: E731 - the same save as the engine's
        outcome = (workspace_review.merge if args.action == "merge" else workspace_review.discard)(host.runs, state, value, save)
        value["review"].setdefault("history", []).append({"action": args.action, "at": host.now(), "status": outcome["status"],
                                                          "authorizationReference": args.authorization_reference})
        if state.get("completion"):
            state["completion"]["integration"] = {"merged": "merged", "discarded": "discarded"}.get(outcome["status"], "review")
        state["updatedAt"] = host.now()
        save()
        return {**host.public_state(state), "workspaceReview": outcome}


def review_draft(host, args: argparse.Namespace) -> dict[str, Any]:
    """Record a Human decision on a legacy pending Scribe draft review; new loops record none and await no review."""
    if args.actor != "human" or not args.authorization_reference.strip() or not args.decision_evidence.strip():
        raise host.runs.ContractError("draft_review_unauthorized", "A draft review decision requires Human authorization and evidence")
    root = host.runs.resolve_project_root(args.project_root)
    path, _state = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        review = state.get("draftReview")
        if state.get("status") != "completed" or not isinstance(review, dict) or review.get("status") != "pending":
            raise host.runs.ContractError("draft_review_unavailable", "The loop has no legacy pending Scribe draft review")
        review.update(status=args.decision, decidedAt=host.now(), authorizationReference=args.authorization_reference,
                      decisionEvidence=args.decision_evidence, **({"note": args.note} if args.note else {}))
        state["updatedAt"] = host.now()
        host.save_loop_state(path, state)
        return host.public_state(state)


def reconcile_loop(host, args: argparse.Namespace) -> dict[str, Any]:
    root = host.runs.resolve_project_root(args.project_root)
    path, state = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if state["status"] in run_status.CLOSED:
            if state["status"] == "completed" and state.get("lifecycleVersion"):
                from tasks import workspaces
                for value in state.get("taskWorkspaces", {}).values():
                    if any(unit.get("cleanupPending") for unit in value["repositories"]):
                        workspaces.cleanup(host.runs, state, value, lambda: host.save_loop_state(path, state))
                if state.get("completion"):
                    state["completion"]["cleanupPending"] = any(unit.get("cleanupPending") for value in state.get("taskWorkspaces", {}).values() for unit in value["repositories"])
                    host.save_loop_state(path, state)
            return host.public_state(state)
        host.upgrade_execution_policy(state, path, args, root)
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        if isinstance(state.get("pendingDispatch"), dict):
            child = host.complete_pending_dispatch(state, path, runtime)
            return host.public_state(state, child)
        if state.get("userRevisionPending") and not state.get("currentChild"):
            revision = next(item for item in state["userRevisions"] if item["id"] == state["userRevisionPending"])
            request = Path(revision["requestPath"])
            if hashlib.sha256(host.runs.safe_read_bytes(request, host.runs.MAX_REQUEST_BYTES)).hexdigest() != revision.get("deltaHash"):
                raise host.runs.ContractError("revision_binding_invalid", "The accepted correction changed before preparation completed")
            host.prepare_dispatch(state, path, role="work", request_file=request)
            child = host.complete_pending_dispatch(state, path, runtime)
            return host.public_state(state, child)
        current = state.get("currentChild")
        if not current and state.get("lifecycleVersion") and (state.get("completion") or {}).get("integration") in {"preserved", "partial", "checking"}:
            return host.finish_workflow_task(state, path, runtime, "work-completed")
        if not isinstance(current, dict):
            raise host.runs.ContractError("loop_state_invalid", "active loop has no child")
        child = runtime.status(current["agentId"], current["runId"])
        if child["status"] not in host.CHILD_TERMINAL:
            return host.public_state(state, child)
        if (child["status"] == "needs-human-decision" and current["role"] == "work" and state.get("lastIntegrationConflict")
                and state.get("execution", {}).get("workIsolation") is True):
            # Work isolation never waits for a Human on conflicts; the unmerged branch stays for inspection.
            return host.preserve_integration(state, path, "task_conflict_unresolved", "Work could not resolve the integration conflict")
        if child["status"] == run_status.CANCELLED:
            # Someone cancelled the run itself (an owner's cancel): the task ends cancelled, not as an error.
            return host.end_cancelled_child(state, path, current, child)
        if child["status"] != "completed":
            if state.get("lifecycleVersion") and child["status"] == "needs-human-decision":
                from tasks import decisions
                decision = decisions.capture(host.runs, state, child)
                # Correct only an explicitly classified request to reauthorize
                # this task. Never infer authority from question wording.
                correction_key = state["execution"]["taskBinding"]["taskId"] + ":" + current["role"]
                if (decision["kind"] == "approval" and decision.get("scope") == "task-execution"
                        and decision["policy"].get("humanApprovalPolicy") == "bypass"
                        and correction_key not in state.get("approvalCorrections", [])):
                    state.setdefault("approvalCorrections", []).append(correction_key)
                    decision.update(status="answered", response={"answer": "Execute the already authorized bounded task under the captured bypass policy. Do not expand scope or bypass missing credentials.",
                                    "authorizationReference": "captured-task-policy", "evidence": decision["policy"]})
                    return host.resume_decision(state, path, decision, runtime)
            if state.get("workflow"):
                state["workflow"]["tasks"][state["workflow"]["index"]]["workStatus" if current["role"] == "work" else "verificationStatus"] = "blocked" if child["status"] == "needs-human-decision" else child["status"]
            state.update({
                "status": "needs-human-decision" if child["status"] == "needs-human-decision" else "runtime-error",
                "phase": "waiting-human" if child["status"] == "needs-human-decision" else "control-plane-error",
                "controlPlaneError": child.get("error") or {
                    "code": child["status"],
                    "message": "managed child did not complete",
                },
                "updatedAt": host.now(),
            })
            host.save_loop_state(path, state)
            if current["role"] == "work" and child["status"] == "failed":
                recovered = host.automatic_receipt_recovery(state, path, runtime, root)
                if recovered is not None:
                    return recovered
            return host.public_state(state, child)
        directory = path.parent
        if current["role"] == "work":
            receipt = host.runs.validate_receipt(root, child, agent_id=current["agentId"], run_id=current["runId"])
            if any(item["status"] == "queued" for item in state.get("steering", [])):
                state["steeringContinuationPending"] = True
                host.dispatch(state, path, runtime, role="work", request_file=Path(state["originalRequestPath"]))
                return host.public_state(state, state["currentChild"])
            pending_findings = set(state.get("pendingFindingIds", []))
            if not pending_findings.issubset(set(receipt["addressedFindingIds"])):
                raise host.runs.ContractError("finding_binding_invalid", "Work receipt omitted failed Verification findings")
            if state.get("execution", {}).get("taskMode") in ("work", "plan-work"):
                return host.finish_workflow_task(state, path, runtime, "work-completed")
            if isinstance(state.get("humanSkip"), dict):
                if state.get("taskWorkspaces"):
                    return host.finish_workflow_task(state, path, runtime, "human-skip")
                if state.get("workflow"):
                    workflow = state["workflow"]
                    workflow["tasks"][workflow["index"]]["workStatus"] = "completed"
                    workflow["tasks"][workflow["index"]]["verificationStatus"] = "cancelled"
                    for remaining in workflow["tasks"][workflow["index"] + 1:]:
                        remaining.update(workStatus="cancelled", verificationStatus="cancelled")
                state.update({"status": "completed", "phase": "ended", "currentChild": None, "terminalReason": {"code": "human-skip", "message": "Human skipped Verification"}, "updatedAt": host.now()})
                host.save_loop_state(path, state)
                return host.public_state(state)
            if state.get("workflow"):
                state["workflow"]["tasks"][state["workflow"]["index"]]["workStatus"] = "completed"
            request = host.verification_request(state, child, directory, state.get("pendingFindingIds", []))
            state["pendingFindingIds"] = []
            host.dispatch(state, path, runtime, role="verification", request_file=request, verified_work_run_id=child["runId"])
            return host.public_state(state, state["currentChild"])
        if current["role"] != "verification":
            raise host.runs.ContractError("loop_state_invalid", "child role is outside the graph")
        receipt = host.runs.validate_receipt(root, child, agent_id=current["agentId"], run_id=current["runId"])
        if receipt["decision"] == "pass":
            state["lastVerificationDecision"] = "pass"
            return host.finish_workflow_task(state, path, runtime, "pass")
        if state.get("workflow"):
            state["workflow"]["tasks"][state["workflow"]["index"]]["verificationStatus"] = "pending"
        state["lastVerificationDecision"] = "fail"
        state["pendingFindingIds"] = [finding["id"] for finding in receipt["findings"]]
        limit = state.get("execution", {}).get("maxRevisions")
        if limit and state.get("revisionCount", 0) >= limit:
            # Further automatic rounds rarely converge; stop with the evidence for a Human decision.
            if state.get("workflow"):
                state["workflow"]["tasks"][state["workflow"]["index"]]["verificationStatus"] = "blocked"
            state.update({
                "status": "needs-human-decision",
                "phase": "waiting-human",
                "controlPlaneError": {
                    "code": "revision_limit_reached",
                    "message": (
                        f"Verification still fails after {limit} Work revision(s); open findings: "
                        + ", ".join(state["pendingFindingIds"])
                        + ". A Human authorizes more with `loop.py extend-revisions` or ends it with `loop.py close`."
                    ),
                },
                "revisionLimitFindings": [
                    {"id": finding["id"], "path": finding["path"], "problem": finding["problem"][:500]}
                    for finding in receipt["findings"]
                ],
                "updatedAt": host.now(),
            })
            host.save_loop_state(path, state)
            return host.public_state(state, child)
        request = host.revision_request(state, child, receipt, directory)
        state["revisionCount"] = state.get("revisionCount", 0) + 1
        host.dispatch(state, path, runtime, role="work", request_file=request)
        return host.public_state(state, state["currentChild"])


def end_cancelled_child(host, state: dict[str, Any], path: Path, current: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """End the loop as cancelled because its child run was cancelled; the caller holds `.loop.lock`.

    The same shape as a Human's `stop-task`, with the run named as the reason. The dispatch records stay.
    """
    role = current.get("role", "work")
    workflow = state.get("workflow")
    if workflow:
        for index, task in enumerate(workflow["tasks"][workflow["index"]:]):
            for key in ("workStatus", "verificationStatus"):
                if task.get(key) not in run_status.OUTCOMES | {None} or (index == 0 and key == ("workStatus" if role == "work" else "verificationStatus")):
                    task[key] = run_status.CANCELLED
    state.update(status=run_status.CANCELLED, phase="ended", controlPlaneError=None, updatedAt=host.now(), terminalReason={
        "code": "child-cancelled", "message": "The " + role + " run was cancelled",
        "agentId": current.get("agentId"), "runId": child.get("runId") or current.get("runId"), "recordedAt": host.now()})
    host.save_loop_state(path, state)
    return host.public_state(state, child)
