"""The loop driver.

The background process that reconciles an active loop until it stops: its launch (a systemd user service,
or a detached session), its restart after a plugin update, and healing or sweeping loops left without one.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from system import watch as file_watch


def open_watch():
    """The file watch a driver waits on, or None where the OS offers none (the driver then reconciles each cycle)."""
    return file_watch.open_watch()


def waited_files(path: Path, child: Any) -> list[Path]:
    """The loop state and, while a child runs, the child's run state: the files a reconcile result depends on."""
    files = [path]
    if isinstance(child, dict) and child.get("agentId") and child.get("runId"):
        # <agents>/<work agent>/loops/<loop>/state.json -> <agents>/<child agent>/runs/<run>/state.json
        files.append(path.parents[3] / str(child["agentId"]) / "runs" / str(child["runId"]) / "state.json")
    return files


def waits_for_child(host, observed: dict[str, Any], child: Any) -> bool:
    """Whether a reconcile found the loop only waiting for the same running child it read before."""
    current = observed.get("currentChild")
    return (observed.get("status") == "active" and isinstance(child, dict) and isinstance(current, dict)
            and current.get("status") not in host.CHILD_TERMINAL
            and current.get("agentId") == child.get("agentId") and current.get("runId") == child.get("runId"))


def status_hint(path: Path) -> Any:
    """The status a run state file records, as a wake hint only: exec's status read still decides. A running
    worker rewrites its state for usage and progress, which never changes what a waiting loop does."""
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return ("unreadable", file_watch.signature(path))
    return value.get("status") if isinstance(value, dict) else ("invalid", file_watch.signature(path))


def wait_basis(files: list[Path]) -> tuple[Any, Any]:
    """What a waiting loop's next reconcile depends on: the loop state file and the child's recorded status."""
    return file_watch.signature(files[0]), status_hint(files[1]) if len(files) > 1 else None


def await_change(host, watch, files: list[Path], before: tuple[Any, Any], stale_at: float, earliest: float) -> str:
    """Wait until the loop state or the child's status differs from `before` ("changed"), the stale-child check is
    due ("stale") or a plugin update removed this driver's copy ("replaced").

    A notification wakes the wait at once; every RECONCILE_SECONDS both are compared anyway, so a lost
    notification costs at most the old cycle. A change is reconciled no earlier than `earliest`, so the driver
    never calls exec more often than its cycle did."""
    for file in files:
        watch.add(file.parent, (file.name,))
    child_signature = None
    while True:
        changed = file_watch.signature(files[0]) != before[0]
        if not changed and len(files) > 1:
            current = file_watch.signature(files[1])
            if current != child_signature:
                child_signature = current
                changed = status_hint(files[1]) != before[1]
        if changed:
            delay = earliest - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            return "changed"
        if host.installed_script(host.LOOP_SCRIPT) != host.LOOP_SCRIPT:
            return "replaced"
        remaining = stale_at - time.monotonic()
        if remaining <= 0:
            return "stale"
        watch.wait(min(host.RECONCILE_SECONDS, remaining))


def settle_stale_child(host, root: Path, observed: dict[str, Any]) -> None:
    """Best effort: a child whose worker died would otherwise stay `running` and stall the loop.

    exec's reconcile only acts on an expired heartbeat with no live process, so a healthy
    run is untouched; the next reconcile then sees the settled terminal state.
    """
    child = observed.get("currentChild")
    if not isinstance(child, dict) or child.get("status") in host.CHILD_TERMINAL or not child.get("agentId"):
        return
    try:
        host.AgentRuntime(root).reconcile_stale(str(child["agentId"]))
    except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Stale child check failed for {observed.get('loopId')}: {error}", file=sys.stderr)


