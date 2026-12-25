"""Hook runs of every provider as one runtime item, `hook_run` (design-main-chat 30.1, 30.3).

Claude reports each run with `--include-hook-events` (`system` `hook_response`), Codex with `hook/completed`, and
Antigravity only through the error of a tool its PreToolUse hook denied. A run is shown in the chat when it blocked,
failed or printed something; quiet successes and Agent Factory's own hooks (team messages, role guards) are left out.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_OUTPUT = 8000
# The opening of the team-message delivery Agent Factory's own PostToolUse hook adds (hooks/team_inbox.py).
INTERNAL_MARK = "Agent Factory delivered team messages"
CODEX_EVENTS = {"preToolUse": "PreToolUse", "postToolUse": "PostToolUse", "permissionRequest": "PermissionRequest",
                "preCompact": "PreCompact", "postCompact": "PostCompact", "sessionStart": "SessionStart", "sessionEnd": "SessionEnd",
                "userPromptSubmit": "UserPromptSubmit", "subagentStart": "SubagentStart", "subagentStop": "SubagentStop",
                "stop": "Stop", "interrupt": "Interrupt", "preModelRequest": "PreModelRequest", "postModelRequest": "PostModelRequest"}
AGY_DENIED = re.compile(r"denied by pre-tool hook:?\s*(.*)$", re.S)


def _item(identity: str, event: str, outcome: str, output: str = "", **extra: Any) -> dict[str, Any]:
    return {"type": "item.completed", "item": {"id": "hook-" + identity, "type": "hook_run", "event": event, "outcome": outcome,
                                               **({"output": output[:MAX_OUTPUT]} if output.strip() else {}),
                                               **{key: value for key, value in extra.items() if value not in (None, "")}}}


def _internal(text: str) -> bool:
    try:
        value = json.loads(text)
    except ValueError:
        return False
    context = ((value or {}).get("hookSpecificOutput") or {}).get("additionalContext") if isinstance(value, dict) else None
    return isinstance(context, str) and context.startswith(INTERNAL_MARK)


def claude(event: dict[str, Any]) -> dict[str, Any] | None:
    """A Claude `hook_response` system event, or None when it is quiet or Agent Factory's own."""
    if event.get("type") != "system" or event.get("subtype") != "hook_response":
        return None
    stdout, stderr = str(event.get("stdout") or ""), str(event.get("stderr") or "")
    if _internal(stdout):
        return None
    code = event.get("exit_code")
    outcome = str(event.get("outcome") or "")
    blocked = code == 2 or '"decision": "block"' in stdout or '"decision":"block"' in stdout or '"permissionDecision": "deny"' in stdout
    state = "blocked" if blocked else "failed" if outcome in ("error", "cancelled") or (isinstance(code, int) and code != 0) else "success"
    output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if state == "success" and not output:
        return None
    return _item(str(event.get("hook_id") or event.get("uuid") or ""), str(event.get("hook_event") or event.get("hook_name") or "Hook"),
                 state, output, name=str(event.get("hook_name") or ""), exitCode=code if isinstance(code, int) else None)


def codex(params: dict[str, Any]) -> dict[str, Any] | None:
    """A Codex `hook/completed` run summary, or None when it is quiet or Agent Factory's own session-flag guard."""
    run = params.get("run") if isinstance(params, dict) else None
    if not isinstance(run, dict) or run.get("source") == "sessionFlags":
        return None
    status = str(run.get("status") or "")
    entries = [entry for entry in run.get("entries") or [] if isinstance(entry, dict) and entry.get("text")]
    output = "\n".join(str(entry["text"]) for entry in entries)
    state = {"blocked": "blocked", "failed": "failed", "stopped": "stopped"}.get(status, "success")
    if any(entry.get("kind") == "error" for entry in entries) and state == "success":
        state = "failed"
    if state == "success" and not output:
        return None
    return _item(str(run.get("id") or ""), CODEX_EVENTS.get(str(run.get("eventName")), str(run.get("eventName") or "Hook")), state, output,
                 name=str(run.get("statusMessage") or ""), durationMs=run.get("durationMs") if isinstance(run.get("durationMs"), int) else None)


def antigravity(step: dict[str, Any]) -> dict[str, Any] | None:
    """A tool step agy failed because a PreToolUse hook denied it: the only hook run agy reports."""
    info = step.get("tool_info") if isinstance(step, dict) else None
    error = (info or {}).get("error") if isinstance(info, dict) else None
    message = str((error or {}).get("message") or "") if isinstance(error, dict) else ""
    match = AGY_DENIED.search(message)
    if not match:
        return None
    identity = f"{step.get('conversation_id', '')}-{step.get('step_index', '')}"
    return _item(identity, "PreToolUse", "blocked", match.group(1).strip(), name=str(info.get("name") or ""))
