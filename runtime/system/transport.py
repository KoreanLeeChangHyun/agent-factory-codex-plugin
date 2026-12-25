"""Run response schema and terminal result, Codex command wiring, stream bounds, and attempt teardown.

Prompt construction (`build_prompt_parts`, `build_prompt`, `completion_checks`, `receipt_constants`) moved up to
`execution/prompts.py` (refactoring unit 30); those names stay importable from here through `__getattr__`.
"""

from __future__ import annotations

import os
import queue
import stat
from pathlib import Path
from typing import Any, IO

from system import sandbox as sandbox_diagnostics
from system.containment import (  # noqa: F401 - re-exported; scripts/exec.py imports these names from here
    process_group_exists,
    terminate_attempt_group,
    terminate_verified_group,
)
from storage.errors import ContractError
from contracts.receipts import (
    RECEIPT_JUDGMENT_FIELDS, STRUCTURED_RESPONSE_CONTRACT, receipt_judgment_schema, response_contract,
)
from storage.files import reject_symlink, safe_read_bytes, safe_read_json, atomic_write

HUMAN_APPROVAL_POLICIES = ("required", "bypass")
MAX_REQUEST_BYTES = None
# Keep unusually large requests on the existing file-based path.
MAX_INLINE_REQUEST_BYTES = 64 * 1024
MAX_EVENT_BYTES = None
MAX_EVENTS_BYTES = None
MAX_STDERR_BYTES = None
PLUGIN_ROOT = Path(__file__).resolve().parents[2]
EXEC_SCRIPT = PLUGIN_ROOT / "scripts" / "exec.py"
# Moved to execution/prompts.py (refactoring unit 30); `system.transport.<name>` still resolves them.
PROMPT_NAMES = ("PromptParts", "inline_request", "receipt_constants", "completion_checks", "build_prompt_parts", "build_prompt")