def drive_loop(host, args):
    """Run the durable graph independently of Main and the chat panel."""
    root = host.runs.resolve_project_root(args.project_root)
    path, _ = host.read_state(root, args.work_agent, args.loop_id)
    with host.runs.file_lock(path.parent / ".driver.lock"):
        watch = host.open_watch()
        try:
            ended = _drive(host, args, root, path, watch)
        finally:
            if watch is not None:
                watch.close()
    if isinstance(ended, Path):
        return host.replace_driver(args, path, ended)
    return ended


def _drive(host, args, root: Path, path: Path, watch) -> dict[str, Any] | Path:
    """Reconcile until the loop stops (its public state) or a plugin update removed this copy (the replacement)."""
    next_stale_check = time.monotonic() + host.STALE_CHECK_SECONDS
    # Consecutive failures of one transient code since the last successful reconcile.
    streak_code, streak = None, 0
    while True:
        state = host.runs.safe_read_json(path)
        if state["status"] != "active":
            return host.public_state(state)
        replacement = host.installed_script(host.LOOP_SCRIPT)
        if replacement != host.LOOP_SCRIPT:
            # A plugin update removed this driver's copy; its lazily imported modules are gone too.
            break
        # Read before the reconcile, so a change written while it runs is still seen afterwards.
        child = state.get("currentChild")
        files = host.waited_files(path, child)
        before = host.wait_basis(files) if watch is not None else None
        reconciled_at = time.monotonic()
        try:
            result = host.reconcile_loop(args)
        except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            # Preserve the exact recovery point. Never retry an uncertain dispatch.
            with host.runs.file_lock(path.parent / ".loop.lock"):
                state = host.runs.safe_read_json(path)
                if state["status"] == "cancelled":
                    return host.public_state(state)
                code = getattr(error, "code", "driver_error")
                if state.get("lifecycleVersion") and host.retryable_error(error):
                    streak = streak + 1 if code == streak_code else 1
                    streak_code = code
                    attempts = (state.get("recovery") or {}).get("attempts", 0) + 1
                    delay = min(30, 2 ** min(attempts, 5))
                    state["recovery"] = {"code": code, "message": str(error), "attempts": attempts,
                                         "consecutiveAttempts": streak,
                                         "observedAt": host.now(), "backoffSeconds": delay,
                                         "nextAction": "Observe accepted dispatch identity, then reconcile the same durable graph",
                                         "pendingDispatchId": (state.get("pendingDispatch") or {}).get("dispatchId")}
                    state.update(status="active", controlPlaneError=None)
                    # Integration waits keep their own per-task budget (INTEGRATION_WAIT_ATTEMPTS).
                    if code not in host.INTEGRATION_WAIT_ERRORS and streak >= host.TRANSIENT_RETRY_LIMIT:
                        return host.stop_retrying(path, state, code, error, streak)
                    host.save_loop_state(path, state)
                else:
                    delay = None
            if delay is not None:
                time.sleep(delay)
                continue
            return host.stop_on_error(path, error)
        streak_code, streak = None, 0
        if result["status"] != "active":
            return result
        if watch is not None and host.waits_for_child(result, child):
            reason = host.await_change(watch, files, before, next_stale_check, reconciled_at + host.RECONCILE_SECONDS)
            if reason != "stale":
                continue  # A change is reconciled now; a replacement is handed over at the loop top.
        if time.monotonic() >= next_stale_check:
            next_stale_check = time.monotonic() + host.STALE_CHECK_SECONDS
            host.settle_stale_child(root, result)
            host.supervise(args, args.loop_id)
        if watch is None or not host.waits_for_child(result, child):
            time.sleep(host.RECONCILE_SECONDS)
    return replacement


def replace_driver(host, args, path: Path, script: Path) -> dict[str, Any]:
    """Continue the same loop from `script`, the installed copy that replaced this driver's removed one.

    The driver lock is already released. Replacing the process image keeps its PID, systemd unit and
    driver.log, and the new driver takes the lock and resumes from state.json. If that fails the loop stays
    active without a driver, which `heal` resumes.
    """
    print(f"{host.now()} Loop driver copy {host.LOOP_SCRIPT} was removed by a plugin update; continuing with {script}",
          file=sys.stderr, flush=True)
    sys.stdout.flush()
    os.execv(sys.executable, host.driver_command(args, args.loop_id, script))
    return host.status_loop(args)  # Reached only when os.execv is replaced, as in tests.


