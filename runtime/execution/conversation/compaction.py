"""Compact one Agent session's conversation now (Human request 2026-11-16, message cc65f550).

Unlike `reset-conversation`, the session keeps the gist of the earlier conversation; only its context occupancy
shrinks. The next send continues from the compacted conversation. A session at work is not compacted (`busy`).
`/compact [instructions]` (design-main-chat 28.3) passes optional summary instructions to providers that take them.
Claude and Codex compact in place and keep their session ID. Antigravity cannot (`mode: continue`): it writes a
summary in its conversation, and the next send starts a new agy conversation from that summary through the same
`forkFrom` text path a fork uses; the Agent Factory conversation stays the same. The dispatch lock is held for the
whole compaction, so a send arriving meanwhile starts after it, on the compacted conversation.
"""
from __future__ import annotations

from pathlib import Path

from storage.errors import ContractError
from storage.files import atomic_write

KIND = "conversation-compaction"
MAX_INSTRUCTIONS = 2000
MAX_SUMMARY = 16000
COMPACTIONS = "compactions"


def supported(provider: str | None, adapter) -> bool:
    """Whether the provider's adapter (looked up by the caller's `adapter`) compacts a conversation."""
    try:
        return callable(getattr(adapter(provider or "codex"), "compact_conversation", None))
    except ContractError:
        return False


def capability(provider: str | None, adapter) -> dict:
    """How the provider compacts and reports context (design-main-chat 28.6); unsupported parts name their reason."""
    try:
        module = adapter(provider or "codex")
    except ContractError:
        module = None
    declared = dict(getattr(module, "COMPACTION", None) or {})
    window = {"window": declared.pop("window", True), **({"windowReason": declared.pop("windowReason")} if "windowReason" in declared else {})}
    if not supported(provider, adapter):
        return {"supported": False, "reason": f"{provider} cannot compact a conversation", "instructions": False,
                "summary": False, "auto": False, "context": window}
    return {"supported": True, "mode": "in-place", "instructions": False, "summary": False, "auto": False,
            **declared, "context": window}


def instructions_of(args) -> str | None:
    value = getattr(args, "instructions", None)
    if value is None or not value.strip():
        return None
    if len(value) > MAX_INSTRUCTIONS:
        raise ContractError("request_invalid", f"Compaction instructions are limited to {MAX_INSTRUCTIONS} characters")
    return value.strip()


