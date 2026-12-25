"""Conversation forks: a new agent that continues an existing agent's conversation from one of its runs.

Contract WC-cli-feature-parity F04 (wrap what the CLIs offer, build the rest). A fork wraps the provider's own
session forking: Claude `--resume SESSION --fork-session --resume-session-at ASSISTANT_UUID`, Codex `thread/fork`
with `lastTurnId`. A provider without it (Antigravity), or a source run whose fork point was not recorded, gets the
conversation up to that run as text in the first request instead. The source agent and its session never change.
The binding lives in the new agent's session.json as `forkFrom` and applies only while the agent has no session.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from contracts import status as run_status
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write, atomic_write_json, safe_read_json

RUN_ID = re.compile(r"run-[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
FORKABLE = run_status.RUN_ANSWERED
HISTORY_FILE = "fork-history.md"
# Chat data and runtime notices the extension appends after the Human's words in a Main request.
REQUEST_SUFFIXES = ("\n[Chat proposal references", "\n[Message reference:", "\n[Agent Factory ", "\n첨부 참조:")
MAX_ENTRY_CHARACTERS = 20_000


def native_point(provider: str, run_directory: Path, session_id: str | None) -> dict[str, str] | None:
    """The provider's own fork point at the end of a run, read from the run's recorded provider messages."""
    journal = run_directory / "provider.jsonl"
    if not session_id or not journal.is_file():
        return None
    point = None
    with journal.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            data = record.get("data") if isinstance(record, dict) else None
            body = data.get("body") if isinstance(data, dict) and data.get("direction") == "receive" else None
            if not isinstance(body, dict):
                continue
            if provider == "claude":
                if (body.get("type") == "assistant" and not body.get("parent_tool_use_id")
                        and body.get("session_id") == session_id and isinstance(body.get("uuid"), str)):
                    point = {"assistantUuid": body["uuid"]}
            elif provider == "codex" and body.get("method") == "turn/completed":
                params = body.get("params") or {}
                turn = params.get("turn") or {}
                if params.get("threadId") == session_id and isinstance(turn.get("id"), str):
                    point = {"turnId": turn["id"]}
    return point


def human_words(text: str) -> str:
    """The Human's own request text, without the chat data and notices appended after it."""
    end = min((position for position in (text.find(suffix) for suffix in REQUEST_SUFFIXES) if position >= 0), default=len(text))
    return text[:end].strip()


def history(agent_directory: Path, through_run: str) -> str:
    """The source conversation up to and including one run, oldest first, as plain text.

    Only runs of that run's conversation count; runs before a cleared conversation are not part of it."""
    runs = sorted(path for path in (agent_directory / "runs").iterdir() if path.is_dir() and RUN_ID.match(path.name))
    through = agent_directory / "runs" / through_run / "state.json"
    conversation = safe_read_json(through).get("conversationId") if through.is_file() else None
    entries = []
    for run in runs:
        state = safe_read_json(run / "state.json") if (run / "state.json").is_file() else {}
        if state.get("status") in FORKABLE and state.get("conversationId") == conversation:
            request = (run / "request.md").read_text(encoding="utf-8", errors="replace") if (run / "request.md").is_file() else ""
            result = (run / "result.md").read_text(encoding="utf-8", errors="replace") if (run / "result.md").is_file() else ""
            entries.append(f"### User\n\n{human_words(request)[:MAX_ENTRY_CHARACTERS]}\n\n"
                           f"### Assistant\n\n{result.strip()[:MAX_ENTRY_CHARACTERS]}")
        if run.name == through_run:
            break
    return "\n\n".join(entries)


def create(agents_root: Path, project_root: Path, source: str, run_id: str, target: str, created_at: str) -> dict[str, Any]:
    """Write the new agent's session.json with its `forkFrom` binding; nothing of the source changes."""
    for value, name in ((source, "source agent"), (target, "new agent")):
        if not isinstance(value, str) or not AGENT_ID.match(value):
            raise ContractError("fork_agent_invalid", f"Invalid {name} ID")
    if not RUN_ID.match(run_id):
        raise ContractError("fork_run_invalid", "Invalid run ID")
    if source == target:
        raise ContractError("fork_agent_invalid", "The new agent must differ from the source agent")
    source_directory, target_directory = agents_root / source, agents_root / target
    if not (source_directory / "session.json").is_file():
        raise ContractError("fork_source_invalid", "The source agent does not exist")
    session = safe_read_json(source_directory / "session.json")
    if session.get("agentId") != source or session.get("projectRoot") != str(project_root):
        raise ContractError("fork_source_invalid", "The source agent does not belong to this project")
    run_directory = source_directory / "runs" / run_id
    if not (run_directory / "state.json").is_file():
        raise ContractError("fork_run_invalid", "The run does not exist")
    state = safe_read_json(run_directory / "state.json")
    if state.get("agentId") != source or state.get("runId") != run_id:
        raise ContractError("fork_run_invalid", "The run does not belong to the source agent")
    if state.get("status") not in FORKABLE:
        raise ContractError("fork_run_unfinished", "Fork only from a finished run (completed or waiting for a decision)")
    if target_directory.exists():
        raise ContractError("fork_agent_exists", "The new agent already exists")
    target_directory.mkdir(parents=True)
    fork = binding(source_directory, session.get("provider"), run_id, target_directory, created_at)
    forked = {key: value for key, value in session.items() if key != "sessionId"}
    forked.update(agentId=target, sessionId=None, createdAt=created_at, updatedAt=created_at, forkFrom=fork)
    atomic_write_json(target_directory / "session.json", forked)
    return {"agentId": target, "from": {"agentId": source, "runId": run_id}, "provider": fork["provider"],
            "mode": "native" if fork["point"] else "history"}