def stop_retrying(host, path: Path, state: dict[str, Any], code: str, error: Exception, streak: int) -> dict[str, Any]:
    """Stop a loop whose control plane kept failing the same way; the caller holds `.loop.lock`.

    The accepted child, pending dispatch and graph stay as they were, so this stop is driver-only:
    `heal` resumes it from the recorded run state like a driver that never started, and the screen
    shows the error instead of a task that looks running.
    """
    state.update(status="runtime-error", updatedAt=host.now(), controlPlaneError={
        "code": host.RETRY_EXHAUSTED_ERROR,
        "message": f"{code} repeated {streak} times in a row: {error}"})
    host.save_loop_state(path, state)
    print(f"{host.now()} Loop driver stopped after {streak} consecutive {code} failures: {error}", file=sys.stderr, flush=True)
    return host.public_state(state)


def stop_on_error(host, path: Path, error: Exception) -> dict[str, Any]:
    """Stop the loop at the exact recovery point of an error no retry can settle."""
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        if state["status"] == "cancelled":
            return host.public_state(state)
        state.update(status="runtime-error", controlPlaneError={"code": getattr(error, "code", "driver_error"), "message": str(error)})
        if state.get("workflow"):
            task = state["workflow"]["tasks"][state["workflow"]["index"]]
            role = (state.get("pendingDispatch") or state.get("currentChild") or {}).get("role", "work")
            if state.get("phase") != "integrating":
                task["verificationStatus" if role == "verification" else "workStatus"] = "blocked"
        host.save_loop_state(path, state)
    return host.public_state(state)


def driverless(host, state: dict[str, Any]) -> bool:
    """Whether the loop may still advance and only its driver can be missing: active, or stopped
    because no driver could start or its driver gave up retrying, while the accepted child and graph
    stayed intact."""
    if state.get("status") == "active":
        return True
    return (state.get("status") == "runtime-error"
            and (state.get("controlPlaneError") or {}).get("code") in host.DRIVER_ONLY_ERRORS)


def heal_loop(host, args):
    """Level-triggered recovery: advance a loop that has no live driver from its recorded run state.

    Any observer may repeat this. It does nothing while a driver holds the loop, and it resumes only
    a stop that lost the driver alone, so a real failure or a Human decision is never retried
    (observed 2026-10-28: Work completed while its loop stayed `work-running` with no driver).
    """
    root = host.runs.resolve_project_root(args.project_root)
    path, state = host.read_state(root, args.work_agent, args.loop_id)
    if host.settleable(state) and not host.driver_running(path):
        state = host.settle_ended_child(args, path)
    if host.driverless(state) and not host.driver_running(path):
        with host.runs.file_lock(path.parent / ".loop.lock"):
            state = host.runs.safe_read_json(path)
            if state["status"] == "runtime-error" and host.driverless(state):
                lost = state["controlPlaneError"]
                state["recovery"] = {"code": lost["code"], "message": lost.get("message"),
                                     "attempts": (state.get("recovery") or {}).get("attempts", 0) + 1, "observedAt": host.now(),
                                     "nextAction": "Advance the same durable graph from the recorded run state"}
                state.update(status="active", controlPlaneError=None, updatedAt=host.now())
                host.save_loop_state(path, state)
        if state["status"] == "active":
            try:
                result = host.reconcile_loop(args)
            except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                if not host.retryable_error(error):
                    host.stop_on_error(path, error)
            else:
                host.settle_stale_child(root, result)
                host.ensure_driver(args, result)
    return host.status_loop(args)