def _usage(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    used, window = value.get("usedTokens"), value.get("contextWindowTokens")
    if type(used) is not int or used < 0:
        return None
    return {"usedTokens": used, **({"contextWindowTokens": window} if type(window) is int and window > 0 else {})}


def last_usage(runtime, root: Path, agent_id: str, session_id: str) -> dict | None:
    """The newest observed context usage of a run on this provider session."""
    runs = [state for state in runtime.iter_run_states(root, agent_id, strict=True) if state.get("sessionId") == session_id]
    for state in sorted(runs, key=lambda value: str(value.get("acceptedAt", "")), reverse=True):
        usage = state.get("contextUsage") or {}
        if usage.get("availability") == "observed" and usage.get("sessionId") in (None, session_id):
            found = _usage(usage)
            if found:
                return found
    return None


def compact(runtime, args) -> dict:
    root = runtime.resolve_project_root(args.project_root)
    agent_id = runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    directory = runtime.require_agent(root, agent_id)
    instructions = instructions_of(args)
    with runtime.file_lock(directory / ".dispatch.lock"):
        session = runtime.load_session(root, agent_id)
        provider = session.get("provider", "codex")
        session_id = session.get("sessionId")
        document = {"schemaVersion": 1, "kind": KIND, "agentId": agent_id, "provider": provider, "sessionId": session_id}
        if any(state.get("status") in runtime.ACTIVE_STATES for state in runtime.iter_run_states(root, agent_id, strict=True)):
            return {**document, "status": "busy", "reason": "The session is working; compact it after the run ends"}
        compactor = getattr(runtime.adapters.adapter(provider), "compact_conversation", None)
        if not callable(compactor):
            return {**document, "status": "unsupported", "reason": f"{provider} does not compact a conversation in place"}
        if not session_id:
            return {**document, "status": "no-conversation", "reason": "The session has no provider conversation yet"}
        declared = getattr(runtime.adapters.adapter(provider), "COMPACTION", None) or {}
        if instructions and declared.get("instructions") is not True:
            return {**document, "status": "unsupported-instructions",
                    "reason": declared.get("instructionsReason") or f"{provider} compaction takes no summary instructions"}
        before = last_usage(runtime, root, agent_id, session_id)
        started = runtime.now()
        try:
            result = compactor(session, instructions) if instructions else compactor(session)
        except Exception as error:  # Reported to the caller; the conversation stays as it was.
            raise ContractError("compaction_failed", f"{provider} compaction failed: {error}") from error
        continued = result.get("continue") is True
        if continued and not result.get("summary"):
            raise ContractError("compaction_failed", f"{provider} returned no summary to continue from")
        if not continued and result.get("sessionId") != session_id:
            raise ContractError("compaction_failed", f"{provider} compaction changed the session")
        window = (before or {}).get("contextWindowTokens") or (_usage(result.get("after")) or {}).get("contextWindowTokens")
        def counted(value):
            value = _usage(value)
            return {**value, **({"contextWindowTokens": window} if window and "contextWindowTokens" not in value else {})} if value else None
        summary = result.get("summary") if isinstance(result.get("summary"), str) and result["summary"].strip() else None
        record = {"sessionId": session_id, "provider": provider, "startedAt": started, "compactedAt": runtime.now(),
                  "before": counted(result.get("before")) or before, "after": counted(result.get("after")),
                  "mode": "continue" if continued else "in-place", "trigger": "manual",
                  **({"instructions": instructions} if instructions else {}),
                  **({"summary": summary[:MAX_SUMMARY]} if summary else {})}
        continuation = continue_from(runtime, root, directory, agent_id, provider, session_id, summary, record) if continued else None

        def remember(value):
            if value.get("sessionId") != session_id:
                return
            value["lastCompaction"] = record
            if continuation:
                # The next send starts a new provider conversation from the summary (fork.history_prefix).
                value.update(sessionId=None, forkFrom=continuation)
                for key in ("backend", "goal", "goalObservedAt", "goalError"):
                    value.pop(key, None)
            # A standby copy prepared before this compaction is older than the conversation now; it is not adopted.
            standby = value.pop("standby", None)
            if standby:
                value.setdefault("standbyHistory", []).append({**standby, "status": "discarded",
                                                               "reason": "the session was compacted", "endedAt": record["compactedAt"]})

        runtime.update_json(runtime.session_file(root, agent_id), directory / ".session-state.lock", remember)
    return {**document, "status": "compacted", "summaryAvailable": summary is not None,
            **{key: record[key] for key in ("before", "after", "startedAt", "compactedAt", "mode", "instructions", "summary") if key in record}}


def continue_from(runtime, root: Path, directory: Path, agent_id: str, provider: str, session_id: str, summary: str,
                  record: dict) -> dict:
    """The `forkFrom` binding that starts the next provider conversation from a compaction summary."""
    stamp = record["compactedAt"].replace(":", "").replace(".", "").replace("-", "")
    path = directory / COMPACTIONS / f"{stamp}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, summary.encode("utf-8"))
    runs = sorted((state for state in runtime.iter_run_states(root, agent_id, strict=True) if state.get("sessionId") == session_id),
                  key=lambda value: str(value.get("acceptedAt", "")))
    return {"kind": "compaction", "agentId": agent_id, "runId": runs[-1].get("runId") if runs else None, "provider": provider,
            "sessionId": session_id, "point": None, "history": str(path), "createdAt": record["compactedAt"]}


def command(runtime, args) -> int:
    runtime.emit(compact(runtime, args))
    return 0
