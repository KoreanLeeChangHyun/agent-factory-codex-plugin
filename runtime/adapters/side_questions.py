"""One side question (`/btw`) or recap (`/recap`) answered by a provider without tools (design-main-chat 31.3, 31.4).

Claude Code's `/btw` answers from the conversation so far, uses no tools and adds nothing to the conversation. Claude does
exactly that from a forked session it does not save (`--resume --fork-session --no-session-persistence --tools ""`).
Codex and Antigravity cannot fork a live conversation without writing to it, so they get the conversation as text and
answer once: Codex in an ephemeral read-only `exec`, Antigravity in a plan-mode print turn. Observed with Claude Code
2.1.335, codex-cli 0.173.0 and agy 1.6.1 on 2026-12-21.
"""
from __future__ import annotations

import json
import os
import subprocess

TIMEOUT_SECONDS = 300
NESTING = ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


class SideQuestionError(RuntimeError):
    pass


def _environment():
    from hooks import orchestrator_guard
    value = {key: item for key, item in os.environ.items() if key not in NESTING}
    value.pop(orchestrator_guard.ENV, None)
    return value


def _run(command, session, stdin=None):
    try:
        # The provider CLI's own argv, never a shell.
        completed = subprocess.run(command, input=stdin if stdin is not None else "", capture_output=True, text=True, encoding="utf-8",  # noqa: S603
                                   cwd=session.get("workingDirectory") or session["projectRoot"], env=_environment(),
                                   timeout=TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as error:
        raise SideQuestionError("The provider did not answer in time") from error
    except OSError as error:
        raise SideQuestionError(f"The provider could not start: {error}") from error
    return completed


def _failed(completed, what):
    detail = (completed.stderr or completed.stdout or "").strip()[-400:]
    return SideQuestionError(f"{what} (exit {completed.returncode}: {detail})" if completed.returncode else what)


def claude(session, prompt, transcript):
    from adapters.claude.capabilities import MODELS
    command = [session["claude"], "-p", "--output-format", "json", "--no-session-persistence", "--tools", ""]
    if transcript is None:
        command += ["--resume", session["sessionId"], "--fork-session"]
    if session.get("model"):
        command += ["--model", MODELS.get(session["model"], session["model"])]
    completed = _run([*command, "--", prompt if transcript is None else transcript + prompt], session)
    try:
        document = json.loads(completed.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise _failed(completed, "Claude returned no answer") from None
    if document.get("is_error") or not isinstance(document.get("result"), str):
        raise SideQuestionError("Claude could not answer: " + str(document.get("result") or document.get("subtype")))
    return document["result"]


def codex(session, prompt, transcript):
    command = [str(session["codex"]), "exec", "--ephemeral", "--sandbox", "read-only", "--skip-git-repo-check", "--json",
               "-c", 'approval_policy="never"', "-c", "features.goals=false"]
    if session.get("model"):
        command += ["--model", str(session["model"])]
    if session.get("reasoningEffort"):
        command += ["-c", "model_reasoning_effort=" + json.dumps(session["reasoningEffort"])]
    completed = _run([*command, "-"], session, (transcript or "") + prompt)
    answer = None
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            answer = str(item.get("text") or "")
    if not answer:
        raise _failed(completed, "Codex returned no answer")
    return answer


def antigravity(session, prompt, transcript):
    from adapters.antigravity.control import strip_markers
    from adapters.antigravity.policy import native_model
    # Plan mode keeps the turn read-only; slash expansion stays on because agy ignores --mode with it off (agy 1.6.1).
    command = [session["agy"], "--output-format", "stream-json", "--mode", "plan"]
    if session.get("model"):
        command += ["--model", native_model(session["model"])]
    completed = _run([*command, "--print", (transcript or "") + prompt], session)
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        result = event.get("result") if isinstance(event, dict) and event.get("event") == "result" else None
        if isinstance(result, dict):
            if result.get("status") != "SUCCESS":
                raise SideQuestionError("Antigravity could not answer: " + str(result.get("error") or result.get("status")))
            answer = strip_markers(str(result.get("response") or ""))
            if answer:
                return answer
    raise _failed(completed, "Antigravity returned no answer")


RUNNERS = {"claude": claude, "codex": codex, "antigravity": antigravity}


def mode(provider, session):
    """`fork` when the provider answers from its own forked session, `transcript` when it gets the conversation as text."""
    return "fork" if provider == "claude" and session.get("sessionId") else "transcript"


def answer(provider, session, prompt, transcript):
    """The provider's answer; `transcript` is the conversation text, unused when the provider forks its session."""
    runner = RUNNERS.get(provider)
    if runner is None:
        raise SideQuestionError(f"{provider} cannot answer a side question")
    return runner(session, prompt, None if mode(provider, session) == "fork" else transcript)
