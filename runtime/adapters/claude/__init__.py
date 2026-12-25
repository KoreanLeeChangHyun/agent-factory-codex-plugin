"""Claude provider lifecycle and capability boundary."""
from execution import policy as execution_policy
from storage.errors import ContractError
from .capabilities import inspect_capabilities, MODELS, EFFORTS, TASK_MODES
from .policy import validate, POLICY_FOR_MODE
from .preflight import check
from .transport import build_command, cli_command, Events

def executable(args, session=None):
    return (session or {}).get("claude", getattr(args, "claude", "claude"))


def session_fields(executable, capabilities=None):
    # Older CLIs reject --thinking-display; record support so the launch adds it only when accepted.
    submit = (capabilities or {}).get("submit") or {}
    return {"provider": "claude", "claude": executable, "backend": "claude-print", "thinkingDisplay": bool(submit.get("thinkingDisplay")),
            "hookEvents": bool(submit.get("hookEvents"))}


def validate_execution(session, goal_action=None):
    validate({**session, "goalAction": goal_action})


def discover_policy(args, working_root, *, sandbox=None, approval=None):
    """CLI default: read Claude's configured permissions.defaultMode (later settings files win)."""
    import json
    from pathlib import Path
    mode = None
    import os
    config = Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude"
    for path in (config / "settings.json", Path(working_root) / ".claude" / "settings.json",
                 Path(working_root) / ".claude" / "settings.local.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8")).get("permissions", {}).get("defaultMode")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, str):
            mode = value
    # Unknown or absent modes fall back to read-only rather than widening access.
    sandbox = sandbox or POLICY_FOR_MODE.get(mode, "read-only")
    raw = {"type": sandbox}
    if sandbox == "workspace-write":
        raw["writable_roots"] = [str(working_root)]
    return execution_policy.normalize({"schemaVersion": 1, "sandboxPolicy": raw, "approvalPolicy": approval or "never"})


def prepare(session, state, request):
    from execution.conversation import checkpoints
    from execution.goals import prepare_command_goal
    # Claude Code's own checkpoints miss shell-command changes, so every run gets a snapshot too (F14).
    checkpoints.capture(state, session)
    validate({**session, **state.get("executionOptions", {}), "goalAction": state.get("goalAction")})
    prepare_command_goal(session, state, request, backend="claude-print")


def uses_prompt_parts(session):
    return True


def final_output_schema(session, goal_action=None):
    """`--json-schema` constrains the final result of every print turn, Goal included."""
    return True


def fatal_error_events(session):
    return True


def before_stop(state_path, state, *, cancel=False):
    from .control import before_stop as stop
    stop(state_path, state, cancel=cancel)


def goal_command(runtime, args, root, session):
    from .control import goal_command as command
    return command(runtime, args, root, session)


def persisted_fields(session):
    return {key: session[key] for key in ("provider", "backend", "claude", "codex") if key in session}


# How this provider compacts a conversation (design-main-chat 28.1); exec.py capabilities reports it.
COMPACTION = {"mode": "in-place", "instructions": True, "summary": True, "auto": True, "window": True}


def compact_conversation(session, instructions=None):
    """Compact the session's conversation in place with Claude Code's `/compact [instructions]`."""
    from .control import compact_conversation as compact
    return compact(session, instructions)
