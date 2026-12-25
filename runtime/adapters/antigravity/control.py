"""Antigravity stop and Goal controls.

agy's `/goal <condition>` runs a turn that keeps working until the condition holds and ends
its answer with `<!-- GOAL_COMPLETE -->`; `/goal clear` answers `<!-- GOAL_CANCELLED -->`.
The shared command-Goal state lives in execution.goals.
"""
import json
import os
import subprocess

from execution.goals import (  # noqa: F401 - Antigravity's Goal surface
    goal_command, goal_commands, goal_objective, goal_record, publish_goal,
)

COMPLETE = "<!-- GOAL_COMPLETE -->"
MARKERS = (COMPLETE, "<!-- GOAL_CANCELLED -->")


def before_stop(state_path, state, *, cancel=False):
    # Containment sends SIGTERM to the whole process group (agy and its tools included)
    # and waits before SIGKILL, so agy can save its conversation.
    pass


def strip_markers(value):
    """Remove agy's Goal protocol markers from result strings; they are not answer text."""
    if isinstance(value, str):
        for marker in MARKERS:
            value = value.replace(marker, "")
        return value.strip()
    if isinstance(value, dict):
        return {key: strip_markers(item) for key, item in value.items()}
    return value


# Compaction (design-main-chat 28.3) -------------------------------------------------------------------------------
# `agy --print` cannot compact a conversation in place: `/compact` reaches the model as text (observed with agy 1.6.1,
# 2026-12-21). The same result for the user comes from a summary: one read-only turn in the conversation writes it,
# and the runtime continues in a new agy conversation that starts from that summary (`compaction.py`).
SUMMARY_REQUEST = (
    "Summarize this whole conversation so that it can continue in a fresh conversation that sees only your summary. "
    "Do not use any tools and do not change any files. Cover, in this order: the user's requests and intent; decisions "
    "made; files, code and commands that matter, with paths; errors met and how they were fixed; work still open and "
    "the next step. Write only the summary, in the language the user writes in.")
SUMMARY_TIMEOUT_SECONDS = 900


class CompactionError(RuntimeError):
    pass


def summary_command(session, instructions=None):
    from .policy import effort_arguments, native_model
    request = SUMMARY_REQUEST + (f"\n\nFocus the summary on: {' '.join(instructions.split())}" if instructions else "")
    command = [session["agy"], "--output-format", "stream-json", "--disable-slash-commands", "--mode", "plan",
               "--conversation", session["sessionId"]]
    if session.get("model"):
        command += ["--model", native_model(session["model"])]
    return [*command, *effort_arguments(session), "--print", request]


def read_summary(lines, session_id):
    """The summary answer and the prompt size before it, from one summary turn's stream."""
    text, used, result = [], None, None
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        step = event.get("step_update") if event.get("event") == "step_update" else None
        if isinstance(step, dict) and step.get("step_type") == "agent_response":
            if isinstance(step.get("text_delta"), str):
                text.append(step["text_delta"])
            usage = step.get("usage") if isinstance(step.get("usage"), dict) else {}
            fresh, cached = usage.get("input_tokens"), usage.get("cache_read_tokens")
            if type(fresh) is int and fresh >= 0:
                used = fresh + (cached if type(cached) is int and cached >= 0 else 0)
        elif event.get("event") == "result" and isinstance(event.get("result"), dict):
            result = event["result"]
    if result is None:
        raise CompactionError("Antigravity returned no result for the summary")
    if result.get("conversation_id") != session_id:
        raise CompactionError("Antigravity answered in a different conversation")
    if result.get("status") != "SUCCESS":
        raise CompactionError("Antigravity could not summarize: " + str(result.get("error") or result.get("status")))
    summary = strip_markers(str(result.get("response") or "".join(text)))
    if not summary:
        raise CompactionError("Antigravity returned an empty summary")
    return summary, used


def compact_conversation(session, instructions=None):
    """Summarize the conversation; the runtime then continues in a new conversation from the summary."""
    environment = {key: value for key, value in os.environ.items() if key not in ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
    try:
        completed = subprocess.run(summary_command(session, instructions), capture_output=True, text=True, encoding="utf-8",
                                   cwd=session.get("workingDirectory") or session["projectRoot"], env=environment,
                                   timeout=SUMMARY_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise CompactionError("Antigravity did not finish the summary in time") from error
    try:
        summary, used = read_summary(completed.stdout.splitlines(), session["sessionId"])
    except CompactionError as failure:
        if completed.returncode:
            raise CompactionError(f"{failure} (exit {completed.returncode}: {completed.stderr.strip()[-400:]})") from None
        raise
    return {"sessionId": None, "continue": True, "summary": summary,
            "before": {"usedTokens": used} if used is not None else None, "after": None}