def settle_ended_child(host, args, path: Path) -> dict[str, Any]:
    """Show the real outcome of a stopped loop whose child run ended on its own (`failures.settleable`).

    Reads the child once per stop and records what it saw in `settled`; nothing else of the stop is rewritten.
    A cancelled run ends the loop as cancelled. A completed run makes the loop `active` again with the stop kept in
    `recovery`, so `heal` advances the same graph: a pending dispatch is checked against the accepted run again
    and the run's receipt is validated as usual, so a real mismatch or a bad receipt stops the loop again.
    Returns the loop state after the step.
    """
    root = host.runs.resolve_project_root(args.project_root)
    with host.runs.file_lock(path.parent / ".loop.lock"):
        state = host.runs.safe_read_json(path)
        key = host.settle_key(state)
        if key is None or not host.settleable(state):
            return state
        error = state["controlPlaneError"]
        current, pending = state.get("currentChild"), state.get("pendingDispatch")
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        try:
            if isinstance(current, dict) and current.get("runId"):
                child = runtime.status(current["agentId"], current["runId"])
            else:
                child = runtime.status_dispatch(pending["agentId"], pending["dispatchId"])
                current = {"agentId": pending["agentId"], "role": pending["role"], "runId": child.get("runId")}
        except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            child = None
        status = (child or {}).get("status")
        outcome = {host.run_status.CANCELLED: "cancelled", host.run_status.COMPLETED: "resumed"}.get(status, "unchanged")
        state["settled"] = {"key": key, "code": error.get("code"), "message": error.get("message"),
                            "phase": state.get("phase"), "childStatus": status, "outcome": outcome, "observedAt": host.now()}
        if outcome == "cancelled":
            host.end_cancelled_child(state, path, current, child)
            return state
        if outcome == "resumed":
            state["recovery"] = {"code": error.get("code"), "message": error.get("message"),
                                 "attempts": (state.get("recovery") or {}).get("attempts", 0) + 1, "observedAt": host.now(),
                                 "nextAction": "Advance the same durable graph from the ended child run"}
            state.update(status="active", controlPlaneError=None, updatedAt=host.now())
        host.save_loop_state(path, state)
        return state


