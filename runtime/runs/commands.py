"""Run inspection and control commands: status, result, list, inbox, cancel, reset, reconcile and goal."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import time
import uuid
from pathlib import Path
from typing import Any

from contracts import status as run_status


def emit_read_page(runtime, args, document, *, force=False):
    """Page the selected value, including a single huge string, without dropping data.

    Legacy invocations retain their response shape. Revisions prevent combining pages
    from different live states; callers restart an observation if the source changes.
    """
    if not force and not any(getattr(args, key, None) is not None for key in ("field", "offset", "length", "revision")):
        runtime.emit(document)
        return
    pointer = getattr(args, "field", None)
    value = document
    if pointer:
        if not pointer.startswith("/"):
            raise runtime.ContractError("read_field_invalid", "field must be a JSON Pointer")
        for token in pointer[1:].split("/"):
            if re.search(r"~(?![01])", token):
                raise runtime.ContractError("read_field_invalid", "JSON Pointer escapes must be ~0 or ~1")
            token = token.replace("~1", "/").replace("~0", "~")
            try:
                if isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", token):
                    value = value[int(token)]
                elif isinstance(value, dict):
                    value = value[token]
                else:
                    raise KeyError(token)
            except (KeyError, IndexError, ValueError) as error:
                raise runtime.ContractError("read_field_missing", "selected field does not exist") from error
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)
    offset = getattr(args, "offset", None)
    length = getattr(args, "length", None)
    offset = 0 if offset is None else offset
    length = 4000 if length is None else length
    if offset < 0 or offset > len(text) or length <= 0:
        raise runtime.ContractError("read_range_invalid", "offset must be within the text and length must be positive")
    revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if getattr(args, "revision", None) not in (None, revision):
        raise runtime.ContractError("read_revision_changed", "selected text changed; restart from offset 0")
    end = min(offset + length, len(text))
    runtime.emit({"schemaVersion": runtime.SCHEMA_VERSION, "kind": "text-page", "field": pointer,
                  "encoding": "unicode-characters", "format": "text" if isinstance(value, str) else "json",
                  "offset": offset, "nextOffset": end if end < len(text) else None,
                  "totalCharacters": len(text), "revision": revision, "text": text[offset:end]})


def command_status(runtime, args: argparse.Namespace) -> int:
    root = runtime.resolve_project_root(args.project_root)
    dispatch_id = getattr(args, "dispatch_id", None)
    if dispatch_id is None and getattr(args, "run_id", None) is None:
        return agent_status(runtime, root, args)
    if dispatch_id is not None:
        runtime.validate_id(dispatch_id, runtime.DISPATCH_ID, "dispatch_id")
        matches = [state for state in runtime.iter_run_states(root, args.agent) if state.get("dispatchId") == dispatch_id]
        if not matches:
            raise runtime.ContractError("dispatch_not_found", "dispatch identifier has no managed run")
        if len(matches) != 1:
            raise runtime.ContractError("dispatch_id_collision", "dispatch identifier is not unique")
        state = matches[0]
    else:
        state = runtime.find_run(root, args.agent, args.run_id)
    document = getattr(args, "document", None)
    if document:
        if document == "state":
            value = runtime.public_state(state)
        else:
            workspace = state.get("taskWorkspace") or {}
            paths = {"request": state.get("requestPath"), "result": state.get("resultPath"),
                     "receipt": state.get("receiptPath"), "capability": state.get("capabilityBindingPath"),
                     "trace": state.get("tracePath"), "trace-error": state.get("traceErrorPath"),
                     "events": state.get("eventsPath"),
                     "provider-events": state.get("providerEventsPath"),
                     "loop": workspace.get("loopStatePath")}
            path = paths[document]
            if not path:
                raise runtime.ContractError("read_document_unavailable", "run has no reference for this document")
            # Only captured run references, never an arbitrary caller-supplied path.
            raw = runtime.safe_read_bytes(Path(path), None)
            try:
                value = raw.decode("utf-8") if document in {"request", "result", "trace", "events", "provider-events"} else json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise runtime.ContractError("read_document_invalid", "document is not valid UTF-8 text/JSON") from error
        emit_read_page(runtime, args, value, force=True)
        return 0
    heartbeat_path = Path(state["heartbeatPath"])
    heartbeat = runtime.safe_read_json(heartbeat_path)
    emit_read_page(runtime, args,
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "status",
            "run": runtime.public_state(state),
            "heartbeat": heartbeat,
        }
    )
    return 0


def agent_status(runtime, root: Path, args: argparse.Namespace) -> int:
    """`status --agent` without a run: the agent's run lifecycle and allowed actions (unit P9, K14).

    The values a screen kept in host memory: the active run, the open decision, a pending Goal control, open intent
    questions, and `actions`, computed by the functions the commands check (runs.actions).
    """
    from runs import actions
    if getattr(args, "document", None):
        raise runtime.ContractError("invalid_arguments", "--document requires --run-id or --dispatch-id")
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    runtime.load_session(root, args.agent)
    agents = runtime.agent_root(root, create=False)
    agent = actions.load(agents, args.agent, runtime.iter_run_states(root, args.agent))
    emit_read_page(runtime, args, {"schemaVersion": runtime.SCHEMA_VERSION, "kind": "agent-status",
                                   "agentId": args.agent, **actions.lifecycle(agent)})
    return 0


def command_result(runtime, args: argparse.Namespace) -> int:
    root = runtime.resolve_project_root(args.project_root)
    state = runtime.find_run(root, args.agent, args.run_id)
    if state.get("status") not in runtime.TERMINAL_STATES:
        raise runtime.ContractError("result_not_ready", "run has no terminal result")
    runtime.emit(
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "result",
            "run": runtime.public_state(state),
        }
    )
    if args.ack:
        path = runtime.state_file(root, args.agent, args.run_id)
        runtime.update_json(
            path,
            path.parent / ".state.lock",
            lambda value: value.update({"unread": False, "readAt": runtime.now()}),
        )
    return 0


LIST_REVISION_FORMAT = "agent-list-revision-1"


def agent_list_revision(runtime, root: Path, directories: list[Path]) -> str:
    """The identity of what `list` prints: every listed agent and its session record's file identity.

    Session records are replaced by an atomic rename, so any write gives a new inode or times; an agent added or
    removed changes the listed names. Taken before the records are read, so a write during the read only makes the
    next comparison differ, never hides a change.
    """
    digest = hashlib.sha256(f"{LIST_REVISION_FORMAT}\0{runtime.SCHEMA_VERSION}\0{root}".encode())
    for directory in directories:
        try:
            info = (directory / "session.json").lstat()
            identity = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
        except FileNotFoundError:
            identity = "-"
        digest.update(f"\0{directory.name}\0{identity}".encode())
    return digest.hexdigest()


def agent_list_watch(runtime, root: Path, directories: list[Path]) -> dict[str, Any] | None:
    """The files whose unchanged identity (lstat) means the list is unchanged; None before the runtime is registered.

    A reader may compare them instead of asking, and asks with --known-revision once any differs: the agents folder
    (an agent added or removed) and each listed agent's session record. Paths are relative to `root`.
    """
    binding = runtime.runtime_paths.resolve(root)
    if not binding["registered"] or not binding.get("agentsRoot"):
        return None
    return {"root": str(binding["agentsRoot"]), "paths": [".", *(f"{item.name}/session.json" for item in directories)]}


def command_list(runtime, args: argparse.Namespace) -> int:
    """Every agent's session record (`agent-list`), or with --part only the named agents' (`agent-list-part`).

    A part carries the whole list's revision and watch: a reader holding the other records, whose watched files it saw
    unchanged, replaces the named ones and has the list a full read would print. `agentNames[i]` is the folder
    `agents[i]` was read from; an unreadable record is left out of both, as from the full list.
    """
    root = runtime.resolve_project_root(args.project_root)
    part = bool(getattr(args, "part", False))
    requested = getattr(args, "part_agents", None) or []
    if requested and not part:
        raise runtime.ContractError("invalid_arguments", "--agent requires --part")
    for agent in requested:
        runtime.validate_id(agent, runtime.AGENT_ID, "agent_id")
    directories = list(runtime.iter_agent_directories(root))
    revision = agent_list_revision(runtime, root, directories)
    known = getattr(args, "known_revision", None)
    if known is not None and known == revision and not requested:
        # The caller already holds this list: only say so, without reading or printing every session record.
        runtime.emit({"schemaVersion": runtime.SCHEMA_VERSION, "kind": "agent-list-unchanged", "revision": revision})
        return 0
    # A named agent is always read: the caller saw its record change, whatever revision it holds.
    selected = set(requested)
    agents, names = [], []
    for directory in directories:
        if part and directory.name not in selected:
            continue
        with contextlib.suppress(runtime.ContractError):
            agents.append(runtime.safe_read_json(directory / "session.json"))
            names.append(directory.name)
    emit_read_page(runtime, args,
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "agent-list-part" if part else "agent-list",
            "agents": agents,
            "agentNames": names,
            "revision": revision,
            # While none of these files' identity (lstat) changes the list cannot change; a reader may watch them
            # instead of asking, and asks with --known-revision once any differs. Paths are relative to `root`.
            "watch": agent_list_watch(runtime, root, directories),
        }
    )
    return 0


def command_reset_conversation(runtime, args: argparse.Namespace) -> int:
    root = runtime.resolve_project_root(args.project_root)
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    # A deleted session has no directory to lock: report it as missing instead of creating a lock file.
    directory = runtime.require_agent(root, args.agent)
    with runtime.file_lock(directory / ".dispatch.lock"):
        runtime.load_session(root, args.agent)
        boundary = f"conversation-{uuid.uuid4().hex}"
        started_at = runtime.now()

        def reset(value: dict[str, Any]) -> None:
            value["sessionId"] = None
            value["conversationId"] = boundary
            value["conversationStartedAt"] = started_at
            for key in ("backend", "goal", "goalObservedAt", "goalError"):
                value.pop(key, None)

        runtime.update_json(directory / "session.json", directory / ".session-state.lock", reset)
    runtime.emit({
        "schemaVersion": runtime.SCHEMA_VERSION,
        "kind": "conversation-reset",
        "agentId": args.agent,
        "conversationId": boundary,
        "startedAt": started_at,
        "historyRetained": True,
    })
    return 0


def command_inbox(runtime, args: argparse.Namespace) -> int:
    root = runtime.resolve_project_root(args.project_root)
    if args.agent is not None:
        runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    states = [
        state
        for state in runtime.iter_run_states(root, args.agent)
        if state.get("status") in runtime.TERMINAL_STATES and state.get("unread") is True
    ]
    states.sort(key=lambda value: str(value.get("finishedAt", value.get("updatedAt", ""))))
    runtime.emit(
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "inbox",
            "runs": [runtime.public_state(state) for state in states],
        }
    )
    if args.ack:
        for state in states:
            path = runtime.state_file(root, str(state["agentId"]), str(state["runId"]))
            runtime.update_json(
                path,
                path.parent / ".state.lock",
                lambda value: value.update({"unread": False, "readAt": runtime.now()}),
            )
    return 0


def command_cancel(runtime, args: argparse.Namespace) -> int:
    ended = stop_run(runtime, runtime.resolve_project_root(args.project_root), args.agent, args.run_id)
    runtime.emit(
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "ack",
            "status": run_status.CANCELLED if ended else "cancelling",
            "agentId": args.agent,
            "runId": args.run_id,
        }
    )
    return 0


def loop_states(runtime, root: Path) -> list[dict[str, Any]]:
    """Every loop state of the project, for judging which runs a live loop still holds."""
    agents = runtime.agent_root(root, create=False)
    loops = []
    for path in sorted(agents.glob("*/loops/*/state.json")) if agents.is_dir() else []:
        runtime.runtime_paths.inspect(path)
        loops.append(runtime.safe_read_json(path))
    return loops


def cancel_context(runtime, root: Path, agent: str, state: dict[str, Any]):
    """The records `runs.actions.cancel_verdict` judges a cancel by.

    Only a run seen waiting for a decision needs the agent's other runs (a later one answered it) and the loops (one may
    hold it); the verdict itself is repeated under the state lock.
    """
    from runs import actions
    if state.get("status") != run_status.DECISION:
        return None
    session = None
    with contextlib.suppress(runtime.ContractError, OSError, ValueError):
        session = runtime.safe_read_json(runtime.session_file(root, agent))
    states = actions.ordered(runtime.iter_run_states(root, agent))
    return actions.Agent(session, states, loop_states(runtime, root) if actions.needs_loops([state]) else [])


def stop_run(runtime, root: Path, agent: str, run_id: str) -> bool:
    """Request cancellation and empty the run's containment without emitting a response.

    Returns True when the run ended at once: a decision run that nothing else will answer (an open conversation
    decision, or a dispatched one that no live loop holds) is ended as cancelled. Whether the cancel is allowed is the
    run's `canCancel` (`runs.actions.cancel_verdict`), the verdict its screen shows.
    """
    from contracts import actions as allowed_actions
    from runs import actions
    path = runtime.state_file(root, agent, run_id)
    context = cancel_context(runtime, root, agent, runtime.safe_read_json(path))
    released = False

    def request(value: dict[str, Any]) -> None:
        nonlocal released
        # Checked under the state lock: a run that just finished must keep its terminal status.
        if context is None and value.get("status") == run_status.DECISION:
            # It became a decision after the first read: judged without its loops, it stays protected as before.
            verdict = allowed_actions.block("run_terminal")
        else:
            verdict = actions.cancel_verdict(value, context or actions.Agent(None, []))
        if not verdict["allowed"]:
            allowed_actions.require(verdict, "run is already terminal")
        if actions.ends_at_once(value):
            # Nothing runs and nothing else will answer it; the Human ends it.
            released = True
            value.update({"cancelRequested": True, "status": run_status.CANCELLED})
            return
        value.update({"cancelRequested": True, "status": "cancelling"})

    state = runtime.update_json(path, path.parent / ".state.lock", request)
    from storage import trace
    trace.record(state, "run.cancel_requested")
    if released:
        return True
    runtime.adapters.for_session(state).before_stop(path, state, cancel=True)
    containment_value = state.get("containment")
    if containment_value is None:
        runtime.validate_state_containment_fields(state)
        identities = (
            ("Codex", state.get("codexIdentity")),
            ("worker", state.get("workerIdentity")),
        )
        statuses = [(label, identity, runtime.process_identity_status(identity)) for label, identity in identities if identity is not None]
        if any(status in {"unknown", "mismatch"} for _label, _identity, status in statuses):
            raise runtime.ContractError(
                "process_identity_mismatch",
                "managed process identity could not be verified; refusing to signal",
            )
        if "containmentAttempt" in state and statuses:
            raise runtime.ContractError(
                "containment_identity_unbound",
                "managed processes exist without a bound containment identity; refusing to signal",
            )
        if "containmentAttempt" in state and not statuses:
            # No worker was ever launched, so nothing can finish the cancellation later.
            runtime.mark_terminal(path, "cancelled", active_only=True)
            return False
        # Migration compatibility for runs accepted before containment binding existed.
        codex_identity = state.get("codexIdentity")
        if isinstance(codex_identity, dict) and runtime.process_identity_status(codex_identity) in {"match", "dead"}:
            runtime.terminate_verified_group(codex_identity)
        worker_identity = state.get("workerIdentity")
        if isinstance(worker_identity, dict) and runtime.process_identity_status(worker_identity) == "match":
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(worker_identity["pid"]), signal.SIGTERM)
    else:
        containment = runtime._validate_state_containment(state)
        if containment["kind"] in {"process-group", "windows-job"}:
            codex_identity = state.get("codexIdentity")
            if codex_identity is not None and runtime.process_identity_status(codex_identity) in {"unknown", "mismatch"}:
                raise runtime.ContractError(
                    "process_identity_mismatch",
                    "managed Codex identity could not be verified; refusing to signal",
                )
            if isinstance(codex_identity, dict):
                runtime.terminate_verified_group(codex_identity)
        runtime.request_containment_stop(containment)
        if not runtime.wait_containment_empty(containment, runtime.PROCESS_TERM_TIMEOUT):
            runtime.force_containment_stop(containment)
        if not runtime.wait_containment_empty(containment, runtime.PROCESS_KILL_TIMEOUT):
            raise runtime.ContractError("containment_not_empty", "managed containment did not become empty")
    return False


def heartbeat_stale(runtime, state: dict[str, Any], session: dict[str, Any]) -> bool:
    try:
        heartbeat = runtime.safe_read_json(Path(state["heartbeatPath"]))
    except runtime.ContractError:
        return True
    observed = runtime.parse_time(heartbeat.get("observedAt"))
    return observed is None or time.time() - observed > float(session["heartbeatTimeout"])


def event_stream_has_start_marker(runtime, state: dict[str, Any]) -> bool:
    try:
        content = runtime.safe_read_bytes(Path(state["eventsPath"]), runtime.MAX_REQUEST_BYTES)
    except runtime.ContractError as error:
        if error.code == "file_not_found":
            return False
        return True
    try:
        lines = content.decode("utf-8", "strict").splitlines()
    except UnicodeDecodeError:
        return True
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return True
        if isinstance(event, dict) and event.get("type") == "thread.started":
            return True
    return False


def durably_never_started(runtime, state: dict[str, Any]) -> bool:
    return (
        state.get("startDisposition") == "not-started"
        and state.get("containmentLaunchDisposition") != "launching"
        and state.get("status") in {"accepted", "queued"}
        and state.get("startedAt") is None
        and state.get("sessionId") is None
        and not runtime.event_stream_has_start_marker(state)
    )


def command_reconcile(runtime, args: argparse.Namespace) -> int:
    root = runtime.resolve_project_root(args.project_root)
    if args.agent is not None:
        runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    reconciled: list[dict[str, Any]] = []
    for state in runtime.iter_run_states(root, args.agent):
        if state.get("status") not in runtime.ACTIVE_STATES:
            continue
        agent_id = str(state["agentId"])
        session = runtime.load_session(root, agent_id)
        if not runtime.heartbeat_stale(state, session):
            continue
        containment_value = state.get("containment")
        if containment_value is not None:
            try:
                containment = runtime._validate_state_containment(state)
                if not runtime.containment_is_empty(containment):
                    reconciled.append(
                        {"agentId": agent_id, "runId": state["runId"], "action": "stale-alive"}
                    )
                    continue
            except runtime.ContractError:
                reconciled.append(
                    {"agentId": agent_id, "runId": state["runId"], "action": "stale-containment-unknown"}
                )
                continue
            # A positively empty bound containment is evaluated below against
            # semantic start evidence; it is never inferred from a numeric PID.
            identity_statuses: list[str] = ["dead"]
        else:
            try:
                runtime.validate_state_containment_fields(state)
            except runtime.ContractError:
                reconciled.append(
                    {"agentId": agent_id, "runId": state["runId"], "action": "stale-containment-unknown"}
                )
                continue
            if "containmentAttempt" in state and (
                state.get("workerIdentity") is not None or state.get("codexIdentity") is not None
            ):
                reconciled.append(
                    {"agentId": agent_id, "runId": state["runId"], "action": "stale-containment-unknown"}
                )
                continue
            # Legacy states retain their exact boot-ID/start-ticks behavior.
            identity_statuses = [
                runtime.process_identity_status(identity)
                for identity in (state.get("workerIdentity"), state.get("codexIdentity"))
                if identity is not None
            ]
            if "containmentAttempt" in state and not identity_statuses:
                # Validated above as never launched: no process can own this run.
                identity_statuses = ["dead"]
                if state.get("cancelRequested") is True:
                    path = runtime.state_file(root, agent_id, str(state["runId"]))
                    runtime.mark_terminal(path, "cancelled", active_only=True)
                    reconciled.append(
                        {"agentId": agent_id, "runId": state["runId"], "action": "cancelled"}
                    )
                    continue
        if any(status == "match" for status in identity_statuses):
            reconciled.append(
                {"agentId": agent_id, "runId": state["runId"], "action": "stale-alive"}
            )
            continue
        if not identity_statuses or any(status == "unknown" for status in identity_statuses):
            reconciled.append(
                {
                    "agentId": agent_id,
                    "runId": state["runId"],
                    "action": "stale-identity-unknown",
                }
            )
            continue
        if not runtime.durably_never_started(state):
            path = runtime.state_file(root, agent_id, str(state["runId"]))
            started = (
                state.get("startDisposition") == "started"
                or state.get("startedAt") is not None
                or state.get("sessionId") is not None
                or runtime.event_stream_has_start_marker(state)
            )
            code = "started_run_not_replayable" if started else "run_start_unknown"
            runtime.mark_terminal(
                path,
                "failed",
                {
                    "code": code,
                    "message": "stale managed run cannot be replayed without durable proof that its semantic turn never started",
                },
                active_only=True,
            )
            reconciled.append(
                {"agentId": agent_id, "runId": state["runId"], "action": "failed-not-replayable"}
            )
            continue
        if int(state.get("attempt", 0)) >= int(state.get("maxAttempts", 1)):
            path = runtime.state_file(root, agent_id, str(state["runId"]))
            runtime.mark_terminal(
                path,
                "failed",
                {"code": "heartbeat_timeout", "message": "worker heartbeat expired"},
                active_only=True,
            )
            reconciled.append(
                {"agentId": agent_id, "runId": state["runId"], "action": "failed"}
            )
            continue
        pid = runtime.spawn_worker(root, agent_id, str(state["runId"]))
        reconciled.append(
            {
                "agentId": agent_id,
                "runId": state["runId"],
                "action": "resubmitted",
                "workerPid": pid,
            }
        )
    runtime.emit(
        {
            "schemaVersion": runtime.SCHEMA_VERSION,
            "kind": "reconcile",
            "runs": reconciled,
        }
    )
    return 0


def request_native_pause(runtime, path: Path) -> None:
    """Compatibility delegate for native Goal consumers."""
    from adapters.codex import control
    return control.request_native_pause(path)


def record_goal_uncertainty(runtime, path: Path, message: str) -> None:
    """Compatibility delegate for native Goal consumers."""
    from adapters.codex import control
    return control.record_goal_uncertainty(path, message)


def wait_native_pause(runtime, path: Path) -> None:
    """Compatibility delegate for native Goal consumers."""
    from adapters.codex import control
    return control.wait_native_pause(path)


def command_goal(runtime, args: argparse.Namespace) -> int:
    from adapters.contracts import GoalServices
    from contracts import actions as allowed_actions
    from runs import actions
    root = runtime.resolve_project_root(args.project_root)
    session = runtime.load_session(root, args.agent)
    if args.action not in actions.GOAL_READS:
        # The agent's `canGoal`; the provider adapter repeats its own checks under the dispatch lock.
        allowed_actions.require(actions.goal_verdict(actions.Agent(session, actions.ordered(
            runtime.iter_run_states(root, args.agent)))))
    services = GoalServices(runtime.emit, runtime.agent_directory, runtime.file_lock, runtime.iter_run_states, runtime.update_json,
                            runtime.parse_args, runtime.submit, frozenset(runtime.ACTIVE_STATES), runtime.SCHEMA_VERSION,
                            lambda agent, run_id: stop_run(runtime, root, agent, run_id))
    return runtime.adapters.for_session(session).goal_command(services, args, root, session)


def command_permission(runtime, args: argparse.Namespace) -> int:
    """Record the Human's answer to one open permission request of an active run (design-main-chat 26.4).

    Only the Human-facing host answers: a managed run's own processes carry the parent locator and are refused, and
    the agent tool server does not offer this command."""
    import os
    from execution.providers import permissions
    if os.environ.get(runtime.execution_policy.PARENT_STATE_ENV):
        raise runtime.ContractError("permission_authority_invalid", "Permission decisions must originate at the Human-facing host")
    root = runtime.resolve_project_root(args.project_root)
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    runtime.validate_id(args.run_id, runtime.AGENT_ID, "run_id")
    state = runtime.safe_read_json(runtime.state_file(root, args.agent, args.run_id))
    directory = runtime.run_directory(root, args.agent, args.run_id)
    answers = None
    if getattr(args, "answers", None):
        try:
            answers = json.loads(args.answers)
        except ValueError as error:
            raise runtime.ContractError("permission_answers_invalid", "--answers must be a JSON object") from error
    runtime.emit(permissions.respond(root, args.agent, args.run_id, args.request_id, args.decision, args.message,
                                     directory, state.get("status") in runtime.ACTIVE_STATES, answers))
    return 0
