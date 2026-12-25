"""Failure classification of a stopped loop.

`failure_class(error)` tells a caller what a loop's recorded stop means, so it picks repair, re-inspection,
escalation or a Human. This module is the single owner of those classes; the supervision report and the
operation-record CLI read it too.
"""

from __future__ import annotations

from typing import Any

from contracts import status as run_status

# The driver's stop after its transient retries ran out (see host.TRANSIENT_RETRY_LIMIT).
RETRY_EXHAUSTED_ERROR = "driver_retry_exhausted"
# Control-plane stops that leave the accepted child and graph intact; `heal` may resume them.
DRIVER_ONLY_ERRORS = {"driver_launch_failed", RETRY_EXHAUSTED_ERROR}
# What a stopped loop means for its caller. `contract`: the Agent's output broke its contract; a
# repair turn or a stronger profile can fix it. `transient`: the control plane failed; inspect and
# reconcile, the work itself is not at fault. `provider`: the model backend failed. `environment`:
# the host or policy must change first; another attempt fails the same way. `human`: a Human decides.
FAILURE_CLASSES = {
    "contract": {
        "receipt_missing", "receipt_format_invalid", "receipt_path_contract_invalid", "receipt_invalid",
        "receipt_binding_invalid", "receipt_tests_invalid", "receipt_decision_invalid",
        "receipt_capability_invalid", "finding_binding_invalid", "result_invalid", "result_missing",
        "result_file_missing", "result_file_invalid",
    },
    "transient": {
        "child_runtime_failure", "runtime_failure", "driver_error", "driver_launch_failed", RETRY_EXHAUSTED_ERROR,
        "heartbeat_timeout", "event_read_failed", "codex_exit_timeout", "worker_failure",
        "started_run_not_replayable", "run_start_unknown",
        "task_target_busy", "task_workspace_busy", "lock_busy", "task_target_changed",
    },
    "provider": {
        "native_backend_error", "codex_failed", "event_invalid", "turn_timeout", "start_timeout",
        "start_ack_missing", "session_invalid", "session_mismatch",
    },
    "environment": {
        "sandbox_unavailable", "execution_preflight_failed", "execution_policy_mismatch",
        "provider_not_found", "codex_start_failed", "worktree_binding_changed", "authentication_required",
        "task_repository_invalid", "task_repository_overlap", "parent_session_invalid",
        "parent_conversation_reset", "task_workspace_binding", "task_workspace_missing",
        "task_target_busy_timeout", "task_workspace_busy_timeout", "lock_busy_timeout",
        "task_preparation_failed", "task_guidance_missing", "task_guidance_unsafe", "task_check_input_changed",
    },
    "human": {run_status.DECISION, "revision_limit_reached", run_status.CANCELLED},
    # The provider's usage or rate limit: the same task continues on another provider (Human decision 2026-10-18,
    # message 73404444).
    "quota": {"rate_limit_exceeded"},
}


# Integration refusals that keep Work Units unmerged. Under the Human's Work isolation toggle they end the
# task with the preserved branches reported instead of waiting for a Human; busy targets stay transient.
PRESERVED_INTEGRATION_ERRORS = {
    "task_target_dirty", "task_integration_check_failed", "task_check_modified_sources", "task_merge_failed",
    "task_target_changed", "task_changes_outside_receipt", "task_target_checkout_exists",
}


# Codes the runtime no longer raises; loops stopped by them before keep their class.
RETIRED_FAILURE_CODES = {"lesson_recording_incomplete": "contract"}
# Control-plane stops whose child run may still have ended on its own. `heal` reads that run once per stop and
# shows its real outcome: a cancelled run ends the loop as cancelled, a completed one resumes the same graph,
# which checks the run again (observed 2026-12-20/22: nine helpers whose runs completed or were cancelled stayed
# `runtime-error`). Only stops of the loop's own control plane qualify; a stop the child reported, a failed run, a
# Human decision and a contract error keep their stop.
SETTLEABLE_ERRORS = {"driver_error", "dispatch_binding_invalid", run_status.CANCELLED}


def settle_key(state: Any) -> str | None:
    """The stop `heal` reads the child of once: its code and the child run or dispatch, or None when unsettleable."""
    error = state.get("controlPlaneError") if isinstance(state, dict) else None
    if state.get("status") != run_status.RUNTIME_ERROR or not isinstance(error, dict) or error.get("code") not in SETTLEABLE_ERRORS:
        return None
    child = state.get("currentChild") if isinstance(state.get("currentChild"), dict) else {}
    pending = state.get("pendingDispatch") if isinstance(state.get("pendingDispatch"), dict) else {}
    target = child.get("runId") or pending.get("dispatchId")
    return f"{error['code']}:{target}" if isinstance(target, str) else None


def settleable(state: Any) -> bool:
    """A stopped loop whose child `heal` has not read since this stop."""
    key = settle_key(state)
    return key is not None and (state.get("settled") or {}).get("key") != key


def failure_class(error: Any) -> str | None:
    """Classify a recorded stop so callers pick repair, re-inspection, escalation or a Human."""
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        return None
    return next((name for name, codes in FAILURE_CLASSES.items() if error["code"] in codes),
                RETIRED_FAILURE_CODES.get(error["code"], "unknown"))