def sweep_loop(host, args):
    """Periodic cleanup of an `active` loop whose current child already ended or lost its worker.

    The extension host runs this for every active loop every 2 minutes (extension STALE_LOOP_SWEEP_MS; Human decision 2026-11-15:
    "2분마다 자동 정리"), the same step as the manual `reconcile` that cleared stuck loops before. Unlike
    `heal` it does not wait for the driver to be gone: a driver that still holds `.driver.lock` but stopped
    advancing must not keep a finished task `running`, and `.loop.lock` serializes this step with it.
    A child that is still running with a live worker leaves the loop exactly as it is, and an uncertain
    dispatch is never retried. The result is the loop status plus `swept`.
    """
    root = host.runs.resolve_project_root(args.project_root)
    path, state = host.read_state(root, args.work_agent, args.loop_id)
    current = state.get("currentChild")
    swept = False
    if (state.get("status") == "active" and isinstance(current, dict) and current.get("agentId") and current.get("runId")
            and not isinstance(state.get("pendingDispatch"), dict)):
        runtime = host.AgentRuntime(root, state.get("parentStatePath"))
        child = runtime.status(current["agentId"], current["runId"])
        if child["status"] not in host.CHILD_TERMINAL:
            # exec settles only a run whose heartbeat expired with no live worker process.
            runtime.reconcile_stale(str(current["agentId"]))
            child = runtime.status(current["agentId"], current["runId"])
        if child["status"] in host.CHILD_TERMINAL:
            swept = True
            try:
                result = host.reconcile_loop(args)
            except (host.runs.ContractError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                if not host.retryable_error(error):
                    host.stop_on_error(path, error)
            else:
                host.ensure_driver(args, result)
    return {**host.status_loop(args), "swept": swept}


def driver_running(host, state_path: Path) -> bool:
    """A live driver holds `.driver.lock` for its whole run."""
    try:
        with host.runs.file_lock(state_path.parent / ".driver.lock", blocking=False):
            return False
    except host.runs.ContractError as error:
        if error.code == "lock_busy":
            return True
        raise


def ensure_driver(host, args, result) -> None:
    """Best effort: give an active loop a driver when none runs; never change the loop itself."""
    if result.get("status") != "active":
        return
    try:
        if not host.driver_running(Path(result["statePath"])):
            host.launch_driver(args, result)
    except (host.runs.ContractError, OSError) as error:
        # Without a driver the loop still advances through an explicit reconcile.
        print(f"Loop driver was not relaunched for {result.get('loopId')}: {error}", file=sys.stderr)


def driver_command(args, loop_id: str, script: Path) -> list[str]:
    arguments = [sys.executable, str(script), "drive", "--project-root", str(args.project_root),
                 "--work-agent", args.work_agent, "--loop-id", loop_id]
    for name in ("runtime_home", "project_id"):
        value = getattr(args, name, None)
        if value:
            arguments.extend(["--" + name.replace("_", "-"), str(value)])
    return arguments


def unit_alive(host, unit_name: str) -> bool:
    """Whether the user systemd unit `unit_name` is running or starting."""
    state = host.runs._systemd_command(("systemctl", "--user", "is-active", unit_name))
    return (state.stdout or "").strip() in {"active", "activating", "reloading"}


def launch_driver(host, args, result):
    arguments = host.driver_command(args, result["loopId"], host.installed_script(host.LOOP_SCRIPT))
    log_path = Path(result["statePath"]).parent / "driver.log"
    # A new process session still belongs to Main's systemd control group. When Main ends,
    # KillMode=control-group would kill it too, so Linux prefers its own user service. Without a
    # usable user manager a detached session is the fallback rather than no driver at all
    # (observed 2026-10-28: loops stopped at start); if it dies with Main, `heal` resumes the loop.
    if sys.platform == "linux" and host.runs.systemd_manager_usable():
        try:
            # systemd rereads EnvironmentFile on every restart, after this launcher has exited.
            environment_path = log_path.parent / host.DRIVER_ENVIRONMENT_FILE
            host.runs.atomic_write(environment_path, host.runs.process_containment.systemd_environment_content())
            unit_name = "agent-factory-loop-" + hashlib.sha256(result["loopId"].encode()).hexdigest()[:24] + ".service"
            launched = host.runs._systemd_command((
                "systemd-run", "--user", f"--unit={unit_name}",
                "--collect", "--service-type=exec",
                "--property=KillMode=control-group",
                "--property=Restart=on-failure", "--property=RestartSec=2s",
                f"--property=EnvironmentFile={environment_path}",
                f"--property=StandardOutput=append:{log_path}",
                f"--property=StandardError=append:{log_path}",
                f"--working-directory={args.project_root}", "--", *arguments,
            ))
            if launched.returncode != 0 and unit_alive(host, unit_name):
                # The unit name is per loop, so a live unit is this loop's driver, launched by a concurrent
                # `heal`/`sweep` (observed 2026-12-22: start then marked the loop driver_launch_failed and
                # the running driver left because the loop was no longer active).
                return "systemd-existing"
        except host.runs.ContractError as error:
            raise OSError(str(error)) from error
        if launched.returncode != 0:
            raise OSError("The loop driver service was not accepted: " + launched.stderr.strip())
        return "systemd"
    with open(log_path, "ab") as log:
        if sys.platform == "win32":
            # Leave Main's kill-on-close job so the driver outlives the Main run.
            from system import windows as windows_process
            for detach in (True, False):
                try:
                    subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
                                     creationflags=windows_process.creation_flags(detach=detach))
                    return "detached"
                except PermissionError:
                    if not detach:
                        raise
        subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)
    return "detached"
