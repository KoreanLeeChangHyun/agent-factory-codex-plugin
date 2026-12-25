"""The worker process of one run: its attempt loop, terminal state and lesson capture.

Split from `runs/attempt.py` (refactoring unit 30). `run_codex_attempt` (one provider attempt) stays there; the worker
reaches it, like every shared name, through the host as `runtime.<name>`. The old names `runs.attempt.worker`,
`mark_terminal` and `capture_lesson` remain importable.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from contracts import status as run_status
from runs import trace


def capture_lesson(runtime, project_root, state, event, attempt):
    try:
        result = runtime.lesson_capture.observe(project_root, state, event, attempt)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result = {"saved": False, "error": type(error).__name__}
        pending = runtime.lesson_capture.audit(state)
        if pending:
            result["pending"] = pending[0]
    if result is not None and not result.get("saved"):
        state_path = Path(state["statePath"])
        runtime.update_json(state_path, state_path.parent / ".state.lock",
                    lambda value: value.setdefault("lessonRecording", []).append(result))
    return result


def mark_terminal(
    runtime,
    state_path: Path,
    status: str,
    error: dict[str, str] | None = None,
    *,
    attempt: int | None = None,
    start_disposition: str | None = None,
    active_only: bool = False,
) -> bool:
    """Write a terminal status; with active_only, a run that already ended keeps its own."""
    handoff_refusal = None
    def change(value: dict[str, Any]) -> None:
        nonlocal handoff_refusal
        handoff_refusal = None
        if active_only and value.get("status") not in runtime.ACTIVE_STATES:
            raise runtime.ContractError("run_terminal", "run is already terminal")
        # Serialize stop versus completion/failure under the same lock as the cancel command.
        cancelled = value.get("cancelRequested") and value.get("status") in runtime.ACTIVE_STATES
        value.update(
            {
                "status": "cancelled" if cancelled else status,
                "codexPid": None,
                "codexIdentity": None,
                "finishedAt": runtime.now(),
                "unread": True,
                "error": None if cancelled else error,
            }
        )
        if attempt is not None:
            value["attempt"] = attempt
        if start_disposition is not None:
            value["startDisposition"] = start_disposition
        if value.get("handoffBinding"):
            from execution.handoff import finish_run
            try:
                finish_run(runtime, runtime.resolve_project_root(Path(value["runtimeBinding"]["projectRoot"])), value)
            except runtime.ContractError as refusal:
                # A former response owner's result must not touch the handoff, but the run itself still ends;
                # aborting here would leave it active forever with its result already saved.
                handoff_refusal = {"code": refusal.code, "message": refusal.message}

    try:
        terminal_state = runtime.update_json(state_path, state_path.parent / ".state.lock", change)
    except runtime.ContractError as error:
        if not active_only or error.code != "run_terminal":
            raise
        return False
    # Journal only a committed transition, using the cancellation-resolved state.
    trace.checkpoint(terminal_state, "run.final_state")
    if handoff_refusal:
        trace.record(terminal_state, "handoff.finish_refused", **handoff_refusal)
    trace.record(terminal_state, "run.terminal", status=terminal_state["status"], error=terminal_state.get("error"),
                 result=trace.artifact(terminal_state.get("resultPath")), receipt=trace.artifact(terminal_state.get("receiptPath")),
                 stderr=trace.artifact(state_path.parent / "stderr.log"))
    if status == "completed":
        try:
            from execution.handoff import schedule_standby
            value = runtime.safe_read_json(state_path)
            schedule_standby(runtime, runtime.resolve_project_root(Path(value["runtimeBinding"]["projectRoot"])), value)
        except Exception:  # Preparation is optional; the published terminal result stands.
            pass
    return True


def worker(runtime, args: argparse.Namespace) -> int:
    project_root = runtime.resolve_project_root(args.project_root)
    state_path = runtime.state_file(project_root, args.agent, args.run_id)
    state = runtime.find_run(project_root, args.agent, args.run_id)
    worker_identity = runtime.process_identity(os.getpid())
    runtime.update_json(
        state_path,
        state_path.parent / ".state.lock",
        lambda value: value.update(
            {"workerPid": os.getpid(), "workerIdentity": worker_identity}
        ),
    )
    session = runtime.load_session(project_root, args.agent)
    heartbeat = runtime.Heartbeat(
        Path(state["heartbeatPath"]), state_path, float(session["heartbeatInterval"])
    )
    cancel_event = threading.Event()

    def request_cancel(_signum: int, _frame: object) -> None:
        cancel_event.set()

    signal.signal(signal.SIGTERM, request_cancel)
    signal.signal(signal.SIGINT, request_cancel)
    heartbeat.start()
    # Relays what the agent wrote to its outbox while it runs; providers sandbox every other path.
    from execution import team_context
    relay = team_context.Relay(runtime, project_root, state)
    relay.start()
    lock_path = runtime.agent_directory(project_root, args.agent) / ".session.lock"
    try:
        with runtime.file_lock(lock_path):
            state = runtime.safe_read_json(state_path)
            if state.get("status") in runtime.TERMINAL_STATES:
                return 0
            if state.get("cancelRequested") is True:
                runtime.mark_terminal(state_path, "cancelled")
                heartbeat.update(status="cancelled", attempt=0, codex_pid=None)
                return 1
            max_attempts = int(state["maxAttempts"])
            while int(state.get("attempt", 0)) < max_attempts:
                attempt = int(state.get("attempt", 0)) + 1
                attempt_started_ns = time.perf_counter_ns()
                try:
                    attempt_state = runtime.safe_read_json(state_path)
                    trace.record(attempt_state, "attempt.started", attempt=attempt)
                    terminal_status, _session_id = runtime.run_codex_attempt(
                        project_root=project_root,
                        session=runtime.load_session(project_root, args.agent),
                        state=attempt_state,
                        attempt=attempt,
                        heartbeat=heartbeat,
                        cancel_event=cancel_event,
                        expected_agent_id=args.agent,
                        expected_run_id=args.run_id,
                    )
                    trace.record(attempt_state, "attempt.finished", attempt=attempt, status=terminal_status,
                                 durationMs=(time.perf_counter_ns() - attempt_started_ns) / 1_000_000)
                    # Deliver the turn's last messages before anyone observes the run as finished.
                    relay.flush()
                    runtime.mark_terminal(state_path, terminal_status,
                                          runtime.safe_read_json(state_path).get("error") if terminal_status == "failed" else None)
                    terminal_status = runtime.safe_read_json(state_path)["status"]
                    heartbeat.update(
                        status=terminal_status, attempt=attempt, codex_pid=None
                    )
                    return 1 if terminal_status in run_status.UNSUCCESSFUL else 0
                except runtime.AttemptFailure as failure:
                    if runtime.cancel_requested(state_path, cancel_event):
                        failure = runtime.AttemptFailure("cancelled", "run was cancelled", failure.started, failure.launched)
                    trace.exception(state, "attempt.failed", failure, attempt=attempt, code=failure.code,
                                    started=failure.started, launched=failure.launched,
                                    durationMs=(time.perf_counter_ns() - attempt_started_ns) / 1_000_000)
                    if failure.code != "cancelled":
                        runtime.capture_lesson(project_root, state, {"type": "runtime.failure", "code": failure.code}, attempt)
                    disposition = (
                        "started"
                        if failure.started
                        else "launching"
                        if failure.launched
                        else "not-started"
                    )
                    if failure.code == "cancelled":
                        runtime.mark_terminal(
                            state_path,
                            "cancelled",
                            attempt=attempt,
                            start_disposition=disposition,
                        )
                        heartbeat.update(status="cancelled", attempt=attempt, codex_pid=None)
                        return 1
                    if failure.started or failure.launched or attempt >= max_attempts or failure.code in {"execution_preflight_failed", "execution_policy_mismatch"}:
                        runtime.mark_terminal(
                            state_path,
                            "failed",
                            {"code": failure.code, "message": failure.message},
                            attempt=attempt,
                            start_disposition=disposition,
                        )
                        heartbeat.update(
                            status="failed", attempt=attempt, codex_pid=None
                        )
                        return 1
                    state = runtime.update_json(
                        state_path,
                        state_path.parent / ".state.lock",
                        lambda value: value.update(
                            {
                                "attempt": attempt,  # noqa: B023 - update_json calls the lambda before the next iteration
                                "codexPid": None,
                                "codexIdentity": None,
                                "status": "queued",
                                "startDisposition": disposition,  # noqa: B023 - update_json calls the lambda before the next iteration
                            }
                        ),
                    )
                    heartbeat.update(status="queued", attempt=attempt, codex_pid=None)
                    trace.record(state, "attempt.retry_scheduled", attempt=attempt, nextAttempt=attempt + 1,
                                 reason=failure.code)
            failure = runtime.AttemptFailure(
                "attempts_exhausted", "no execution attempt remained", False
            )
            runtime.mark_terminal(
                state_path,
                "failed",
                {"code": failure.code, "message": failure.message},
            )
            heartbeat.update(
                status="failed", attempt=int(state.get("attempt", 0)), codex_pid=None
            )
            return 1
    except runtime.ContractError as error:
        trace.exception(state, "worker.failed", error)
        with contextlib.suppress(Exception):
            runtime.mark_terminal(
                state_path, "failed", {"code": error.code, "message": error.message}
            )
        heartbeat.update(status="failed", attempt=0, codex_pid=None)
        return 1
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as error:
        trace.exception(state, "worker.failed", error)
        with contextlib.suppress(Exception):
            runtime.mark_terminal(
                state_path,
                "failed",
                {"code": "worker_failure", "message": str(error)},
            )
        heartbeat.update(status="failed", attempt=0, codex_pid=None)
        return 1
    finally:
        # The final relay delivers what the agent wrote just before its turn ended.
        with contextlib.suppress(Exception):
            relay.stop()
        # The run's outcome is stored; now record what earlier runs could not write. Best effort:
        # it never changes this run's status and whatever fails stays pending.
        with contextlib.suppress(Exception):
            runtime.lesson_capture.replay(project_root, state)
            runtime.lesson_capture.apply_pending(project_root, state)
            runtime.update_json(state_path, state_path.parent / ".state.lock",
                                lambda value: value.update(pendingLessons=len(runtime.lesson_capture.audit(state))))
        # Queue the run's observed facts for a lesson writer that Main assigns; never written by Main.
        with contextlib.suppress(Exception):
            runtime.lesson_capture.collect(state)
        heartbeat.close()
