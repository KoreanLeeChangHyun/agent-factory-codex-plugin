"""Starting a loop.

Resolves the task (an announced task list or a single brief), the role models and the execution policy,
accepts the loop once per acceptance identity, and dispatches the first run.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

from contracts import status as run_status
from tasks.modes import WORK_PROFILES, check_designer_model


def start_loop(host, args: argparse.Namespace) -> dict[str, Any]:
    # Work-area domains were removed (Human decision 2026-11-05, message 67c80d43): a worker needs no domain.
    return host.accept_loop(args)


def resolve_role_models(host, args, root, document, parent) -> dict[str, Any]:
    """Apply the Human's registered role models captured with the Main run (host --agent-models).

    A role with several candidates and the stored `selection` `contracts.former_conductor.OWNER_CHOOSES` takes the candidate Main passes with its reason; a fixed
    role takes its own model; an explicit model Main passes always wins. Unset effort and Fast come from the chosen
    candidate. The records are kept with the loop as selection evidence; they change no permission or route.
    """
    from tasks.models import candidates as model_candidates
    if not parent:
        return {}
    captured = host.runs.safe_read_json(host.runs.state_file(root, parent["agentId"], parent["runId"])).get(
        "executionOptions", {}).get("agentModels") or {}
    if not captured:
        return {}
    first = next((task for task in document.get("tasks", []) if isinstance(task, dict)), {})
    profile = getattr(args, "work_profile", None) or ((first.get("allocation") or {}).get("profile") or {}).get("id") or "work"
    roles = [("work", profile)] + ([("verification", "verification")] if getattr(args, "verification_agent", None) else [])
    records = {}
    for role, setting_role in roles:
        explicit = {"model": getattr(args, role + "_model", None), "reasoningEffort": getattr(args, role + "_reasoning_effort", None),
                    "fast": getattr(args, role + "_fast", None)}
        try:
            record = model_candidates.resolve(captured, setting_role, explicit=explicit, reason=getattr(args, role + "_model_reason", None),
                                              image_need=getattr(args, "work_image_need", None) if role == "work" else None)
        except ValueError as error:
            raise host.runs.ContractError("model_choice_invalid", str(error)) from error
        if record is None:
            continue
        records[role] = record
        for field, argument in (("model", "_model"), ("reasoningEffort", "_reasoning_effort"), ("fast", "_fast")):
            if getattr(args, role + argument, None) is None and record["selected"].get(field) is not None:
                setattr(args, role + argument, record["selected"][field])
    return records


def record_model_recommendations(host, args, root, document, parent) -> str | None:
    """Record the detected-model recommendation in each allocation that names a taskType.

    Returns the Work model to apply when nothing was specified: the recommendation for a single-task
    loop, or the Human's captured role model that Main did not pass. Explicit models are never replaced.
    """
    tasks = [task for task in document.get("tasks", []) if isinstance(task, dict) and isinstance(task.get("allocation"), dict)]
    if any("modelRecommendation" in task["allocation"] for task in tasks):
        raise host.runs.ContractError("task_allocation_invalid", "modelRecommendation is recorded by the runtime, not submitted")
    typed = [task for task in tasks if "taskType" in task["allocation"]]
    if not typed:
        return None
    from tasks.models import affinity as model_affinity
    catalog = host.runs.safe_read_json(args.model_catalog_file) if getattr(args, "model_catalog_file", None) else None
    runtime_root = Path(host.runs.runtime_paths.resolve(root, create=True)["runtimeRoot"])
    table, reference, problem = model_affinity.load_table(runtime_root)
    captured = {}
    if parent:
        captured = host.runs.safe_read_json(host.runs.state_file(root, parent["agentId"], parent["runId"])).get(
            "executionOptions", {}).get("agentModels") or {}
    session_path = host.runs.session_file(root, args.work_agent)
    session_provider = host.runs.safe_read_json(session_path).get("provider", "codex") if session_path.exists() else None
    override = None
    for task in typed:
        allocation = task["allocation"]
        profile = getattr(args, "work_profile", None) or (allocation.get("profile") or {}).get("id")
        # Explore and Scribe fall back to the workLight setting, as in the host's role settings.
        human = (captured.get(profile) or {}).get("model") or (
            (captured.get("workLight") or {}).get("model") if profile in {"explore", "scribe"} else None)
        explicit = getattr(args, "work_model", None) or getattr(args, "model", None)
        apply = len(document["tasks"]) == 1
        allocation["modelRecommendation"] = record = model_affinity.recommend(
            catalog, table, reference, allocation["taskType"], specified=explicit or human,
            session_provider=session_provider, apply=apply, problem=problem)
        if apply and not explicit and record["selected"]:
            override = record["selected"]
    return override


def retry_origin(host, root: Path, value: str | None, parent: dict[str, Any] | None) -> dict[str, str] | None:
    """The failed loop this loop takes over (`--retry-of WORK_AGENT/LOOP_ID`), checked; None without the flag.

    Single chat 2026-12-08 (Human answer "1" to the retry question): a chat counts a failed helper whose task Main gave to
    another helper as handed over, not failed. The link is only what Main declares here, never inferred from titles or
    names: the named loop must be one of this project's loops, ended in failure (`FAULTED`), and started by the same
    Main agent as this loop.
    """
    if value is None:
        return None
    worker, _, loop_id = value.partition("/")
    if not (worker and loop_id) or "/" in loop_id:
        raise host.runs.ContractError("retry_origin_invalid", "--retry-of must be WORK_AGENT/LOOP_ID")
    if parent is None:
        raise host.runs.ContractError("retry_origin_invalid", "--retry-of links loops of one Main run; start it from Main")
    try:
        _path, origin = host.read_state(root, worker, loop_id)
    except (host.runs.ContractError, OSError, ValueError) as error:
        raise host.runs.ContractError("retry_origin_invalid", "--retry-of names no loop of this project") from error
    if origin.get("status") not in run_status.FAULTED:
        raise host.runs.ContractError("retry_origin_invalid", "--retry-of names a loop that did not end in failure")
    recorded = origin.get("parentStatePath")
    parts = recorded.split(os.sep) if isinstance(recorded, str) else []
    if len(parts) < 4 or parts[-3] != "runs" or parts[-4] != parent["agentId"]:
        raise host.runs.ContractError("retry_origin_invalid", "--retry-of names a loop another Main agent started")
    return {"workAgentId": worker, "loopId": loop_id}


def accept_loop(host, args: argparse.Namespace) -> dict[str, Any]:
    args.work_isolation_enabled = host.work_isolation(args)
    args.captured_allocation = host.runs.safe_read_json(args.allocation_file) if getattr(args, "allocation_file", None) else None
    document = host.runs.safe_read_json(args.task_list_file) if getattr(args, "task_list_file", None) else None
    declared = host.runs.safe_read_json(args.workspace_file) if getattr(args, "workspace_file", None) else next((task.get("workspace") for task in (document or {}).get("tasks", []) if task.get("id") == getattr(args, "task_id", None)), None)
    acceptance_id = getattr(args, "acceptance_id", None)
    if acceptance_id is not None:
        host.runs.validate_id(acceptance_id, host.runs.AGENT_ID, "acceptance_id")
    if declared is None:
        if args.work_isolation_enabled:
            raise host.runs.ContractError("task_workspace_required", "Work isolation is on; supply --workspace-file with a code or read-only plan")
        if acceptance_id is None:
            return host.start_loop_captured(args)
    root = host.runs.resolve_project_root(args.project_root)
    host.runs.runtime_paths.resolve(root, create=True)
    host.runs.validate_id(args.work_agent, host.runs.AGENT_ID, "work_agent")
    from tasks import workspaces
    selected = None
    parent = host.runs.managed_parent_identity(root)
    if parent:
        selected = host.runs.load_session(root, parent["agentId"]).get("worktree")
    from tasks import workspace_review
    # An owner's isolated helper waits for the Human's merge, so its plan needs no integration checks.
    args.work_review = workspace_review.human_review(host.runs, root, args.work_isolation_enabled, len((document or {}).get("tasks", [])) or 1)
    captured = workspaces.plan(root, declared, selected, args.work_isolation_enabled, checks_required=not args.work_review) if declared is not None else None
    if captured is not None:
        args.captured_workspace_plan = captured
    if captured is not None and captured["mode"] != "code" and acceptance_id is None:
        return host.start_loop_captured(args)
    agent = host.runs.agent_directory(root, args.work_agent, create=True)
    with host.runs.file_lock(agent / ".task-workspace-start.lock"):
        request_hash = hashlib.sha256(host.runs.safe_read_bytes(args.request_file, host.runs.MAX_REQUEST_BYTES)).hexdigest()
        acceptance = {"requestHash": request_hash, "workspace": captured,
                      "taskDocument": document, **({"allocation": args.captured_allocation} if args.captured_allocation is not None else {}), "options": {key: value for key, value in vars(args).items() if key in (
                          "task_id", "task_mode", "work_agent", "verification_agent", "work_model", "verification_model",
                          "work_reasoning_effort", "verification_reasoning_effort", "work_fast", "verification_fast", "work_provider", "verification_provider", "work_human_approval_policy", "verification_human_approval_policy",
                          "work_execution_mode", "verification_execution_mode", "work_profile", "max_revisions", "receipt_recovery", "retry_of")},
                      **({"workIsolation": True} if args.work_isolation_enabled else {})}
        if acceptance_id is not None:
            acceptance["acceptanceId"] = acceptance_id
        args.workspace_acceptance_key = hashlib.sha256(json.dumps(acceptance, sort_keys=True).encode()).hexdigest()
        for previous_path in sorted((agent / "loops").glob("*/state.json")):
            previous = host.runs.safe_read_json(previous_path)
            binding = previous.get("execution", {}).get("taskBinding") or {}
            same_identity = (previous.get("acceptanceId") == acceptance_id if acceptance_id is not None else
                             document is not None and binding.get("workflowId") == document.get("id") and binding.get("taskId") == getattr(args, "task_id", None))
            if not same_identity:
                continue
            if (previous.get("acceptedRequestHash", previous.get("originalRequestHash")) != request_hash or
                    previous.get("workspaceAcceptanceKey") != args.workspace_acceptance_key or previous["execution"]["taskMode"] != args.task_mode or
                    previous.get("verificationAgentId") != args.verification_agent):
                raise host.runs.ContractError("task_workspace_acceptance_collision", "This task was already accepted with different workspace or route bindings")
            # A retried start returns the accepted loop; it must not launch a second driver for it.
            args.accepted_existing_loop = True
            return host.public_state(previous)
        return host.start_loop_captured(args)


def start_loop_captured(host, args: argparse.Namespace) -> dict[str, Any]:
    # The team assignment lock spans the worker check until the new loop is saved, never the dispatch.
    with contextlib.ExitStack() as assignment:
        args.team_assignment_hold = assignment
        return host._start_loop_captured(args)


def _start_loop_captured(host, args: argparse.Namespace) -> dict[str, Any]:
    root = host.runs.resolve_project_root(args.project_root)
    host.runs.validate_id(args.work_agent, host.runs.AGENT_ID, "work_agent")
    mode = getattr(args, "task_mode", "work-verification")
    if mode not in ("work", "plan-work") and not args.verification_agent:
        raise host.runs.ContractError("verification_agent_required", "This route requires Verification")
    if args.verification_agent:
        host.runs.validate_id(args.verification_agent, host.runs.AGENT_ID, "verification_agent")
    if args.work_agent == args.verification_agent:
        raise host.runs.ContractError("agent_identity_conflict", "Work and Verification require different Agent sessions")
    max_revisions = getattr(args, "max_revisions", host.DEFAULT_MAX_REVISIONS)
    if type(max_revisions) is not int or max_revisions < 0:
        raise host.runs.ContractError("revision_limit_invalid", "--max-revisions must be 0 (unlimited) or a positive integer")
    work_profile = getattr(args, "work_profile", None)
    if work_profile is not None and work_profile not in WORK_PROFILES:
        raise host.runs.ContractError("work_profile_invalid", "--work-profile must be " + ", ".join(WORK_PROFILES))
    request = host.runs.safe_read_bytes(args.request_file, host.runs.MAX_REQUEST_BYTES)
    if not request.decode("utf-8").strip():
        raise host.runs.ContractError("request_invalid", "request must not be empty")
    from tasks import binding as task_binding
    if (getattr(args, "task_list_file", None) is None) != (not getattr(args, "task_id", None)):
        raise host.runs.ContractError("task_binding_required", "--task-list-file and --task-id are supplied together")
    parent = host.runs.managed_parent_identity(root)
    if getattr(args, "task_list_file", None) is None:
        # Orchestrator dispatch: one brief, one task. The runtime derives the list so Main
        # writes no task-list JSON or announcement; the panel still shows this single task.
        submitted_document = task_binding.brief_document(request.decode("utf-8"),
            getattr(args, "captured_allocation", None))
        args.task_id = submitted_document["tasks"][0]["id"]
        if parent is not None:
            with host.runs.file_lock(host.runs.agent_directory(root, parent["agentId"]) / ".dispatch.lock"):
                host.runs.require_current_parent_conversation(root, parent)
    else:
        if getattr(args, "allocation_file", None):
            raise host.runs.ContractError("task_allocation_invalid", "Use task entries allocation with --task-list-file; --allocation-file is brief-only")
        # Read once, normalize a private snapshot, and hash exactly the bytes we retain.
        submitted_document = host.runs.safe_read_json(args.task_list_file)
        if parent is not None:
            from tasks import announcement as task_announcement
            with host.runs.file_lock(host.runs.agent_directory(root, parent["agentId"]) / ".dispatch.lock"):
                host.runs.require_current_parent_conversation(root, parent)
                task_announcement.check_submission(host.runs.safe_read_json,
                    host.runs.state_file(root, parent["agentId"], parent["runId"]), parent, submitted_document)
    retry_of = host.retry_origin(root, getattr(args, "retry_of", None), parent)
    if work_profile == "designer" and getattr(args, "work_image_need", None) is None:
        args.work_image_need = "image-tool"  # the Designer's work is generated images
    # Registered role candidates resolve first, so a recommendation treats the chosen model as specified.
    model_selection = host.resolve_role_models(args, root, submitted_document, parent)
    work_model_override = host.record_model_recommendations(args, root, submitted_document, parent)
    if work_profile == "designer":
        # The Designer makes images, so it runs only on an OpenAI or Google model and has no fallback to another role's
        # model (Human request 2026-10-21, message c1c85ffb). A reused designer session keeps its checked model.
        session_path = host.runs.session_file(root, args.work_agent)
        designer_model = (getattr(args, "work_model", None) or getattr(args, "model", None) or work_model_override
                          or (host.runs.safe_read_json(session_path).get("model") if session_path.exists() else None))
        if not designer_model:
            raise host.runs.ContractError("designer_model_required", "Pass the Designer's OpenAI or Google model with --work-model; it has no fallback")
        check_designer_model(designer_model)
    task_document, binding = task_binding.resolve(
        submitted_document, args.task_id, hashlib.sha256(request).hexdigest())
    from tasks import workspaces
    workspace_plan = getattr(args, "captured_workspace_plan", None)
    tasks = task_document["tasks"]
    selected_unit = host.runs.load_session(root, parent["agentId"]).get("worktree") if parent else None
    isolation = getattr(args, "work_isolation_enabled", False)
    from tasks import workspace_review
    review = getattr(args, "work_review", None)
    if review is None:
        review = workspace_review.human_review(host.runs, root, isolation, len(tasks))
    workspace_plans = {task["id"]: workspaces.plan(root, task["workspace"], selected_unit, isolation, checks_required=not review) for task in tasks if "workspace" in task}
    workspace_plan = workspace_plans.get(args.task_id, workspace_plan)
    if isolation and any(task["id"] not in workspace_plans for task in tasks) and not getattr(args, "captured_workspace_plan", None):
        raise host.runs.ContractError("task_workspace_required", "Work isolation is on; every task requires a code or read-only workspace plan")
    if args.task_id != tasks[0]["id"]:
        raise host.runs.ContractError("task_order_invalid", "Submit the first task; the engine executes the whole list in order")
    host.validate_assignments(tasks, root, args.work_agent, args.verification_agent)
    for task in tasks:
        task.setdefault("workAgentId", args.work_agent)
        if args.verification_agent:
            task.setdefault("verificationAgentId", args.verification_agent)
    team = host.team
    reused = host.runs.session_file(root, args.work_agent).exists()
    recommendation = ((submitted_document["tasks"][0].get("allocation") or {}).get("modelRecommendation") or {})
    if reused and work_model_override and recommendation.get("status") != "human-specified":
        # A reused worker keeps its own model; only an explicit or Human-specified model is applied to it.
        work_model_override = None
    work_mode = getattr(args, "work_execution_mode", None)
    requirements = {key: value for key, value in {
        "model": getattr(args, "work_model", None) or (getattr(args, "model", None) if not reused else None) or work_model_override,
        "reasoningEffort": getattr(args, "work_reasoning_effort", None), "fast": getattr(args, "work_fast", None),
        "workProfile": work_profile, "provider": getattr(args, "work_provider", None),
        "humanApprovalPolicy": ("bypass" if work_mode == "bypass" else "required") if work_mode else None}.items() if value is not None}
    args.team_assignment_hold.enter_context(team.assignment_lock(host.runs, root))
    team_assignment = team.check_start(host.runs, root, task_document["id"], tasks, requirements, args.verification_agent)
    binding = task_binding.validate(task_document, args.task_id, hashlib.sha256(request).hexdigest())
    task_requests = []
    for index, task in enumerate(tasks):
        content = request if index == 0 else host.runs.safe_read_bytes(Path(task["requestFile"]), host.runs.MAX_REQUEST_BYTES) if isinstance(task.get("requestFile"), str) else None
        if content is None or not content.decode("utf-8").strip():
            raise host.runs.ContractError("task_request_invalid", "Every subsequent task requires a matching requestFile before execution")
        task["requestHash"] = hashlib.sha256(content).hexdigest()
        task_requests.append(content)
    loop_id = f"loop-{uuid.uuid4().hex[:16]}"
    directory = host.loop_directory(root, args.work_agent, loop_id, create=True)
    # Establish the per-loop lock as part of loop creation so later rejected
    # control-plane operations never create a new artifact.
    with host.runs.file_lock(directory / ".loop.lock"):
        pass
    workflow_tasks = []
    for index, (task, content) in enumerate(zip(tasks, task_requests, strict=False)):
        request_path = directory / f"task-{index}.md"
        host.runs.atomic_write(request_path, content)
        workflow_tasks.append({**task, "requestPath": str(request_path), "workStatus": "pending", "verificationStatus": "pending",
                               "requestRevision": 1, "userRevisionCount": 0})
    task_list_path = directory / "task-list.json"
    host.runs.atomic_write_json(task_list_path, task_document)
    original = directory / "original-request.md"
    host.runs.atomic_write(original, request)
    policy = host.runs.resolve_execution_policy(args, root)
    policy_path = directory / "execution-policy.json"
    host.runs.atomic_write_json(policy_path, policy)
    role_permissions = {}
    for role in ("work", "verification"):
        permission_mode = getattr(args, role + "_execution_mode", None)
        permission_file = getattr(args, role + "_execution_policy_file", None)
        human_policy = getattr(args, role + "_human_approval_policy", None)
        if permission_mode is not None and permission_file is not None:
            raise host.runs.ContractError('execution_policy_mismatch', 'Select either a role mode or an exact captured role policy')
        if permission_mode is None and permission_file is None and human_policy is None:
            continue
        locator = os.environ.get(host.runs.execution_policy.PARENT_STATE_ENV)
        if locator:
            captured = host.runs.safe_read_json(Path(locator)).get("executionOptions", {}).get("agentPermissions", {}).get(role)
            if captured is not None and permission_mode is not None and permission_mode != captured:
                raise host.runs.ContractError("execution_policy_mismatch", "Role permission mode differs from captured Human selection")
            parent_record = host.runs.safe_read_json(Path(locator))
            captured_human = 'bypass' if captured == 'bypass' else 'required' if captured else parent_record.get('humanApprovalPolicy', 'required')
            if human_policy is not None and human_policy != captured_human:
                raise host.runs.ContractError('execution_policy_mismatch', 'Role Human approval policy differs from captured authorization')
        if permission_file is not None:
            selected = host.runs.execution_policy.normalize(host.runs.safe_read_json(permission_file))
        else:
            selected = host.runs.execution_policy.role_policy(permission_mode or 'cli-default', policy, root)
        authorized = host.runs.execution_policy.authorized_role_policy(role, policy, str(root))
        if os.environ.get(host.runs.execution_policy.PARENT_STATE_ENV) and selected != (authorized or policy):
            raise host.runs.ContractError("execution_policy_mismatch", "Role permissions differ from captured Human selection")
        role_path = directory / f"{role}-execution-policy.json"
        host.runs.atomic_write_json(role_path, selected)
        role_permissions[role] = {"policy": selected, "path": str(role_path), "humanApprovalPolicy": human_policy or ("bypass" if permission_mode == "bypass" else "required")}
    capability_bindings: dict[str, dict[str, str | None]] = {}
    for role in ("work", "verification"):
        _binding_document, binding_bytes = host.runs.read_capability_bindings(
            getattr(args, f"{role}_capability_binding_file", None)
        )
        binding_path = None
        binding_hash = None
        if binding_bytes is not None:
            binding_path = directory / f"{role}-capability-bindings.json"
            host.runs.atomic_write(binding_path, binding_bytes)
            binding_hash = hashlib.sha256(binding_bytes).hexdigest()
        capability_bindings[role] = {
            "path": str(binding_path) if binding_path else None,
            "hash": binding_hash,
        }
    created = host.now()
    path = directory / "state.json"
    state = {
        "schemaVersion": host.SCHEMA_VERSION,
        "lifecycleVersion": 1,
        "loopId": loop_id,
        "status": "active",
        "phase": "starting",
        **({"requestedBy": args.requested_by} if getattr(args, "requested_by", None) else {}),
        "projectRoot": str(root),
        "statePath": str(path),
        "originalRequestPath": str(original),
        "originalRequestHash": hashlib.sha256(request).hexdigest(),
        "acceptedRequestHash": hashlib.sha256(request).hexdigest(),
        **({"workspaceAcceptanceKey": args.workspace_acceptance_key} if getattr(args, "workspace_acceptance_key", None) else {}),
        **({"acceptanceId": args.acceptance_id} if getattr(args, "acceptance_id", None) else {}),
        # The failed loop of the same Main whose task this loop takes over (`--retry-of`); absent otherwise.
        **({"retryOf": retry_of} if retry_of else {}),
        "capabilityBindings": capability_bindings,
        "workAgentId": args.work_agent,
        "verificationAgentId": args.verification_agent,
        "latestWorkRunId": None,
        "latestVerificationRunId": None,
        "lastVerificationDecision": None,
        "pendingFindingIds": [],
        "revisionCount": 0,
        "currentChild": None,
        "humanSkip": None,
        "pendingDispatch": None,
        "controlPlaneError": None,
        "receiptRecovery": None,
        "terminalReason": None,
        "contract": copy.deepcopy(task_document.get("contract")),
        "workflow": {"id": task_document["id"], "title": task_document["title"], "index": 0, "tasks": workflow_tasks},
        "parentStatePath": os.environ.get(host.runs.execution_policy.PARENT_STATE_ENV),
        "execution": {"taskListPath": str(task_list_path), "taskBinding": binding, "taskMode": mode, "codex": args.codex, "model": args.model,
                      "contextWorkingDirectory": host.runs.safe_read_json(host.runs.state_file(root, parent["agentId"], parent["runId"])).get("workingDirectory", str(root)) if parent else str(root),
                      **({"workspacePlan": workspace_plan} if workspace_plan else {}),
                      **({"defaultWorkspacePlan": getattr(args, "captured_workspace_plan", None)} if getattr(args, "workspace_file", None) else {}),
                      **({"workspacePlans": workspace_plans} if workspace_plans else {}),
                      # Present only when the Human turned Work isolation on; integration then never waits for a Human.
                      **({"workIsolation": True} if isolation else {}),
                      # An owner's isolated helper waits for the Human's merge or discard (workspace_review.py).
                      **({"workReview": "human"} if review else {}),
                      "agentModels": {role: {key: value for key, value in {"provider": getattr(args, role + "_provider", None), "model": getattr(args, role + "_model", None) or (work_model_override if role == "work" else None), "reasoningEffort": getattr(args, role + "_reasoning_effort", None), "fast": getattr(args, role + "_fast", None)}.items() if value is not None} for role in ("work", "verification")},
                      "executionPolicy": policy, "executionPolicyPath": str(policy_path), "agentPermissions": role_permissions,
                      # Loops persisted before these fields keep the unbounded, explicit-recovery graph.
                      "maxRevisions": max_revisions, "receiptRecovery": getattr(args, "receipt_recovery", "auto"),
                      # Captured once; every Work run of this loop is dispatched under it.
                      "responseContract": host.runs.receipt_contracts.RESPONSE_CONTRACTS[-1],
                      # Loops started without the flag keep no profile record.
                      **({"workProfile": work_profile} if work_profile else {}),
                      # How each role's model was chosen from the Human's registered settings, with Main's reason.
                      **({"modelSelection": model_selection} if model_selection else {})},
        # Which workers this loop reused or opened, checked under the assignment lock.
        "teamAssignment": team_assignment,
        "createdAt": created,
        "updatedAt": created,
    }
    host.save_loop_state(path, state)
    args.team_assignment_hold.close()
    try:
        host.dispatch(state, path, host.AgentRuntime(root, state["parentStatePath"]), role="work", request_file=original)
    except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        # No driver exists yet: stop explicitly so the loop never stays active without one.
        # A recorded dispatch intent stays for `reconcile`, which never retries it blindly.
        with host.runs.file_lock(directory / ".loop.lock"):
            state = host.runs.safe_read_json(path)
            if state["status"] == "active":
                state["workflow"]["tasks"][state["workflow"]["index"]]["workStatus"] = "blocked"
                state.update(status="runtime-error", phase="control-plane-error", updatedAt=host.now(), controlPlaneError={
                    "code": getattr(error, "code", "driver_error"), "message": str(error)})
                host.save_loop_state(path, state)
        raise
    return host.public_state(state, state["currentChild"])
