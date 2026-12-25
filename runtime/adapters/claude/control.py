"""Claude stop, Goal and conversation-compaction controls.

Claude's `/goal <condition>` registers a Stop hook that keeps the session working until the
condition holds; it persists in the session transcript across `--resume`. The shared
command-Goal state lives in execution.goals.

Compaction (Human request 2026-11-16, message cc65f550): Claude Code runs its `/compact` command in print mode when
it arrives as a stream-json user message on a resumed session, as `/goal` does (observed with Claude Code 2.1.325,
2026-11-16). The session keeps its ID; the stream reports `compact_boundary` with `compact_metadata.pre_tokens`/
`post_tokens` and a status event whose `compact_result` is "success" when it worked. No model turn follows, so no
tools run. It lives here, not in its own module, so every provider keeps the common adapter layout.
"""
import json
import os
import re
import subprocess
import uuid

from adapters.claude.capabilities import MODELS
from execution.providers import permissions
from execution.goals import (  # noqa: F401 - Claude's Goal surface
    BOUNDED_OBJECTIVE, GOAL_ROLES, MAX_OBJECTIVE_CHARACTERS, PAUSED,
    goal_command, goal_commands, goal_objective, goal_record, publish_goal,
)


def before_stop(state_path, state, *, cancel=False):
    # Nothing to negotiate: containment sends SIGTERM to the whole process group (Claude and its
    # tools included) and waits PROCESS_TERM_TIMEOUT before SIGKILL, so Claude can close its session.
    pass


class CompactionError(RuntimeError):
    pass


def compaction_command(session):
    value = [session["claude"], "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--resume", session["sessionId"]]
    if session.get("model"):
        value += ["--model", MODELS.get(session["model"], session["model"])]
    return value