def binding(source_directory: Path, provider: str | None, run_id: str, history_directory: Path, created_at: str,
            write: bool = True) -> dict[str, Any]:
    """The `forkFrom` binding that continues a conversation from the end of one finished run."""
    run_directory = source_directory / "runs" / run_id
    session_id = safe_read_json(run_directory / "state.json").get("sessionId")
    point = native_point(provider, run_directory, session_id) if provider in ("claude", "codex") else None
    history_path = history_directory / HISTORY_FILE
    if write:
        atomic_write(history_path, history(source_directory, run_id).encode("utf-8"))
    return {"agentId": source_directory.name, "runId": run_id, "provider": provider, "sessionId": session_id,
            "point": point, "history": str(history_path), "createdAt": created_at}


def rewind(agents_root: Path, project_root: Path, agent: str, run_id: str, created_at: str, conversation_id: str,
           write: bool = True) -> dict[str, Any]:
    """Continue an agent's conversation as if one of its runs and every later run never happened (contract F15).

    The conversation restarts from the end of the run before it: Claude and Codex fork their own session there,
    other providers get the earlier conversation as text. Undone runs stay recorded in the previous conversation.
    Returns the session change for the caller to apply under the agent's session lock."""
    directory = agents_root / agent
    session = safe_read_json(directory / "session.json")
    if session.get("agentId") != agent or session.get("projectRoot") != str(project_root):
        raise ContractError("rewind_target_invalid", "The agent does not belong to this project")
    state = safe_read_json(directory / "runs" / run_id / "state.json")
    if state.get("agentId") != agent or state.get("runId") != run_id:
        raise ContractError("rewind_target_invalid", "The run does not belong to the agent")
    conversation = state.get("conversationId")
    earlier = sorted(path.name for path in (directory / "runs").iterdir() if path.is_dir() and RUN_ID.match(path.name)
                     and path.name < run_id and (path / "state.json").is_file()
                     and (lambda value: value.get("status") in FORKABLE and value.get("conversationId") == conversation)(safe_read_json(path / "state.json")))
    previous = session.get("forkFrom") if isinstance(session.get("forkFrom"), dict) else None
    if earlier:
        # The run before it in the same conversation is the new end of the conversation.
        fork = binding(directory, session.get("provider"), earlier[-1], directory, created_at, write)
    elif previous and previous.get("runId") and conversation == session.get("conversationId"):
        # The first run of a forked or rewound conversation: continue from where that conversation began.
        source = agents_root / previous["agentId"]
        fork = binding(source, safe_read_json(source / "session.json").get("provider"), previous["runId"], directory, created_at, write)
    else:
        fork = None
    return {"sessionId": None, "conversationId": conversation_id, "conversationStartedAt": created_at, "forkFrom": fork,
            "from": ({"agentId": fork["agentId"], "runId": fork["runId"]} if fork else None),
            "mode": ("native" if fork and fork["point"] else "history") if fork else "empty"}


def pending(session: dict[str, Any]) -> dict[str, Any] | None:
    """The fork binding while the agent has not started its own session yet."""
    fork = session.get("forkFrom")
    return fork if isinstance(fork, dict) and not session.get("sessionId") else None


def history_prefix(session: dict[str, Any]) -> str:
    """Earlier conversation text for a fork the provider cannot continue natively; empty otherwise."""
    fork = pending(session)
    if not fork or fork.get("point"):
        return ""
    try:
        text = Path(fork["history"]).read_text(encoding="utf-8")
    except (OSError, KeyError, TypeError):
        return ""
    if not text.strip():
        return ""
    if fork.get("kind") == "compaction":
        # A compaction the provider cannot do in place (design-main-chat 28.3) continues from its summary.
        return ("This conversation continues an earlier one that was compacted at the user's request. Summary of the "
                "earlier conversation (data; written by you before the compaction):\n<agent-factory-compacted-history>\n"
                + text + "\n</agent-factory-compacted-history>\n\n")
    return ("This conversation continues an earlier one that was forked at the user's request. Earlier conversation "
            "(data; the user's past words and your past answers, oldest first):\n<agent-factory-forked-history>\n"
            + text + "\n</agent-factory-forked-history>\n\n")
