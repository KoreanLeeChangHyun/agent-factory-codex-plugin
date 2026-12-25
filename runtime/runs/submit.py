"""Run submission: validate a `submit` or `send` request, bind it to its task and start the worker.

The host script passes itself as `runtime`; host names are read through it at call time so the
host's compatibility namespace and test patches applied to it stay effective. Task-layer services
(`runtime.task_modes`, `runtime.task_binding`, ...) also come from the host, which loads them on first
use: the runs layer does not import the tasks layer.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import uuid
from pathlib import Path

from execution import requests as execution_requests
from execution.providers import policy as provider_policy
from storage.errors import ContractError


# Dispatch ids `chat_queue.py take` gives a queue-ledger batch (owners.queue.sends.DISPATCH_PREFIX).
QUEUE_DISPATCH_PREFIX = "dispatch-queue-"


def submit(runtime, args: argparse.Namespace, new_agent: bool) -> int:
    """Accept a new (`submit`) or continuing (`send`) run and start its worker; emits the ack document.

    A send of a queue-ledger batch that is refused before any run took it is recorded in the ledger as a start failure
    (unit P10, K2), so every screen shows the same failure; the refusal itself is raised unchanged. The batch's start is
    read from the run state's `dispatchId`.
    """
    dispatch_id = getattr(args, "dispatch_id", None)
    if not (isinstance(dispatch_id, str) and dispatch_id.startswith(QUEUE_DISPATCH_PREFIX)):
        return accept(runtime, args, new_agent)
    try:
        return accept(runtime, args, new_agent)
    except ContractError as error:
        with contextlib.suppress(ContractError, OSError, ValueError):
            root = runtime.resolve_project_root(args.project_root)
            runtime.queue_sends.record_start_failure(root, args.agent, dispatch_id, error.code, error.message)
        raise


def accept(runtime, args: argparse.Namespace, new_agent: bool) -> int:
    """The submission itself (see `submit`).

    Every send path comes here, so the automatic provider switch and a requested provider move run first and in the
    same command (P11, Q1 and K2); a move is returned when the run is then refused.
    """
    switch = provider_policy.before_send(runtime, args, new_agent)
    try:
        result = _accept_run(runtime, args, new_agent)
    except BaseException:
        provider_policy.undo(runtime, args, switch)
        raise
    provider_policy.notify(runtime, args, switch, getattr(args, "accepted_run_id", None))
    return result


def _accept_run(runtime, args: argparse.Namespace, new_agent: bool) -> int:
    runtime.require_managed_platform()
    project_root = runtime.resolve_project_root(args.project_root)
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    parent_locator = os.environ.get("AGENT_FACTORY_PARENT_STATE")
    if parent_locator and runtime.safe_read_json(Path(parent_locator)).get("executionOptions", {}).get("handoffPreparationFor"):
        raise ContractError("handoff_invalid", "Standby preparation cannot submit responses or allocate tasks")
    if args.actor not in runtime.ACTORS:
        raise ContractError("actor_invalid", "actor is invalid")
    if getattr(args, "input_file", None) is not None:
        request, images = runtime.image_input.read_agent_input(args.input_file)
    else:
        request, images = runtime.read_request(args), []
    try:
        request_text = request.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ContractError("request_invalid", "request must be UTF-8 text") from error
    if not request_text.strip():
        raise ContractError("request_invalid", "request must not be empty")
    receipt_request_hash = getattr(args, "receipt_request_hash", None)
    verified_work_run_id = getattr(args, "verified_work_run_id", None)
    dispatch_id = getattr(args, "dispatch_id", None)
    if dispatch_id is None:
        dispatch_id = f"dispatch-{uuid.uuid4().hex}"
    _capability_document, capability_bindings = runtime.read_capability_bindings(
        getattr(args, "capability_binding_file", None)
    )
    capability_binding_hash = (
        hashlib.sha256(capability_bindings).hexdigest()
        if capability_bindings is not None else None
    )
    if dispatch_id is not None:
        if not runtime.DISPATCH_ID.fullmatch(dispatch_id):
            raise ContractError(
                "invalid_dispatch_id",
                "dispatch id must match dispatch-[A-Za-z0-9][A-Za-z0-9._:-]{0,127}; "
                "omit --dispatch-id for a new request, or reuse the original key for recovery",
            )
    if receipt_request_hash is not None and not re.fullmatch(r"[0-9a-f]{64}", receipt_request_hash):
        raise ContractError("receipt_binding_invalid", "receipt request hash is invalid")
    if verified_work_run_id is not None:
        runtime.validate_id(verified_work_run_id, runtime.AGENT_ID, "run_id")
    if new_agent:
        role = runtime.validate_id(args.role, runtime.ROLE_ID, "role")
        runtime.role_path(role)
    else:
        role = runtime.load_session(project_root, args.agent).get("role")
    stored_session = None if new_agent else runtime.load_session(project_root, args.agent)
    if not new_agent and getattr(args, "handoff_experiment", False):
        raise ContractError("handoff_invalid", "Opt in only when creating a new Main experiment")
    # Not an execution option: the dispatch tuple records only what the caller requested.
    args.inherited_provider = execution_requests.inherited_provider(runtime, args) if new_agent else None
    provider = runtime.adapters.provider_for(getattr(args, "model", None), getattr(args, "provider", None) or args.inherited_provider, stored_session)
    policy = runtime.resolve_execution_policy(args, project_root, stored_session)
    args.resolved_execution_policy = policy
    human_approval_policy = runtime.resolve_human_approval_policy(args, stored_session)
    args.resolved_human_approval_policy = human_approval_policy
    standalone = role == "verification" and getattr(args, "task_mode", None) == "verification"
    if standalone and (verified_work_run_id is not None or receipt_request_hash is not None):
        raise ContractError("receipt_binding_invalid", "Standalone verification binds its own target request, not a Work run")
    if role == "verification" and not standalone and verified_work_run_id is None:
        raise ContractError(
            "receipt_binding_invalid",
            "Verification runs require the exact Work run identifier",
        )
    if role != "verification" and verified_work_run_id is not None:
        raise ContractError(
            "receipt_binding_invalid",
            "verified Work run binding is valid only for Verification runs",
        )
    execution_options = execution_requests.main_defaults(runtime, runtime.requested_execution(args), project_root, args.agent, role)
    runtime.adapters.adapter(provider).validate({**(stored_session or {}), **execution_options,
                                         "role": role, "executionPolicy": policy})
    validate_mode = runtime.task_modes.validate_mode
    if "taskMode" in execution_options:
        validate_mode(execution_options["taskMode"])
        if (role == "verification" and not standalone) or (role == "work" and execution_options["taskMode"] in ("orchestrate", "direct", "verification")):
            raise ContractError("task_mode_role_invalid", "Task mode is incompatible with this role")
    work_profile = getattr(args, "work_profile", None)
    if work_profile is not None and role != "work":
        raise ContractError("work_profile_role_invalid", "--work-profile labels Work runs only")
    goal_action = getattr(args, "goal_action", None)
    if role == "main" and execution_options.get("taskMode") != "direct" and execution_options.get("goalMode", (stored_session or {}).get("goalMode")) is True:
        raise ContractError("goal_role_invalid", "Main Goal is direct-only; delegated execution uses Work's native Goal. Submit the captured route with Main --no-goal-mode")
    if role == "work":
        # Each bounded execution/revision owns a fresh objective, including long requests.
        # The complete request is delivered by the native bridge, never truncated here.
        work_goal_options = runtime.task_modes.work_goal_options
        execution_options = work_goal_options(execution_options, request_text)
    if role == "verification" and (execution_options.get("goalMode") is True or goal_action):
        raise ContractError("goal_role_invalid", "Verification cannot use native Goal continuation")
    if execution_options.get("goalMode") is True and new_agent and "goalObjective" not in execution_options:
        execution_options["goalObjective"] = request_text
    operation = "submit" if new_agent else "send"
    parent = runtime.managed_parent_identity(project_root) if role in {"work", "verification"} else None
    request_hash = hashlib.sha256(request).hexdigest()
    binding = None
    if role in {"work", "verification"}:
        task_binding = runtime.task_binding
        task_list_file = getattr(args, "task_list_file", None)
        task_id = getattr(args, "task_id", None)
        if task_list_file is None or not task_id:
            raise ContractError("task_binding_required", "Delegated execution requires --task-list-file and --task-id before dispatch")
        task_document = runtime.safe_read_json(task_list_file)
        # Accepted dispatches retain their immutable tuple and existing deduplication path.
        accepted_retry = parent is not None and any(value.get("dispatchId") == dispatch_id
                             for value in runtime.iter_run_states(project_root, args.agent))
        # A runtime-derived orchestrator brief has no announcement by design.
        if parent is not None and not accepted_retry and task_document.get("brief") is not True:
            task_announcement = runtime.task_announcement
            with runtime.file_lock(runtime.agent_directory(project_root, parent["agentId"]) / ".dispatch.lock"):
                runtime.require_current_parent_conversation(project_root, parent)
                task_announcement.check_submission(runtime.safe_read_json,
                    runtime.state_file(project_root, parent["agentId"], parent["runId"]), parent, task_document)
        binding = task_binding.resolve(task_document, task_id,
            request_hash if new_agent and role == "work" else receipt_request_hash or request_hash)[1]
    input_images = [{"mediaType": image["mediaType"], "size": len(image["content"]),
                     "sha256": hashlib.sha256(image["content"]).hexdigest()} for image in images]
    dispatch_tuple = {
        "agentId": args.agent,
        "role": role,
        "actor": args.actor,
        "requestHash": request_hash,
        "receiptRequestHash": receipt_request_hash or request_hash,
        "verifiedWorkRunId": verified_work_run_id,
        "operation": operation,
        "executionPolicy": policy,
        "humanApprovalPolicy": human_approval_policy,
    }
    intent_answer = None
    if getattr(args, "intent_answer", None) is not None:
        try:
            intent_answer = runtime.intents.binding(json.loads(args.intent_answer))
        except (ValueError, TypeError) as error:
            raise ContractError("intent_invalid", "Invalid intent answer JSON") from error
        if new_agent or role != "main":
            raise ContractError("intent_invalid", "Intent answers continue an existing Main conversation")
        dispatch_tuple["intentAnswer"] = intent_answer
    if new_agent and getattr(args, "handoff_experiment", False):
        dispatch_tuple["handoffExperiment"] = True
    if not new_agent and getattr(args, "codex", None) is not None:
        dispatch_tuple["requestedCodex"] = args.codex
    if binding is not None:
        dispatch_tuple["taskBinding"] = binding
    if getattr(args, "resolved_task_workspace", None):
        dispatch_tuple["taskWorkspaceId"] = args.resolved_task_workspace["id"]
    if parent is not None:
        dispatch_tuple.update({
            "parentAgentId": parent["agentId"],
            "parentRunId": parent["runId"],
        })
    if input_images:
        dispatch_tuple["imageInputs"] = input_images
    if binding and "documentContext" in binding:
        if "documentContext" in execution_options and execution_options["documentContext"] != binding["documentContext"]:
            raise ContractError("document_context_conflict", "Task and request document requirements differ")
        execution_options["documentContext"] = binding["documentContext"]
    if execution_options:
        dispatch_tuple["executionOptions"] = execution_options
    if work_profile is not None:
        dispatch_tuple["workProfile"] = work_profile
    if goal_action:
        dispatch_tuple["goalAction"] = goal_action
    if capability_binding_hash is not None:
        dispatch_tuple["capabilityBindingHash"] = capability_binding_hash
    agent_path = runtime.agent_directory(project_root, args.agent, create=True)
    if parent is not None and parent["agentId"] == args.agent:
        raise ContractError("parent_session_invalid", "A child Agent cannot reuse its parent Agent identity")
    with contextlib.ExitStack() as locks:
        locks.enter_context(runtime.file_lock(Path(runtime.runtime_paths.resolve(project_root)["runtimeRoot"]) / ".worktree.lock"))
        if parent is not None:
            locks.enter_context(runtime.file_lock(runtime.agent_directory(project_root, parent["agentId"]) / ".dispatch.lock"))
        preparation_for = execution_options.get("handoffPreparationFor")
        if preparation_for:
            if preparation_for == args.agent:
                raise ContractError("handoff_invalid", "Preparation requires the separately allocated standby")
            if parent is None or parent["agentId"] != preparation_for:
                locks.enter_context(runtime.file_lock(runtime.agent_directory(project_root, preparation_for) / ".dispatch.lock"))
        locks.enter_context(runtime.file_lock(agent_path / ".dispatch.lock"))
        if parent is not None:
            runtime.require_current_parent_conversation(project_root, parent)
        if not new_agent:
            current_session = runtime.load_session(project_root, args.agent)
            policy = runtime.resolve_execution_policy(args, project_root, current_session)
            human_approval_policy = runtime.resolve_human_approval_policy(args, current_session)
            args.resolved_execution_policy = policy
            args.resolved_human_approval_policy = human_approval_policy
            dispatch_tuple["executionPolicy"] = policy
            dispatch_tuple["humanApprovalPolicy"] = human_approval_policy
        reservation_path: Path | None = None
        if new_agent and dispatch_id is not None:
            reservation_path = runtime.dispatch_reservation_file(
                project_root, args.agent, dispatch_id
            )
            if reservation_path.exists():
                reservation = runtime.safe_read_json(reservation_path)
                if (
                    set(reservation)
                    != {"schemaVersion", "kind", "dispatchId", "dispatchTuple"}
                    or reservation.get("schemaVersion") != runtime.SCHEMA_VERSION
                    or reservation.get("kind") != "dispatch-reservation"
                    or reservation.get("dispatchId") != dispatch_id
                    or reservation.get("dispatchTuple") != dispatch_tuple
                ):
                    raise ContractError(
                        "dispatch_id_collision",
                        "dispatch identifier was reserved with a different immutable tuple",
                    )
            else:
                if runtime.session_file(project_root, args.agent).exists():
                    prior = [
                        value
                        for value in runtime.iter_run_states(project_root, args.agent)
                        if value.get("dispatchId") == dispatch_id
                    ]
                    if len(prior) > 1:
                        raise ContractError(
                            "dispatch_id_collision", "dispatch identifier is not unique"
                        )
                    if prior:
                        state = prior[0]
                        if state.get("dispatchTuple") != dispatch_tuple:
                            raise ContractError(
                                "dispatch_id_collision",
                                "dispatch identifier was used with a different immutable tuple",
                            )
                        runtime.emit({
                            "schemaVersion": runtime.SCHEMA_VERSION,
                            "kind": "ack",
                            "status": "accepted",
                            "agentId": args.agent,
                            "runId": state["runId"],
                            "workerPid": state.get("workerPid"),
                            "statePath": str(
                                runtime.state_file(project_root, args.agent, state["runId"])
                            ),
                            "dispatchId": dispatch_id,
                            "deduplicated": True,
                        })
                        return 0
                    raise ContractError("agent_exists", "Agent already exists; use send")
                reservation_path.parent.mkdir(parents=True, exist_ok=True)
                runtime.atomic_write_json(
                    reservation_path,
                    {
                        "schemaVersion": runtime.SCHEMA_VERSION,
                        "kind": "dispatch-reservation",
                        "dispatchId": dispatch_id,
                        "dispatchTuple": dispatch_tuple,
                    },
                )
        if dispatch_id is not None:
            matches = [
                value for value in runtime.iter_run_states(project_root, args.agent)
                if value.get("dispatchId") == dispatch_id
            ]
            if len(matches) > 1:
                raise ContractError("dispatch_id_collision", "dispatch identifier is not unique")
            if matches:
                state = matches[0]
                if not new_agent and all(getattr(args, name, None) is None for name in (
                    "sandbox", "approval_policy", "execution_policy_file", "network_access", "writable_root"
                )) and "executionPolicy" in state:
                    dispatch_tuple["executionPolicy"] = runtime.execution_policy.normalize(state["executionPolicy"])
                if not new_agent and getattr(args, "human_approval_policy", None) is None and "humanApprovalPolicy" in state:
                    dispatch_tuple["humanApprovalPolicy"] = state["humanApprovalPolicy"]
                if state.get("dispatchTuple") != dispatch_tuple:
                    raise ContractError("dispatch_id_collision", "dispatch identifier was used with a different immutable tuple")
                runtime.emit({
                    "schemaVersion": runtime.SCHEMA_VERSION,
                    "kind": "ack",
                    "status": "accepted",
                    "agentId": args.agent,
                    "runId": state["runId"],
                    "workerPid": state.get("workerPid"),
                    "statePath": str(runtime.state_file(project_root, args.agent, state["runId"])),
                    "dispatchId": dispatch_id,
                    "deduplicated": True,
                })
                return 0
        if not new_agent and binding is not None:
            preserve = runtime.task_allocation.preserve
            prior_bindings = [value for value in runtime.iter_run_states(project_root, args.agent, strict=True)
                              if value.get("taskBinding", {}).get("workflowId") == binding["workflowId"]
                              and value.get("taskBinding", {}).get("taskId") == binding["taskId"]]
            if prior_bindings:
                prior = max(prior_bindings, key=lambda value: value.get("acceptedAt", ""))["taskBinding"]
                preserve(prior, binding)
        if new_agent:
            session = (
                runtime.load_session(project_root, args.agent)
                if reservation_path is not None
                and runtime.session_file(project_root, args.agent).exists()
                else runtime.create_session(args, project_root)
            )
        else:
            session = runtime.load_session(project_root, args.agent)
        from runs import handoff
        handoff.check_dispatch(session, preparation_for=preparation_for, runtime=runtime, root=project_root)
        if any(value.get("status") in runtime.ACTIVE_STATES for value in runtime.iter_run_states(project_root, args.agent, strict=True)):
            raise ContractError("session_busy", "An accepted or active run already owns this exact session")
        if parent is not None:
            session = runtime.worktrees.inherit(session, {"projectRoot": str(project_root), **runtime.load_session(project_root, parent["agentId"])})
            runtime.update_json(runtime.session_file(project_root, args.agent), agent_path / ".session-state.lock",
                        lambda value: value.update({"worktree": session.get("worktree"), "executionPolicy": session.get("executionPolicy")}))
        task_workspaces = runtime.task_workspaces
        task_workspace = task_workspaces.dispatch_binding(runtime, args, project_root)
        if task_workspace:
            session = task_workspaces.bind(session, task_workspace)
            runtime.update_json(runtime.session_file(project_root, args.agent), agent_path / ".session-state.lock",
                        lambda value: value.update({"taskWorkspace": task_workspace, "executionPolicy": policy}))
        policy_changed = "executionPolicy" not in session or runtime.execution_policy.session_policy(session) != policy
        if policy_changed:
            if "executionPolicy" in session and not runtime.execution_policy.has_explicit_policy(args):
                raise ContractError("execution_policy_mismatch", "Changing an idle session policy requires a complete explicit policy")
            session = {**session, "executionPolicy": policy, "sandbox": policy["sandboxPolicy"]["type"],
                       "executionPolicySource": "explicit" if runtime.execution_policy.has_explicit_policy(args) else "legacy"}
        human_approval_policy_changed = session.get("humanApprovalPolicy", "required") != human_approval_policy
        if human_approval_policy_changed:
            session = {**session, "humanApprovalPolicy": human_approval_policy}
        runtime.worktrees.checked_path({"projectRoot": str(project_root), **session})
        effective = {**session, **execution_options}
        provider_changed = provider != session.get("provider", "codex")
        codex_changed = False
        if provider_changed:
            # Only a cleared/unstarted conversation reaches here. Never resume an
            # ID belonging to the other provider; historical runs remain untouched.
            from shutil import which
            executable = which(runtime.adapters.adapter(provider).executable(args, session))
            if executable is None:
                raise ContractError("provider_not_found", f"{provider} executable was not found")
            session = {**session, **runtime.adapters.adapter(provider).session_fields(executable)}
            effective = {**session, **execution_options}
        elif provider == "codex" and not new_agent and getattr(args, "codex", None):
            # A resumed conversation keeps its native thread ID and history, but each
            # accepted turn uses the CLI currently selected by the extension host.
            requested_codex = args.codex
            if os.sep not in requested_codex:
                from shutil import which
                resolved_codex = which(requested_codex) or runtime.portable.find_cli(requested_codex)
            else:
                try:
                    resolved_codex = str(Path(requested_codex).resolve(strict=True))
                except OSError as error:
                    raise ContractError("codex_not_found", f"Codex executable was not found: {requested_codex}") from error
            if not resolved_codex or not Path(resolved_codex).is_file() or not os.access(resolved_codex, os.X_OK):
                raise ContractError("codex_not_found", f"Codex executable was not found: {requested_codex}")
            resolved_codex = runtime.portable.native_executable(resolved_codex, "codex")
            codex_changed = resolved_codex != session.get("codex")
            if codex_changed:
                capabilities = runtime.adapters.adapter("codex").inspect_capabilities(
                    resolved_codex, refresh=True,
                    runtime_home=runtime.runtime_paths.resolve(project_root, create=True)["home"])
                if session.get("backend") == "app-server" and capabilities.get("send", {}).get("instructionDelivery") is not True:
                    raise ContractError("native_unsupported", "The selected Codex CLI cannot resume this app-server conversation")
                session = {**session, "codex": resolved_codex}
                effective = {**session, **execution_options}
        runtime.adapters.adapter(provider).validate_execution(effective, goal_action)
        runtime.image_input.validate_execution(images, effective)
        if preparation_for:
            handoff.begin_preparation(runtime, project_root, session, preparation_for)
        standby_continuity = None
        if not new_agent and not preparation_for and goal_action is None and not provider_changed:
            # A ready compacted fork answers instead of compacting the full thread inline.
            adopted = handoff.adopt_standby(runtime, project_root, args.agent, session)
            if adopted:
                session = {key: value for key, value in session.items() if key != "standby"}
                session["sessionId"] = adopted
            standby_continuity = handoff.standby_continuity(runtime, project_root, args.agent, session)
        if intent_answer is not None:
            locks.enter_context(runtime.file_lock(agent_path / ".intent.lock"))
            runtime.intents.validate_answer(runtime, project_root, args.agent, intent_answer, request_text)
        state = runtime.create_run(
            project_root=project_root,
            agent_id=args.agent,
            actor=args.actor,
            request=request,
            session=session,
            receipt_request_hash=receipt_request_hash,
            verified_work_run_id=verified_work_run_id,
            dispatch_id=dispatch_id,
            dispatch_operation=operation,
            requested_codex=getattr(args, "codex", None) if not new_agent else None,
            capability_bindings=capability_bindings,
            execution_options=execution_options,
            work_profile=work_profile,
            goal_action=goal_action,
            images=images,
            parent_agent_id=parent["agentId"] if parent else None,
            parent_run_id=parent["runId"] if parent else None,
            task_binding=binding,
            task_workspace_id=dispatch_tuple.get("taskWorkspaceId"),
            response_contract=getattr(args, "response_contract", None),
        )
        if intent_answer is not None:
            runtime.intents.receive_answer(runtime, project_root, args.agent, intent_answer, request_text, state["runId"])
        handoff.accept_run(runtime, project_root, session, state)
        if standby_continuity:
            state["standbyContinuity"] = standby_continuity
            runtime.update_json(Path(state["statePath"]), Path(state["statePath"]).parent / ".state.lock",
                        lambda value: value.update(standbyContinuity=standby_continuity))
        if policy_changed or human_approval_policy_changed or provider_changed or codex_changed:
            session_updates = {"humanApprovalPolicy": human_approval_policy}
            if provider_changed or codex_changed:
                session_updates.update(runtime.adapters.for_session(session).persisted_fields(session))
            if policy_changed:
                session_updates.update({
                    "executionPolicy": policy,
                    "sandbox": policy["sandboxPolicy"]["type"],
                    "executionPolicySource": session["executionPolicySource"],
                })
            runtime.update_json(
                runtime.session_file(project_root, args.agent),
                agent_path / ".session-state.lock",
                lambda value: value.update(session_updates),
            )
        worker_pid = runtime.spawn_worker(project_root, args.agent, state["runId"])
    document = {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "ack",
            "status": "accepted",
            "agentId": args.agent,
            "runId": state["runId"],
            "workerPid": worker_pid,
            "statePath": str(runtime.state_file(project_root, args.agent, state["runId"])),
        }
    if dispatch_id is not None:
        document.update({"dispatchId": dispatch_id, "deduplicated": False})
    if getattr(args, "provider_switch", None):
        document["providerSwitch"] = args.provider_switch
    args.accepted_run_id = state["runId"]
    runtime.emit(document)
    return 0
