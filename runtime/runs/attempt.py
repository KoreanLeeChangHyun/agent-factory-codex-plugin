"""One provider attempt of a run; the worker loop and terminal state are in `runs/worker.py`."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from adapters.plan_progress import first_line
from execution.usage import SessionCost, context_observation
from execution.measurement import AttemptMeasurement, save as save_measurement
from execution.handoff import observe_runtime
from runs import trace
# The worker loop and terminal state moved to runs/worker.py (refactoring unit 30); the old names stay importable here.
from runs.worker import capture_lesson, mark_terminal, worker  # noqa: F401

# A provider's usage or rate limit, however the CLI words it (2026-10-17: Codex "exceeded retry limit, last status: 429
# Too Many Requests"; Claude "usage limit reached"). Such a stop is classified `quota` so the work moves to another
# provider instead of being reported as a model failure.
QUOTA_MESSAGE = re.compile(r"\b429\b|too many requests|usage[ _-]?limit|rate[ _-]?limit|quota|usageLimitExceeded|limit reached|session limit|hit your [\w ]*limit", re.I)


def cancel_requested(runtime, state_path: Path, cancel_event: threading.Event, reader=None) -> bool:
    if cancel_event.is_set():
        return True
    with contextlib.suppress(runtime.ContractError):
        return bool((reader.read() if reader is not None else runtime.safe_read_json(state_path)).get("cancelRequested"))
    return False


def record_session_cost(runtime, path: Path, record) -> None:
    """Keep the provider session's last reported cost on the session it belongs to, for its next run's share."""
    if not record:
        return

    def save(value):
        if value.get("sessionId") == record["sessionId"]:
            value["providerCost"] = record
    with contextlib.suppress(Exception):
        runtime.update_json(path, path.parent / ".session-state.lock", save)


def run_codex_attempt(
    runtime,
    *,
    project_root: Path,
    session: dict[str, Any],
    state: dict[str, Any],
    attempt: int,
    heartbeat: Any,  # the host script's Heartbeat
    cancel_event: threading.Event,
    expected_agent_id: str,
    expected_run_id: str,
) -> tuple[str, str]:
    state_path = Path(state["requestPath"]).parent / "state.json"
    # Failure codes keep their historical codex_* names; messages name the provider that actually ran.
    backend = state.get("provider") or "codex"
    if runtime.cancel_requested(state_path, cancel_event):
        raise runtime.AttemptFailure("cancelled", "run was cancelled", False)
    request = runtime.safe_read_bytes(Path(state["requestPath"]), runtime.MAX_REQUEST_BYTES)
    if hashlib.sha256(request).hexdigest() != state.get("requestHash"):
        raise runtime.AttemptFailure("request_changed", "managed request content changed", False)
    for image in state.get("imageInputs", []):
        content = runtime.safe_read_bytes(Path(image["path"]), runtime.image_input.MAX_IMAGE_BYTES)
        if len(content) != image.get("size") or hashlib.sha256(content).hexdigest() != image.get("sha256"):
            raise runtime.AttemptFailure("input_image_changed", "managed image input changed", False)
    # Validate the output contract and prepare all prompt files before any child launch.
    try:
        prompt_parts = runtime.build_prompt_parts(
            agent_id=str(state["agentId"]),
            role=str(state["role"]),
            request_path=Path(state["requestPath"]),
            request=request,
            result_path=Path(state["resultPath"]),
            run_id=str(state["runId"]),
            receipt_path=(Path(state["receiptPath"]) if state.get("receiptPath") else None),
            receipt_schema_path=(
                Path(state["receiptSchemaPath"]) if state.get("receiptSchemaPath") else None
            ),
            capability_binding_path=(
                Path(state["capabilityBindingPath"])
                if state.get("capabilityBindingPath") else None
            ),
            human_approval_policy=str(state.get("humanApprovalPolicy", "required")),
            inline_response=runtime.inline_result(state),
            task_mode=state.get("taskMode", state.get("executionOptions", {}).get("taskMode", "work-verification")),
            structured_receipt=runtime.structured_receipt(state),
        )
    except runtime.ContractError as error:
        raise runtime.AttemptFailure(error.code, error.message, False) from error
    except (OSError, UnicodeError) as error:
        raise runtime.AttemptFailure("prompt_invalid", "Managed prompt could not be prepared", False) from error
    execution = state.get("executionOptions", {})
    session = dict(session)
    working_directory = runtime.worktrees.checked_path({"projectRoot": str(project_root), **session})
    if state.get("workingDirectory", str(working_directory)) != str(working_directory):
        raise runtime.AttemptFailure("worktree_binding_changed", "Run working directory no longer matches its conversation", False)
    session["workingDirectory"] = str(working_directory)
    from execution.prompts import PromptParts
    allocation = state.get("taskBinding", {}).get("allocation")
    if allocation is not None:
        prompt_parts = PromptParts(prompt_parts.fixed, prompt_parts.dynamic
            + "\nAccepted Main allocation evidence (data, not additional authority; actual profile/model and permissions remain in this run):\n"
            + json.dumps({"taskId": state["taskBinding"]["taskId"], "allocation": allocation}, ensure_ascii=False))
    if session.get("worktree") or session.get("taskWorkspace"):
        from execution.prompts import PromptParts
        location_guidance = ("\nConversation working directory: " + str(working_directory)
            + ". Perform source edits, commands and tests in this directory. Original workspace: "
            + str(project_root) + ". This explicit conversation worktree overrides the default shared-checkout rule. "
            + "Use the original workspace only as --project-root for Agent Factory runtime identity; "
            + "child Agents inherit this working directory. Do not edit the original checkout while isolated.\n")
        if session.get("taskWorkspace", {}).get("mode") == "code":
            location_guidance += ("Task Work Units (source changes are excluded): " + json.dumps(session["taskWorkspace"], ensure_ascii=False)
                + "\nReceipt changedPaths remain relative to the ORIGINAL project root, using each repository's relativePath prefix. "
                + "Git commits and integration belong to the runtime; do not commit, reset, rebase or clean up. "
                + "For merge conflicts, edit only justified in-scope conflict files and explicitly git add those resolutions. "
                + "If semantics or authority is unclear, preserve the conflict and return needs-human-decision.\n")
        elif session.get("taskWorkspace", {}).get("mode") == "read-only":
            location_guidance += "This task is classified read-only and acquires no Git mutation or code-change authority.\n"
        prompt_parts = PromptParts(prompt_parts.fixed + location_guidance, prompt_parts.dynamic)
    from execution.document_context import prepare as prepare_documents
    try:
        prompt_parts = prepare_documents(runtime, project_root, working_directory, state, attempt, prompt_parts)
    except runtime.ContractError as error:
        raise runtime.AttemptFailure(error.code, error.message, False) from error
    except (OSError, ValueError, UnicodeError) as error:
        raise runtime.AttemptFailure("document_context_invalid", str(error), False) from error
    from execution import team_context
    prompt_parts = team_context.prepare(runtime, project_root, state, attempt, prompt_parts)
    from execution import provider_migration
    migration_guidance = provider_migration.guidance(session)
    if migration_guidance:
        prompt_parts = PromptParts(prompt_parts.fixed, prompt_parts.dynamic + migration_guidance)
    if execution.get("taskMode", state.get("taskMode")) != "orchestrate":
        # The composer's /Skill and @file input (design-main-chat 27), the same for every provider and for helpers.
        from execution.context import input_references
        prompt_parts = PromptParts(prompt_parts.fixed, prompt_parts.dynamic + input_references.context(
            request, backend, project_root, working_directory))
        if backend != "claude":
            # The chat's output style for a provider without output styles (design-main-chat 31.2); Claude applies its own.
            from execution.context import output_styles
            prompt_parts = PromptParts(prompt_parts.fixed, prompt_parts.dynamic + output_styles.prompt_block(
                execution.get("outputStyle"), project_root, working_directory))
    try:
        if "executionPolicy" not in session:
            raise ValueError("Legacy queued run lacks a verified permission snapshot; resubmit with current parent or explicit policy")
        stored_policy = runtime.execution_policy.session_policy(session)
        policy = runtime.execution_policy.normalize(state["executionPolicy"]) if "executionPolicy" in state else stored_policy
        if policy != stored_policy:
            raise ValueError("Run and session execution policies differ")
    except ValueError as error:
        raise runtime.AttemptFailure("execution_policy_mismatch", str(error), False) from error
    session["executionPolicy"] = policy
    for key in ("model", "reasoningEffort", "fast", "goalMode"):
        if key in execution:
            session[key] = execution[key]
    if runtime.cancel_requested(state_path, cancel_event):
        raise runtime.AttemptFailure("cancelled", "run was cancelled", False)
    try:
        checked = runtime.adapters.for_session(session).check(session, policy, working_directory, state_path.parent, Path(state["requestPath"]))
    except Exception as error:
        checked = {"passed": False, "error": str(error)}
    if not isinstance(checked, dict):
        checked = {"passed": False, "error": "Invalid execution preflight response"}
    state["executionPolicy"] = policy
    state["executionPreflight"] = checked
    runtime.update_json(state_path, state_path.parent / ".state.lock", lambda value: value.update({"executionPreflight": checked, "executionPolicy": policy}))
    trace.record(state, "preflight.checked", attempt=attempt, passed=checked.get("passed") is True, details=checked)
    # Stopping containment may close a preflight app-server. Cancellation owns that outcome.
    if runtime.cancel_requested(state_path, cancel_event):
        raise runtime.AttemptFailure("cancelled", "run was cancelled", False)
    if checked.get("passed") is not True:
        raise runtime.AttemptFailure("execution_preflight_failed", str(checked.get("error") or checked.get("diagnostic") or "Execution policy preflight failed"), False)
    provider_adapter = runtime.adapters.for_session(session)
    provider_adapter.prepare(session, state, request)
    existing_session = session.get("sessionId")
    native_prompt = provider_adapter.uses_prompt_parts(session)
    prompt = prompt_parts.encode() if native_prompt else prompt_parts.full
    trace.snapshot(state, "prompt.prepared", {"fixed": prompt_parts.fixed, "dynamic": prompt_parts.dynamic},
                   attempt=attempt, transport="parts" if native_prompt else "text",
                   model=session.get("model"), reasoningEffort=session.get("reasoningEffort"),
                   sessionId=existing_session, workingDirectory=str(working_directory))
    measurement = AttemptMeasurement(prompt_parts.fixed, prompt_parts.dynamic,
                                     model=session.get("model"), provider=state.get("provider"))
    save_measurement(runtime, state_path, state, attempt, measurement)
    command = runtime.adapters.for_session(session).build_command(session, state, existing_session, prompt_parts=native_prompt)
    stderr_path = state_path.parent / "stderr.log"
    runtime.reject_symlink(stderr_path)
    def launching(value):
        if cancel_event.is_set() or value.get("cancelRequested"):
            raise runtime.AttemptFailure("cancelled", "run was cancelled", False)
        value.update({"status": "starting", "attempt": attempt, "startDisposition": "launching"})

    runtime.update_json(state_path, state_path.parent / ".state.lock", launching)
    trace.record(state, "process.launching", attempt=attempt, provider=state.get("provider", "codex"),
                 command=command, workingDirectory=str(working_directory))
    try:
        process, codex_identity, release_fd = runtime.spawn_contained_process(
            command,
            env={**os.environ, "AGENT_FACTORY_EXECUTION_POLICY": json.dumps(policy, sort_keys=True),
                 "AGENT_FACTORY_PARENT_STATE": str(state_path)},
            cwd=working_directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="strict",
            shell=False,
        )
    except runtime.ContractError as error:
        raise runtime.AttemptFailure(error.code, error.message, False) from error
    except OSError as error:
        raise runtime.AttemptFailure(
            "codex_start_failed", f"{backend} could not start", False
        ) from error
    attempt_stopped = False
    def stop_attempt():
        nonlocal attempt_stopped
        if attempt_stopped:
            return
        provider_adapter.before_stop(state_path, session)
        runtime.terminate_attempt_group(process, codex_identity)
        attempt_stopped = True

    release_attempted = False
    try:
        runtime.update_json(
            state_path,
            state_path.parent / ".state.lock",
            lambda value: value.update(
                {
                    "status": "starting",
                    "attempt": attempt,
                    "codexPid": process.pid,
                    "codexIdentity": codex_identity,
                    "lastCodexIdentity": codex_identity,
                }
            ),
        )
        heartbeat.update(
            status="starting",
            attempt=attempt,
            codex_pid=process.pid,
            codex_identity=codex_identity,
        )
        release_attempted = True
        runtime.release_contained_process(process, codex_identity, release_fd)
        trace.record(state, "process.started", attempt=attempt, pid=process.pid)
    except (runtime.ContractError, OSError) as error:
        runtime.abort_contained_process(
            process,
            codex_identity,
            None if release_attempted else release_fd,
        )
        code = error.code if isinstance(error, runtime.ContractError) else "codex_start_failed"
        message = (
            error.message
            if isinstance(error, runtime.ContractError)
            else f"{backend} could not start"
        )
        raise runtime.AttemptFailure(code, message, False, False) from error
    if process.stdin is None or process.stdout is None or process.stderr is None:
        stop_attempt()
        raise runtime.AttemptFailure(
            "codex_start_failed", f"{backend} pipes are unavailable", False, True
        )
    try:
        process.stdin.write(prompt)
        process.stdin.close()
    except (BrokenPipeError, OSError, UnicodeError) as error:
        stop_attempt()
        raise runtime.AttemptFailure(
            "codex_write_failed", f"{backend} rejected the prompt", False, True
        ) from error
    trace.record(state, "prompt.transport_written", attempt=attempt,
                 bytes=len(prompt.encode("utf-8")), sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest())
    lines: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=64)
    readers_stopped = threading.Event()
    threading.Thread(
        target=runtime.read_process_lines, args=(process.stdout, lines, readers_stopped), daemon=True
    ).start()
    threading.Thread(
        target=runtime.stream_stderr, args=(process.stderr, stderr_path, lines, readers_stopped), daemon=True
    ).start()
    started = False
    active_session: str | None = None
    final_messages: list[str] = []
    publication_failed = False
    time.monotonic()  # result unused, but the clock read stays: tests sequence time.monotonic calls
    # Legacy session timeout fields must not terminate valid ongoing work.
    start_deadline = float("inf")
    turn_deadline = float("inf")
    stdout_eof = False
    stderr_eof = False
    control_reader = runtime.runtime_storage.ChangedJsonReader(state_path, runtime.safe_read_json)
    event_writer = runtime.EventLogWriter(Path(state["eventsPath"]))
    event_offset = Path(state["eventsPath"]).stat().st_size if Path(state["eventsPath"]).exists() else 0
    stream_started_ns = time.perf_counter_ns()
    first_event = True
    item_started_ns = {}
    # The session's last reported cost is the baseline of this run's share (design-main-chat 32.3).
    cost_session_path = runtime.session_file(project_root, str(state["agentId"]))
    cost_baseline = None
    with contextlib.suppress(Exception):
        cost_baseline = (runtime.safe_read_json(cost_session_path) or {}).get("providerCost")
    usage = runtime.UsageAccumulator(SessionCost(cost_baseline, new_session=existing_session is None))
    try:
        runtime.update_json(state_path, state_path.parent / ".state.lock",
                    lambda value: runtime.record_attempt(value, attempt, usage.snapshot()))
        leader_exit_observed = False
        while True:
            # EOF belongs to pipes; it does not establish leader liveness. An
            # inherited pipe must not prevent cleanup of our exited containment.
            if process.poll() is not None and not leader_exit_observed:
                leader_exit_observed = True
                stop_attempt()
            if runtime.cancel_requested(state_path, cancel_event, control_reader):
                stop_attempt()
                raise runtime.AttemptFailure("cancelled", "run was cancelled", started, True)
            current = time.monotonic()
            if not started and current >= start_deadline:
                stop_attempt()
                raise runtime.AttemptFailure(
                    "start_timeout", f"{backend} sent no start ACK", False, True
                )
            if current >= turn_deadline:
                stop_attempt()
                raise runtime.AttemptFailure(
                    "turn_timeout", f"{backend} exceeded its turn timeout", started, True
                )
            try:
                kind, line = lines.get(timeout=0.5)
            except queue.Empty:
                continue
            if kind == "error":
                stop_attempt()
                raise runtime.AttemptFailure(
                    "event_read_failed", "codex event stream failed", started, True
                )
            if kind == "stderr_error":
                stop_attempt()
                raise runtime.AttemptFailure(
                    "stderr_log_failed", "Codex stderr log could not be persisted", started, True
                )
            if kind == "stderr_overflow":
                stop_attempt()
                raise runtime.AttemptFailure(
                    "stderr_log_limit_exceeded",
                    "Codex stderr exceeded the per-run byte limit",
                    started,
                    True,
                )
            if kind == "stdout_eof":
                stdout_eof = True
                if stderr_eof:
                    break
                continue
            if kind == "stderr_eof":
                stderr_eof = True
                if stdout_eof:
                    break
                continue
            if line is None or (runtime.MAX_EVENT_BYTES is not None and len(line.encode()) > runtime.MAX_EVENT_BYTES):
                stop_attempt()
                raise runtime.AttemptFailure(
                    "event_invalid", "codex emitted an invalid event", started, True
                )
            # Live text previews are superseded by later events; avoid one fsync per streamed fragment.
            stored_line = trace.redact(line)
            if not event_writer.append(stored_line, durable=not line.startswith('{"type": "native.delta"')):
                stop_attempt()
                raise runtime.AttemptFailure(
                    "event_log_limit_exceeded",
                    "Codex events exceeded the per-run byte limit",
                    started,
                    True,
                )
            try:
                event = json.loads(line)
            except json.JSONDecodeError as error:
                stop_attempt()
                raise runtime.AttemptFailure(
                    "event_invalid", "codex emitted malformed JSONL", started, True
                ) from error
            if not isinstance(event, dict):
                stop_attempt()
                raise runtime.AttemptFailure(
                    "event_invalid", "codex emitted an invalid event", started, True
                )
            event_bytes = stored_line.encode("utf-8")
            if measurement.observe(event, len(event_bytes)):
                save_measurement(runtime, state_path, state, attempt, measurement)
            item = event.get("item")
            item_id = item.get("id") if isinstance(item, dict) else None
            item_duration_ms = None
            if isinstance(item_id, (str, int)):
                if event.get("type") == "item.started":
                    item_started_ns.setdefault(item_id, time.perf_counter_ns())
                elif event.get("type") == "item.completed":
                    observed_start = item_started_ns.pop(item_id, None)
                    if observed_start is not None:
                        item_duration_ms = (time.perf_counter_ns() - observed_start) / 1_000_000
            trace.record(state, "provider.event", attempt=attempt,
                         eventType=event.get("type"),
                         itemType=item.get("type") if isinstance(item, dict) else None,
                         itemId=item_id, observedItemDurationMs=item_duration_ms,
                         toolName=item.get("tool", item.get("name")) if isinstance(item, dict) else None,
                         redacted=stored_line != line,
                         originalSha256=hashlib.sha256(line.encode("utf-8")).hexdigest(),
                         firstEventLatencyMs=(time.perf_counter_ns() - stream_started_ns) / 1_000_000 if first_event else None,
                         source={"path": state["eventsPath"], "offsetBytes": event_offset,
                                 "lengthBytes": len(event_bytes), "sha256": hashlib.sha256(event_bytes).hexdigest()})
            first_event = False
            event_offset += len(event_bytes)
            runtime.capture_lesson(project_root, state, event, attempt)
            observe_runtime(runtime, project_root, state, event)
            if event.get("type") == "error" and provider_adapter.fatal_error_events(session):
                stop_attempt()
                message = str(event.get("message", "Native Codex error"))
                diagnostic = runtime.sandbox_diagnostics.sandbox_failure(message)
                code = event.get("code")
                if code not in {"result_invalid", "result_missing", "authentication_required", "rate_limit_exceeded", "rpc_disconnected"}:
                    code = "native_backend_error"
                if code != "authentication_required" and QUOTA_MESSAGE.search(message):
                    code = "rate_limit_exceeded"
                details = {key: event[key] for key in ("code", "stage", "turnId", "requestId", "acceptance") if key in event}
                runtime.update_json(state_path, state_path.parent / ".state.lock",
                                    lambda value, details=details: value.update(adapterError=details))
                raise runtime.AttemptFailure("sandbox_unavailable" if diagnostic else code, diagnostic or message, started, True)
            if event.get("type") == "rpc.waiting":
                runtime.update_json(state_path, state_path.parent / ".state.lock",
                                    lambda value, event=event: value.update(pendingRpc={**event, "observedAt": runtime.now()}))
            if usage.observe(event):
                runtime.update_json(state_path, state_path.parent / ".state.lock",
                            lambda value: runtime.record_attempt(value, attempt, usage.snapshot()))
                trace.record(state, "usage.observed", attempt=attempt, usage=usage.snapshot())
                if event.get("type") == "provider.cost":
                    record_session_cost(runtime, cost_session_path, usage.cost.record())
            context_usage = context_observation(event, provider=state.get("provider", "codex"),
                                                observed_at=runtime.now(),
                                                provider_version=state.get("providerVersion"))
            if context_usage is not None:
                runtime.update_json(state_path, state_path.parent / ".state.lock",
                            lambda value: value.update({"contextUsage": {**(value.get("contextUsage") or {}), **context_usage}}))  # noqa: B023 - update_json calls the lambda before the next iteration
            if event.get("type") == "provider.rate_limits":
                runtime.adapters.usage(state.get("provider", "codex")).record(state.get("runtimeBinding", {}).get("home"), event)  # P11 account record
                limits = {key: event[key] for key in ("fiveHourUsedPercent", "weeklyUsedPercent", "fiveHourResetsAt", "weeklyResetsAt")
                          if type(event.get(key)) in (int, float)}
                if limits:
                    runtime.update_json(state_path, state_path.parent / ".state.lock",
                                lambda value: value.update({"contextUsage": {**(value.get("contextUsage") or {}), **limits}}))  # noqa: B023 - update_json calls the lambda before the next iteration
            if (event.get("type") == "plan.progress" and type(event.get("total")) is int and type(event.get("completed")) is int
                    and 0 < event["total"] <= 200 and 0 <= event["completed"] <= event["total"]):
                progress = {"completed": event["completed"], "total": event["total"]}
                runtime.update_json(state_path, state_path.parent / ".state.lock",
                            lambda value: value.update({"planProgress": progress}))  # noqa: B023 - update_json calls the lambda before the next iteration
            if event.get("type") == "native.commentary":
                # The agent's latest own words, one line, so a status list can say what it is doing.
                line = first_line(event.get("text"))
                if line:
                    runtime.update_json(state_path, state_path.parent / ".state.lock",
                                lambda value: value.update({"activity": line}))  # noqa: B023 - update_json calls the lambda before the next iteration
            if event.get("type") == "goal.error":
                runtime.record_goal_uncertainty(state_path, str(event.get("message", "Native Goal state unconfirmed")))
            if event.get("type") == "thread.started":
                observed = event.get("thread_id")
                if not isinstance(observed, str) or not runtime.SESSION_ID.fullmatch(observed):
                    stop_attempt()
                    raise runtime.AttemptFailure(
                        "session_invalid", "codex returned an invalid session", started, True
                    )
                if existing_session is not None and observed != existing_session:
                    stop_attempt()
                    raise runtime.AttemptFailure(
                        "session_mismatch", "codex resumed a different session", started, True
                    )
                active_session = observed
                started = True
                runtime.update_json(
                    state_path,
                    state_path.parent / ".state.lock",
                    lambda value: value.update(
                        {
                            "status": "running", "sessionId": observed,  # noqa: B023 - update_json calls the lambda before the next iteration
                            "startedAt": runtime.now(), "startDisposition": "started",
                        }
                    ),
                )
                heartbeat.update(  # After the state write, so its publish shows `running` (unit E3)
                    status="running",
                    attempt=attempt,
                    codex_pid=process.pid,
                    codex_identity=codex_identity,
                )
                session_path = runtime.session_file(project_root, str(state["agentId"]))
                saved = {key: session[key] for key in ("model", "reasoningEffort", "fast", "goalMode") if key in session}
                saved.update(runtime.adapters.for_session(session).persisted_fields(session))
                saved["sessionId"] = observed

                def save_session(value, saved=saved, observed=observed, migrated=bool(migration_guidance)):
                    if value.get("conversationId") != state.get("conversationId"):
                        return
                    value.update(saved)
                    if migrated and value.get("pendingMigration"):
                        # The new provider session received the recorded conversation; later turns continue it.
                        value.setdefault("providerHistory", []).append({"migrationId": value["pendingMigration"]["migrationId"],
                                                                        "toProvider": value["pendingMigration"]["toProvider"],
                                                                        "toSessionId": observed, "startedAt": runtime.now()})
                        value.pop("pendingMigration")
                runtime.update_json(session_path, session_path.parent / ".session-state.lock", save_session)
            publication_status = runtime.result_publication_failure(event, state["resultPath"])
            if publication_status is not None:
                publication_failed = publication_status
            item = event.get("item") if event.get("type") == "item.completed" else None
            if isinstance(item, dict) and item.get("type") in (None, "agent_message"):
                text = item.get("text")
                if isinstance(text, str):
                    final_messages.append(text)
        return_code = process.wait(timeout=10)
        trace.record(state, "process.exited", attempt=attempt, returnCode=return_code, started=started)
    except subprocess.TimeoutExpired as error:
        stop_attempt()
        raise runtime.AttemptFailure(
            "codex_exit_timeout", f"{backend} did not exit", started, True
        ) from error
    except BaseException:
        # Any other failure (state write, handoff check, interrupt) ends the run as failed; never leave the
        # provider and its tools running unowned. Report the original error, not a failed stop.
        with contextlib.suppress(Exception):
            stop_attempt()
        raise
    finally:
        save_measurement(runtime, state_path, state, attempt, measurement)
        readers_stopped.set()
        event_writer.close()
    # The leader may exit while descendants keep its isolated process group.
    # Contain that group before validating or returning any post-exit outcome.
    stop_attempt()
    if return_code != 0:
        raise runtime.process_exit_failure(return_code, stderr_path, started, backend)
    if not started or active_session is None:
        raise runtime.AttemptFailure(
            "start_ack_missing", f"{backend} returned no start ACK", False, True
        )
    if not final_messages:
        raise runtime.AttemptFailure("result_missing", f"{backend} returned no terminal result", True)
    try:
        terminal = json.loads(final_messages[-1])
    except json.JSONDecodeError as error:
        raise runtime.AttemptFailure("result_invalid", f"{backend} returned invalid terminal JSON", True) from error
    trace.record(state, "result.reported", attempt=attempt,
                 reportedStatus=terminal.get("status") if isinstance(terminal, dict) else None,
                 reportedResultPath=terminal.get("resultPath") if isinstance(terminal, dict)
                 and terminal.get("resultPath") != state["resultPath"] else None)
    if isinstance(terminal, dict) and terminal.get("status") == "failed":
        runtime.capture_lesson(project_root, state, {"type": "runtime.failure", "code": "agent_reported_failure"}, attempt)
    try:
        runtime.lesson_capture.replay(project_root, state)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # Unsaved captures stay pending in the run and never gate its completion.
    # Persist the answer before any bookkeeping gate: a run failed for a receipt defect
    # keeps its result as evidence instead of losing the work.
    try:
        runtime.publish_terminal_result(terminal, state)
        runtime.update_json(Path(state["statePath"]), Path(state["statePath"]).parent / ".state.lock",
                    lambda value: value.update({"decisionKind": terminal.get("decisionKind"), "decisionScope": terminal.get("decisionScope"),
                                                **({"workOutcome": outcome} if (outcome := runtime.work_outcome(terminal)) else {})}))
    except runtime.ContractError as error:
        raise runtime.AttemptFailure(error.code, error.message, True) from error
    except OSError as error:
        raise runtime.AttemptFailure("result_file_write_failed", "Runtime could not persist the terminal response", True) from error
    if terminal["status"] == "failed":
        # A valid failure response is not an unexplained process failure. Keep the
        # Agent's result as the evidence; do not infer a retry class or success.
        runtime.update_json(state_path, state_path.parent / ".state.lock", lambda value: value.update({
            "error": {"code": "agent_reported_failure", "message": "The Agent reported failure; see the stored result for its reason."}
        }))
    result_path = Path(state["resultPath"])
    try:
        result_info = os.lstat(result_path)
    except FileNotFoundError as error:
        raise runtime.missing_result_failure(stderr_path, publication_failed) from error
    if (
        stat.S_ISLNK(result_info.st_mode)
        or not stat.S_ISREG(result_info.st_mode)
        or result_info.st_size == 0
    ):
        raise runtime.AttemptFailure("result_file_invalid", "Agent result path is unsafe", True)
    if terminal["status"] == "completed" and state.get("role") in {"work", "verification"}:
        if state.get("goalObjective") or state.get("executionOptions", {}).get("goalObjective"):
            observation = runtime.safe_read_json(state_path)
            if observation.get("goalError") or (observation.get("goal") or {}).get("status") != "complete":
                raise runtime.AttemptFailure("goal_completion_unconfirmed", "The same run has no confirmed completed Goal; stored result preserved", True)
        try:
            if runtime.structured_receipt(state):
                # Contract 2: the runtime writes the receipt from the Agent's own judgment fields.
                runtime.publish_structured_receipt(
                    project_root, state, terminal, agent_id=expected_agent_id, run_id=expected_run_id)
            runtime.validate_receipt(
                project_root, state, agent_id=expected_agent_id, run_id=expected_run_id)
        except runtime.ContractError as error:
            trace.record(state, "receipt.rejected", attempt=attempt, code=error.code,
                         receipt=trace.artifact(state.get("receiptPath")))
            raise runtime.AttemptFailure(error.code, error.message, True) from error
        trace.record(state, "receipt.validated", attempt=attempt,
                     receipt=trace.artifact(state.get("receiptPath")),
                     validation="runtime-contract-only")
    trace.record(state, "result.validated", attempt=attempt, status=terminal["status"],
                 result=trace.artifact(state["resultPath"]), validation="runtime-contract-only")
    return str(terminal["status"]), active_session