def compaction_environment():
    # The host's Codex thread and Claude Code nesting markers must not describe this child, as for a run.
    from hooks import orchestrator_guard
    value = {key: item for key, item in os.environ.items()
             if key not in ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    value.pop(orchestrator_guard.ENV, None)
    return value


def read_compaction(lines, session_id):
    """Interpret the stream of one `/compact` call; raises CompactionError unless Claude reported success."""
    boundary = result = summary = None
    outcome = error = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("session_id") not in (None, session_id):
            raise CompactionError("Claude resumed a different session")
        if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
            boundary = event.get("compact_metadata") or {}
        elif event.get("type") == "user" and boundary is not None and summary is None \
                and isinstance((event.get("message") or {}).get("content"), str) and not event.get("isReplay"):
            # The compacted conversation's first message is Claude's summary (observed 2026-12-21).
            summary = summary_text(event["message"]["content"])
        elif event.get("type") == "system" and event.get("subtype") == "status" and "compact_result" in event:
            outcome = event.get("compact_result")
            error = event.get("compact_error") or event.get("error") or error
        elif event.get("type") == "result":
            result = event
    if result is not None and result.get("is_error"):
        raise CompactionError(str(result.get("result") or (result.get("errors") or ["Claude reported an error"])[0]))
    if outcome not in (None, "success") or (outcome is None and boundary is None):
        raise CompactionError(str(error or f"Claude did not compact the conversation (result {outcome!r})"))
    def tokens(name):
        value = (boundary or {}).get(name)
        return value if type(value) is int and value >= 0 else None
    return {"before": tokens("pre_tokens"), "after": tokens("post_tokens"), "summary": summary}


def summary_text(content):
    """The summary part of Claude's compaction message, without its preamble and system reminders."""
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", content, flags=re.S)
    marker = text.find("Summary:")
    text = text[marker + len("Summary:"):] if marker >= 0 else text
    # Claude Code ends the message with its own resume instructions (transcript path, "Continue the conversation ...").
    for tail in ("If you need specific details from before compaction", "Continue the conversation from where it left off"):
        end = text.find(tail)
        text = text[:end] if end >= 0 else text
    return text.strip() or None


def compact_conversation(session, instructions=None):
    """Send `/compact [instructions]` to the session and wait for Claude's own result (design-main-chat 28.3)."""
    session_id = session["sessionId"]
    command = "/compact" + (" " + " ".join(instructions.split()) if instructions else "")
    message = {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": command}}
    process = subprocess.Popen(compaction_command(session), cwd=session.get("workingDirectory", session["projectRoot"]),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding="utf-8", env=compaction_environment())
    stdout, stderr = process.communicate(json.dumps(message, ensure_ascii=False) + "\n")
    try:
        counts = read_compaction(stdout.splitlines(), session_id)
    except CompactionError as failure:
        if process.returncode:
            raise CompactionError(f"{failure} (exit {process.returncode}: {stderr.strip()[-400:]})") from None
        raise
    if process.returncode:
        raise CompactionError(f"Claude exited with {process.returncode}: {stderr.strip()[-400:]}")
    return {"sessionId": session_id,
            "before": {"usedTokens": counts["before"]} if counts["before"] is not None else None,
            "after": {"usedTokens": counts["after"]} if counts["after"] is not None else None,
            "summary": counts["summary"]}


# Permission approvals ----------------------------------------------------------------------------------------
# Claude Code permission modes with per-tool approval through the stdio permission prompt (design-main-chat 26.3).
#
# `--permission-prompt-tool stdio` makes Claude Code send each permission request as a stdout `control_request`
# (`subtype: can_use_tool`); the host answers with a stdin `control_response`. stdin therefore stays open until the
# result. Shapes were recorded from Claude Code 2.1.335 on 2026-12-20: allow carries `updatedInput` and optionally
# `updatedPermissions` (a suggestion with `destination: session`), deny carries `message` and the run continues.
# `ExitPlanMode` arrives the same way with `input.plan`; approving it with a `setMode` update continues the same run in
# that mode.

# The Human, not the model, chooses plan mode. AskUserQuestion arrives as a `can_use_tool` request too (with
# `requires_user_interaction`, even in bypassPermissions; Claude Code 2.1.335, 2026-12-20) and is answered from the chat's
# question card with `updatedInput.answers` keyed by question text (design-main-chat 29.1.1).
DISALLOWED = ("EnterPlanMode",)
QUESTION_TOOL = "AskUserQuestion"
# Claude Code offers its task list tools by default only on older models; runs opt in (transport TODO_TOOLS_ENVIRONMENT)
# and an interactive launch also names them in --allowedTools, the documented opt-in, so the chat's task list never waits
# on an approval card (tools-reference "Task tool availability", 2026-12-20).
TASK_TOOLS = ("TaskCreate", "TaskGet", "TaskUpdate", "TaskList")
PREVIEW = 4000


def mode_for(state, phase):
    """The chat's permission mode for this launch, or None for the former non-interactive launch."""
    options = state.get("executionOptions", {})
    if phase is not None or options.get("taskMode") == "orchestrate":
        return None  # Agent Factory plan/execute phases and the delegation route keep their own permissions.
    return permissions.mode_of(options)


PLAN_GUIDANCE = (
    "\n\nPermission mode: plan. Investigate read-only. When the plan is ready, call the ExitPlanMode tool with the plan; "
    "the Human reviews it in the chat. If it is approved, continue implementing in this same run; if the Human asks to keep "
    "planning, revise the plan and call ExitPlanMode again. Never end the run as needs-human-decision to ask for plan approval.\n")
def guidance(mode):
    """The fixed instructions of an interactive permission mode (design-main-chat 26.3)."""
    if not mode:
        return ""
    return (PLAN_GUIDANCE if mode == "plan" else permissions.tool_guidance(mode)) + permissions.question_guidance(QUESTION_TOOL)


def arguments(mode, rules, allowed):
    """Launch arguments of an interactive permission mode; `allowed` are the tools the run always needs."""
    remembered = [rule["claudeRule"] for rule in rules if isinstance(rule.get("claudeRule"), str)]
    command = ["--permission-mode", mode, "--permission-prompt-tool", "stdio",
               "--allowedTools", ",".join([*allowed, *TASK_TOOLS, *remembered])]
    return command


def disallow(command):
    """Add the tools an interactive launch turns off to its one --disallowedTools list."""
    if "--disallowedTools" in command:
        index = command.index("--disallowedTools") + 1
        command[index] = ",".join([command[index], *DISALLOWED])
    else:
        command += ["--disallowedTools", ",".join(DISALLOWED)]
    return command


def describe(request):
    """The display fields of one `can_use_tool` request."""
    tool = request.get("tool_name") or ""
    payload = request.get("input") if isinstance(request.get("input"), dict) else {}
    fields = {"tool": tool, "category": permissions.category(tool, payload),
              "title": request.get("description") or request.get("display_name") or tool}
    if isinstance(payload.get("command"), str):
        fields["command"] = payload["command"]
    for key in ("file_path", "notebook_path", "path"):
        if isinstance(payload.get(key), str):
            fields["path"] = payload[key]
            break
    if isinstance(payload.get("url"), str):
        fields["url"] = payload["url"]
    if tool == "Edit" and isinstance(payload.get("old_string"), str):
        fields["diff"] = "\n".join([*("- " + line for line in payload["old_string"].splitlines()),
                                    *("+ " + line for line in str(payload.get("new_string", "")).splitlines())])[:PREVIEW]
    elif isinstance(payload.get("content"), str):
        fields["diff"] = "\n".join("+ " + line for line in payload["content"].splitlines())[:PREVIEW]
    elif fields["category"] == "tool" and payload:
        fields["detail"] = permissions.describe_json(payload, PREVIEW)
    if tool == "ExitPlanMode":
        fields = {"tool": tool, "category": "plan", "title": "Plan", "plan": str(payload.get("plan", ""))}
    return fields


def session_rules(request, fields):
    """Claude's own session rules for 'always allow' (its suggestions), and how they are remembered."""
    suggestions = [dict(item, destination="session") for item in request.get("permission_suggestions") or []
                   if isinstance(item, dict)]
    if not suggestions:
        suggestions = [{"type": "addRules", "rules": [{"toolName": fields["tool"]}], "behavior": "allow", "destination": "session"}]
    remembered = []
    for item in suggestions:
        for rule in item.get("rules", []) if item.get("type") == "addRules" else []:
            content = rule.get("ruleContent")
            remembered.append({"provider": "claude", "category": fields["category"], "tool": rule.get("toolName"),
                               "command": content, "claudeRule": f"{rule.get('toolName')}({content})" if content else rule.get("toolName")})
    return suggestions, remembered


class Approvals:
    """Answer one Claude process's permission requests through the Human's approval cards."""

    def __init__(self, broker):
        self.broker = broker

    def handle(self, event, stdin):
        """True when the event was a permission exchange this host answered (never shown as output)."""
        if event.get("type") == "system" and event.get("subtype") == "status":
            mode = permissions.normalize_mode(event.get("permissionMode"))
            if mode:
                self.broker.set_mode(mode)
            return False
        if event.get("type") != "control_request":
            return False
        request = event.get("request") or {}
        if request.get("subtype") != "can_use_tool":
            response = {"subtype": "error", "request_id": event.get("request_id"), "error": "Unsupported control request"}
        else:
            response = {"subtype": "success", "request_id": event.get("request_id"), "response": self.answer(request)}
        stdin.write(json.dumps({"type": "control_response", "response": response}, ensure_ascii=False) + "\n")
        stdin.flush()
        return True

    def question(self, request):
        """The answer of an AskUserQuestion request: the Human's answers keyed by question text, or a refusal."""
        original = request.get("input") if isinstance(request.get("input"), dict) else {}
        asked = [question for question in original.get("questions") or [] if isinstance(question, dict)]
        decision = self.broker.question(asked, QUESTION_TOOL)
        if decision is None or decision["decision"] != "answer":
            return {"behavior": "deny", "message": permissions.DECLINED}
        answers = {}
        for index, question in enumerate(asked):
            chosen = decision.get("answers", {}).get(str(index + 1))
            if chosen and isinstance(question.get("question"), str):
                answers[question["question"]] = ", ".join(chosen)
        return {"behavior": "allow", "updatedInput": {**original, "answers": answers}}

    def answer(self, request):
        if request.get("tool_name") == QUESTION_TOOL:
            return self.question(request)
        fields = describe(request)
        decision = self.broker.request(fields)
        value, message = decision["decision"], decision.get("message")
        original = request.get("input") if isinstance(request.get("input"), dict) else {}
        if fields["category"] == "plan":
            if value in ("acceptEdits", "default"):
                self.broker.set_mode(value)
                return {"behavior": "allow", "updatedInput": original,
                        "updatedPermissions": [{"type": "setMode", "mode": value, "destination": "session"}]}
            return {"behavior": "deny", "message": permissions.plan_feedback(message)}
        if value == "deny":
            return {"behavior": "deny", "message": message or permissions.DENIED}
        result = {"behavior": "allow", "updatedInput": original}
        if value == "always":
            suggestions, remembered = session_rules(request, fields)
            result["updatedPermissions"] = suggestions
            if remembered:
                self.broker.remember(remembered)
        return result