def __getattr__(name: str) -> Any:
    if name in PROMPT_NAMES:
        import execution.prompts
        return getattr(execution.prompts, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

class AttemptFailure(Exception):
    def __init__(
        self, code: str, message: str, started: bool, launched: bool = False
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.started = started
        self.launched = launched


WORK_OUTCOME_FIELDS = ("changedPaths", "checks")
WORK_OUTCOME_CHECKS = ("passed", "failed", "not-run")


def work_outcome_schema() -> dict[str, Any]:
    """What a Main run did itself: the files it changed and its own checks (never a Verification pass)."""
    return {
        "changedPaths": {
            "type": "array", "items": {"type": "string", "minLength": 1},
            "description": "Project-root-relative paths this run changed itself; empty when it only answered.",
        },
        "checks": {
            "type": "string", "enum": list(WORK_OUTCOME_CHECKS),
            "description": "Result of the checks (tests, lint) this run ran itself; not-run when none ran.",
        },
    }


def response_schema_document(result_path: str, *, inline: bool = True, decision_metadata: bool = True,
                             receipt: bool = False, decision_scope: bool = True,
                             work_outcome: bool = False) -> dict[str, Any]:
    properties = {
        "status": {"type": "string", "enum": ["completed", "needs-human-decision", "failed"]},
        # The runtime binds and validates the path. Keep run-specific values out
        # of the model's otherwise stable output schema.
        "resultPath": {"type": "string"},
    }
    if inline:
        properties["resultText"] = {"type": "string", "minLength": 1}
    if inline and decision_metadata:
        properties["decisionKind"] = {"type": ["string", "null"], "enum": ["approval", "clarification", None]}
        if decision_scope:
            properties["decisionScope"] = {"type": ["string", "null"], "enum": ["task-execution", "scope-expansion", "external-prerequisite", None]}
    if inline and work_outcome and not receipt:
        # A Main run reports its own changes and checks; a Work run reports them in its receipt.
        properties.update(work_outcome_schema())
    if receipt:
        # Response contract 2: a Work run returns its receipt judgment here (flat, always required
        # because Codex requires every property); the runtime reads it only on `completed`.
        properties.update(receipt_judgment_schema())
    # Codex requires every property, including nullable metadata, in required.
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
            "properties": properties, "required": list(properties), "additionalProperties": False}


def inline_result(state: dict[str, Any]) -> bool:
    """Persisted schemas choose the protocol; never reinterpret historical runs."""
    schema = safe_read_json(Path(state["responseSchemaPath"]))
    properties = schema.get("properties", {})
    if isinstance(properties, dict) and properties.get("resultPath") == {"type": "string", "const": state["resultPath"]}:
        # Normalize only this run's exact historical binding, in memory. A
        # captured schema bound to another run must still be rejected.
        properties["resultPath"] = {"type": "string"}
    if structured_receipt(state):
        # Later runtimes may reword field descriptions; the captured field set selects the protocol.
        properties = schema.get("properties", {})
        expected = set(response_schema_document(state["resultPath"], receipt=True)["properties"])
        if (isinstance(properties, dict) and set(properties) in (expected, expected - {"decisionScope"})
                and isinstance(properties.get("resultPath"), dict)
                and (properties["resultPath"] == {"type": "string"}
                     or properties["resultPath"].get("const") == state["resultPath"])):
            return True
        raise ContractError("result_schema_invalid", "Managed response schema is unsupported or mismatched")
    # Accept existing sessions whose schema captured the former answer ceiling.
    text_schema = schema.get("properties", {}).get("resultText")
    if isinstance(text_schema, dict) and text_schema.get("maxLength") == 64 * 1024:
        text_schema.pop("maxLength")
    if schema == response_schema_document(state["resultPath"], work_outcome=True):
        return True
    for inline in (True, False):
        if any(schema == response_schema_document(state["resultPath"], inline=inline, decision_metadata=metadata, decision_scope=scope)
               for metadata in (True, False) for scope in (True, False)):
            return inline
    # Recognize persisted runs from before nullable decision metadata was required.
    historical = response_schema_document(state["resultPath"], decision_scope=False)
    historical["required"].remove("decisionKind")
    if schema == historical:
        return True
    raise ContractError("result_schema_invalid", "Managed response schema is unsupported or mismatched")


def work_outcome_result(state: dict[str, Any]) -> bool:
    """True when this run's captured schema asks for its own changes and checks (Main inline results)."""
    if structured_receipt(state):
        return False
    properties = safe_read_json(Path(state["responseSchemaPath"])).get("properties", {})
    return isinstance(properties, dict) and set(WORK_OUTCOME_FIELDS) <= set(properties)


def work_outcome(terminal: dict[str, Any]) -> dict[str, Any] | None:
    """The reported changes and checks as received, or None when the result carries neither."""
    outcome = {key: terminal[key] for key in WORK_OUTCOME_FIELDS if key in terminal}
    return outcome or None


def structured_receipt(state: dict[str, Any]) -> bool:
    """True when this run returns its Work receipt in the final output (response contract 2)."""
    return response_contract(state) == STRUCTURED_RESPONSE_CONTRACT


def validate_terminal_result(terminal: Any, state: dict[str, Any]) -> bytes | None:
    inline = inline_result(state)
    expected = {"status", "resultPath", "resultText"} if inline else {"status", "resultPath"}
    allowed = expected | ({"decisionKind", "decisionScope"} if inline else set())
    if structured_receipt(state):
        # Receipt fields are judged only for `completed`, by the receipt rules after the answer is saved.
        allowed |= set(RECEIPT_JUDGMENT_FIELDS)
    reports_outcome = inline and work_outcome_result(state)
    if reports_outcome:
        allowed |= set(WORK_OUTCOME_FIELDS)
    if (not isinstance(terminal, dict) or not expected <= set(terminal) or not set(terminal) <= allowed
            or not isinstance(terminal.get("status"), str)
            or terminal.get("status") not in {"completed", "needs-human-decision", "failed"}
            or not isinstance(terminal.get("resultPath"), str)
            or (not inline and terminal["resultPath"] != state["resultPath"])):
        raise ContractError("result_invalid", "The Agent returned an invalid terminal result")
    if terminal["resultPath"] != state["resultPath"]:
        # An inline answer only echoes the bound path; the runtime writes it to state["resultPath"] either way.
        # Models misquote it (working-directory, placeholder or edited-file paths), which must not discard the answer.
        # A file-protocol result keeps the exact check above because the Agent wrote that file itself.
        terminal["resultPath"] = state["resultPath"]
    if reports_outcome:
        # Runtime-synthesized results (plan stops, provider repairs) may omit them; returned values must be valid.
        paths = terminal.get("changedPaths", [])
        if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
            raise ContractError("result_invalid", "changedPaths must be a list of nonempty project-relative paths")
        if terminal.get("checks", "not-run") not in WORK_OUTCOME_CHECKS:
            raise ContractError("result_invalid", "checks must be passed, failed or not-run")
    decision = terminal.get("decisionKind")
    if terminal.get("decisionScope") not in (None, "task-execution", "scope-expansion", "external-prerequisite"):
        raise ContractError("result_invalid", "Decision scope must identify the task, expanded scope or external prerequisite")
    if decision not in (None, "approval", "clarification"):
        raise ContractError("result_invalid", "Decision kind must be approval, clarification or null")
    if decision is not None and terminal["status"] != "needs-human-decision":
        # The flat schema cannot tie decisionKind to status, and models do fill it on
        # completed or failed results; it carries no meaning there, so drop it.
        terminal["decisionKind"] = None
        terminal["decisionScope"] = None
    if not inline:
        return None
    text = terminal["resultText"]
    if not isinstance(text, str) or not text.strip():
        raise ContractError("result_invalid", "Terminal resultText must be nonempty UTF-8 text")
    try:
        content = text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ContractError("result_invalid", "Terminal resultText must be valid UTF-8") from error
    return content


def publish_terminal_result(terminal: Any, state: dict[str, Any]) -> None:
    content = validate_terminal_result(terminal, state)
    if content is not None:
        path = Path(state["resultPath"])
        reject_symlink(path)
        if path.exists() and not stat.S_ISREG(path.lstat().st_mode):
            raise ContractError("result_file_invalid", "Managed result path is not a regular file")
        atomic_write(path, content)


def stderr_reports_sandbox_unavailable(path: Path) -> bool:
    try:
        stderr = safe_read_bytes(path, MAX_EVENT_BYTES).decode("utf-8")
    except (ContractError, UnicodeDecodeError):
        return False
    return sandbox_diagnostics.sandbox_failure(stderr) is not None


def process_exit_failure(return_code: int, stderr_path: Path, started: bool, backend: str = "codex") -> AttemptFailure:
    if stderr_reports_sandbox_unavailable(stderr_path):
        return AttemptFailure("sandbox_unavailable", sandbox_diagnostics.sandbox_failure("fs sandbox helper failed"), started, True)
    return AttemptFailure("codex_failed", f"{backend} exited with {return_code}", started, True)


def missing_result_failure(stderr_path: Path, publication_failed: bool = False) -> AttemptFailure:
    if stderr_reports_sandbox_unavailable(stderr_path):
        return AttemptFailure(
            "sandbox_unavailable",
            sandbox_diagnostics.sandbox_failure("fs sandbox helper failed"),
            True,
        )
    if publication_failed:
        return AttemptFailure(
            "result_file_write_failed",
            "Codex reported a failed write to the managed result file; no result was published. "
            "Inspect the failed file-change event, tool output and host sandbox diagnostics "
            "(exec.py doctor --probe). A failed write alone does not identify the host policy cause.",
            True,
        )
    return AttemptFailure(
        "result_file_missing",
        "Agent did not publish its result file",
        True,
    )


def result_publication_failure(event: dict[str, Any], result_path: str) -> bool | None:
    """Read only structured completion evidence for the exact managed result path."""
    if event.get("type") != "item.completed":
        return None
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "file_change":
        return None
    changes = item.get("changes")
    if not isinstance(changes, list) or not any(
        isinstance(change, dict) and change.get("path") == result_path for change in changes
    ):
        return None
    if item.get("status") == "failed":
        return True
    if item.get("status") == "completed":
        return False
    return None


def append_bounded(path: Path, content: bytes, limit: int | None) -> bool:
    reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ContractError("runtime_path_unsafe", "runtime log is not a regular file")
        if limit is not None and (info.st_size > limit or len(content) > limit - info.st_size):
            return False
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short runtime log write")
            view = view[written:]
        os.fsync(descriptor)
        return True
    finally:
        os.close(descriptor)


class EventLogWriter:
    """Reuse one descriptor per attempt while keeping per-event fsync durability."""
    def __init__(self, path):
        self.path, self.descriptor = path, None

    def append(self, line, durable=True):
        """Append one event; ``durable=False`` skips fsync for ephemeral previews (the next durable event flushes them)."""
        reject_symlink(self.path)
        if self.descriptor is None:
            self.descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        info = os.fstat(self.descriptor)
        current = self.path.stat()
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise ContractError("runtime_path_unsafe", "runtime event log was replaced")
        content = line.encode()
        if MAX_EVENTS_BYTES is not None and (info.st_size > MAX_EVENTS_BYTES or len(content) > MAX_EVENTS_BYTES - info.st_size):
            return False
        view = memoryview(content)
        while view:
            written = os.write(self.descriptor, view)
            if written <= 0:
                raise OSError("short runtime event write")
            view = view[written:]
        if durable:
            os.fsync(self.descriptor)
        return True

    def close(self):
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


def append_event(path: Path, line: str) -> bool:
    return append_bounded(path, line.encode(), MAX_EVENTS_BYTES)


def _queue_output(output, value, stopped=None):
    while stopped is None or not stopped.is_set():
        try:
            output.put(value, timeout=0.1)
            return True
        except queue.Full:
            continue
    return False


def read_process_lines(stream: IO[str], output: queue.Queue[tuple[str, str | None]], stopped=None) -> None:
    try:
        while stopped is None or not stopped.is_set():
            line = stream.readline()
            if not line:
                break
            if MAX_EVENT_BYTES is not None and len(line.encode()) > MAX_EVENT_BYTES:
                _queue_output(output, ("error", None), stopped)
                return
            if not _queue_output(output, ("line", line), stopped):
                return
    except (OSError, UnicodeError):
        _queue_output(output, ("error", None), stopped)
    finally:
        _queue_output(output, ("stdout_eof", None), stopped)


def stream_stderr(
    stream: IO[str], path: Path, output: queue.Queue[tuple[str, str | None]], stopped=None
) -> None:
    from runs.trace import StreamRedactor
    redactor = StreamRedactor()
    try:
        while True:
            chunk = stream.read(8192)
            sanitized = redactor.feed(chunk, final=not chunk)
            if sanitized and not append_bounded(path, sanitized.encode(), MAX_STDERR_BYTES):
                _queue_output(output, ("stderr_overflow", None), stopped)
                return
            if not chunk:
                return
    except (ContractError, OSError, UnicodeError):
        _queue_output(output, ("stderr_error", None), stopped)
    finally:
        _queue_output(output, ("stderr_eof", None), stopped)


def build_codex_command(session, state, session_id, *, prompt_parts=False):
    """Compatibility delegate; new orchestration uses the provider adapter."""
    from adapters.codex.command import build_codex_command as build
    return build(session, state, session_id, prompt_parts=prompt_parts)
