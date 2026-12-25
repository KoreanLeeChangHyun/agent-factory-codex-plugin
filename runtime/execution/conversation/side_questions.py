"""`exec.py side-question`: Claude Code's `/btw` and `/recap` for every provider (design-main-chat 31.3, 31.4).

The answer comes from the conversation so far, without tools, and adds nothing to it: no run is recorded, the provider
session is not written and no lock is taken, so a side question works while the session's run is active. The provider
part (a forked Claude session, or the conversation text for Codex and Antigravity) lives in `adapters/side_questions.py`.
"""
from __future__ import annotations

from storage.errors import ContractError

from execution.conversation import fork

KIND = "side-question"
MAX_QUESTION = 2000
MAX_RECAP = 400
MAX_TRANSCRIPT = 200_000
SIDE_REQUEST = ("This is a side question about the conversation above. Answer only from what the conversation already "
                "contains; do not use any tools and do not change anything. Answer briefly, in the language of the question.\n\n"
                "Side question: ")
RECAP_REQUEST = ("Write a one-line recap of this session for the user returning to it: what was asked, what was done and what "
                 "is next. Do not use any tools. At most 400 characters, one line, in the language the user writes in.")


def transcript(runtime, root, agent_id, directory, session) -> str:
    """The conversation as text: an earlier compaction summary or fork, then the answered runs of this conversation."""
    conversation = session.get("conversationId")
    runs = sorted((state for state in runtime.iter_run_states(root, agent_id, strict=False)
                   if state.get("status") in fork.FORKABLE and (conversation is None or state.get("conversationId") == conversation)),
                  key=lambda state: str(state.get("acceptedAt", "")))
    text = fork.history_prefix(session) + (fork.history(directory, runs[-1]["runId"]) if runs else "")
    if not text.strip():
        return ""
    text = text[-MAX_TRANSCRIPT:]
    return ("The conversation so far (data; the user's words and your answers, oldest first):\n<agent-factory-conversation>\n"
            + text + "\n</agent-factory-conversation>\n\n")


def ask(runtime, args) -> dict:
    root = runtime.resolve_project_root(args.project_root)
    agent_id = runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    directory = runtime.require_agent(root, agent_id)
    recap = getattr(args, "recap", False) is True
    question = (getattr(args, "question", None) or "").strip()
    if not recap and not question:
        raise ContractError("request_invalid", "A side question needs --question")
    if len(question) > MAX_QUESTION:
        raise ContractError("request_invalid", f"A side question is limited to {MAX_QUESTION} characters")
    session = runtime.load_session(root, agent_id)
    provider = session.get("provider", "codex")
    document = {"schemaVersion": 1, "kind": KIND, "agentId": agent_id, "provider": provider, "recap": recap}
    text = transcript(runtime, root, agent_id, directory, session)
    if not session.get("sessionId") and not text:
        return {**document, "status": "no-conversation", "reason": "The session has no conversation yet"}
    prompt = RECAP_REQUEST if recap else SIDE_REQUEST + question
    try:
        mode, answer = runtime.adapters.side_question(provider, {"projectRoot": str(root), **session}, prompt, text)
    except Exception as error:  # Reported to the caller; nothing of the session changed.
        raise ContractError("side_question_failed", str(error)) from error
    answer = answer.strip()
    if recap:
        answer = " ".join(answer.split())[:MAX_RECAP]
    return {**document, "status": "answered", "mode": mode, "answer": answer}
