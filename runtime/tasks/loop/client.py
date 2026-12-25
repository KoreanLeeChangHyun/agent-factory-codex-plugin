"""The exec client of the loop engine.

A loop reaches the runs layer only through exec.py's public CLI, in a child process (`AgentRuntime`), never by
calling runs functions in its own process. `installed_script` re-resolves that script after a plugin update
removed the copy a long-running driver started from.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def installed_script(script: Path) -> Path:
    """`script` while its plugin copy is intact; once a plugin update removed that copy, the same script in the
    newest copy installed beside it, or `script` itself when none is (the caller then fails as before).

    Codex and Claude Code keep each version in `<host>/plugins/cache/<marketplace>/agent-factory/<version>/`
    (extension plugin-locator.ts). Only that marketplace's folder is searched, so a running loop never moves to
    another channel's leftover copy; the newest is chosen like plugin-locator.ts does: latest exec.py
    modification time, then path. A development or Antigravity copy is updated in place and keeps its path.
    """
    if script.is_file() and (script.parent / "exec.py").is_file():
        return script
    parents = script.parents
    if len(parents) < 5 or parents[2].name != "agent-factory" or parents[4].name != "cache":
        return script
    relative = script.relative_to(parents[1])
    candidates = []
    try:
        for copy_root in parents[2].iterdir():
            entry = copy_root / "scripts" / "exec.py"
            if (copy_root != parents[1] and copy_root.is_dir() and not copy_root.is_symlink()
                    and entry.is_file() and (copy_root / relative).is_file()):
                candidates.append((entry.stat().st_mtime, str(copy_root), copy_root / relative))
    except OSError:
        return script
    return max(candidates)[2] if candidates else script


def log_child_failure(host, arguments: list[str], script: Path, returncode: Any, stderr: Any) -> None:
    """Leave why a child exec call failed in the caller's stderr, which is driver.log for a driver.

    Only the command name is named (flag values may carry request text); stderr is redacted whole, then
    its tail kept, so a cut never exposes part of a credential the redactor would have recognized.
    """
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    text = stderr.strip() if isinstance(stderr, str) else ""
    try:
        from runs.trace import redact
        text = redact(text)
    except ImportError:
        text = "[stderr withheld: redaction unavailable]" if text else ""
    if len(text) > host.CHILD_STDERR_LOG_CHARS:
        text = "..." + text[-host.CHILD_STDERR_LOG_CHARS:]
    command = arguments[0] if arguments else "?"
    print(f"{host.now()} Agent runtime `{command}` failed (exit {returncode}, {script}): " + (text or "[no stderr]"),
          file=sys.stderr, flush=True)


class AgentRuntime:
    """Call only the public managed-session interface.

    `host` is the loop host; `tasks.loop.host.populate` binds it in a subclass of this class.
    """
    host: Any = None

    def __init__(self, project_root: Path, parent_state_path: str | None = None) -> None:
        self.project_root = project_root
        self.runtime_binding = self.host.runs.runtime_paths.resolve(project_root, create=True)
        # The copy this process loaded; every call resolves it again with `installed_script`.
        self.script = Path(self.host.runs.SCRIPT_PATH).resolve()
        self.parent_state_path = parent_state_path

    def call(self, arguments: list[str], *, idempotent: bool = False) -> dict[str, Any]:
        """Run one exec command. Only side-effect-free reads retry a transient failure."""
        attempts = self.host.STATUS_READ_ATTEMPTS if idempotent else 1
        for attempt in range(1, attempts + 1):
            try:
                return self._call(arguments)
            except self.host.runs.ContractError as error:
                if error.code not in self.host.TRANSIENT_READ_ERRORS or attempt == attempts:
                    raise
            except (subprocess.TimeoutExpired, OSError):
                if attempt == attempts:
                    raise
            time.sleep(self.host.STATUS_READ_BACKOFF_SECONDS * 2 ** (attempt - 1))
        raise self.host.runs.ContractError("child_runtime_failure", "Agent runtime returned no response")

    def _call(self, arguments: list[str]) -> dict[str, Any]:
        environment = os.environ.copy()
        # The driver outlives its caller. Keep the announcement and child runs
        # bound to the Main run that accepted the immutable task list.
        if self.parent_state_path:
            environment[self.host.runs.execution_policy.PARENT_STATE_ENV] = self.parent_state_path
        else:
            environment.pop(self.host.runs.execution_policy.PARENT_STATE_ENV, None)
        # A plugin update may remove the copy this process started from (observed 2026-11-15).
        script = self.host.installed_script(self.script)
        try:
            process = subprocess.run(
                [sys.executable, str(script), *arguments, "--project-root", str(self.project_root), *self.host.runs.runtime_paths.arguments(self.project_root)],
                cwd=self.project_root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=environment,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            self.host.log_child_failure(arguments, script, "timeout", error.stderr)
            raise
        lines = [line for line in process.stdout.splitlines() if line.strip()]
        stderr = getattr(process, "stderr", None)
        try:
            response = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            response = None
        # Log a child that gave no usable answer, or failed with diagnostics; a clean error answer
        # (empty stderr) is already reported through its code.
        if not isinstance(response, dict) or (process.returncode != 0 and isinstance(stderr, str) and stderr.strip()):
            self.host.log_child_failure(arguments, script, process.returncode, stderr)
        if not lines:
            raise self.host.runs.ContractError("child_runtime_failure", "Agent runtime returned no response")
        if not isinstance(response, dict):
            raise self.host.runs.ContractError("child_runtime_failure", "Agent runtime response is invalid")
        if process.returncode != 0 or response.get("kind") == "error":
            detail = response.get("error") if isinstance(response.get("error"), dict) else {}
            raise self.host.runs.ContractError(
                str(detail.get("code", "child_runtime_failure")),
                str(detail.get("message", "Agent runtime command failed")),
            )
        return response

    def dispatch(
        self,
        *,
        operation: str,
        agent_id: str,
        role: str,
        request_file: Path,
        request_hash: str,
        dispatch_id: str,
        verified_work_run_id: str | None,
        execution: dict[str, Any],
        capability_binding_file: Path | None,
        human_approval_policy: str,
    ) -> dict[str, Any]:
        profile = execution.get("agentPermissions", {}).get(role)
        if profile:
            execution = {**execution, "executionPolicy": profile["policy"], "executionPolicyPath": profile["path"]}
            human_approval_policy = profile["humanApprovalPolicy"]
        arguments = [
            operation,
            "--agent", agent_id,
            "--request-file", str(request_file),
            "--receipt-request-hash", request_hash,
            "--dispatch-id", dispatch_id,
            "--human-approval-policy", human_approval_policy,
        ]
        if execution.get("taskListPath"):
            from tasks import binding as task_binding
            current_binding = task_binding.load(self.host.runs.safe_read_json, Path(execution["taskListPath"]), execution["taskBinding"]["taskId"], request_hash)
            if current_binding != execution["taskBinding"]:
                raise self.host.runs.ContractError("task_binding_invalid", "The loop task snapshot changed before dispatch")
            arguments.extend(["--task-list-file", execution["taskListPath"], "--task-id", execution["taskBinding"]["taskId"]])
        if execution.get("executionPolicyPath"):
            if self.host.runs.safe_read_json(Path(execution["executionPolicyPath"])) != execution["executionPolicy"]:
                raise self.host.runs.ContractError("execution_policy_mismatch", "Loop execution policy snapshot changed")
            arguments.extend(["--execution-policy-file", execution["executionPolicyPath"]])
        if execution.get("taskWorkspacePath"):
            arguments.extend(["--task-workspace-file", execution["taskWorkspacePath"]])
        if operation == "submit":
            arguments.extend([
                "--role", role,
                "--codex", str(execution["codex"]),
            ])
        for key, value in self.host.role_model_options(execution, role, operation).items():
            if key == "model":
                arguments.extend(["--model", str(value)])
            elif key == "provider":
                arguments.extend(["--provider", str(value)])
            elif key == "reasoningEffort":
                arguments.extend(["--reasoning-effort", str(value)])
            elif key == "fast":
                arguments.append("--fast" if value else "--no-fast")
        if role == "work" and execution.get("taskMode"):
            arguments.extend(["--task-mode", execution["taskMode"]])
        if role == "work" and execution.get("workProfile"):
            arguments.extend(["--work-profile", execution["workProfile"]])
        if role == "work":
            # A loop finishes under the response contract it captured at start; loops persisted
            # before the field keep the file contract (1) for every later Work run.
            arguments.extend(["--response-contract",
                              str(execution.get("responseContract", self.host.runs.receipt_contracts.FILE_RESPONSE_CONTRACT))])
        if verified_work_run_id is not None:
            arguments.extend(["--verified-work-run-id", verified_work_run_id])
        if capability_binding_file is not None:
            arguments.extend(["--capability-binding-file", str(capability_binding_file)])
        return self.call(arguments)

    def status(self, agent_id: str, run_id: str) -> dict[str, Any]:
        return self.call(["status", "--agent", agent_id, "--run-id", run_id], idempotent=True)["run"]

    def status_dispatch(self, agent_id: str, dispatch_id: str) -> dict[str, Any]:
        return self.call(["status", "--agent", agent_id, "--dispatch-id", dispatch_id], idempotent=True)["run"]

    def reconcile_stale(self, agent_id: str) -> list[dict[str, Any]]:
        """Let exec settle this Agent's runs whose worker heartbeat expired; live runs are untouched."""
        return self.call(["reconcile", "--agent", agent_id]).get("runs", [])
