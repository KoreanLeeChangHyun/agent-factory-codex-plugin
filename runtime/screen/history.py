"""The `history` snapshot: one requested page of an agent's conversation, newest run first.

`screen.py history` writes it and returns its path. A page holds `limit` runs before the run `before` (the newest
when omitted); `page.next` is the `before` of the following page, null on the last one. Each entry is a run summary
with its request and result text; nothing in a page is cut.

Unit E4 (the extension's timeline reads conversation history only from here) adds optional fields:
- `conversation` selects the finished runs of one conversation (`current`, `none` or a conversation ID), the runs
  a conversation's timeline shows; the body's `conversation` names the selected and the current conversation.
  Without it the page holds every run, as before.
- `all` puts every selected run in one page (`page.limit` null).
- Each entry: `conversationId`, `goalMode`, `interviewQuestions` (the run's questions with their event line) and
  `images` (its generated images, `screen.images`).
- The body: `conversations` (the agent's earlier conversations with finished runs) and `fork` (the source run a
  forked conversation starts from, with the conversation and `before` of the source page that ends there).

`conversation_requests` (single-uiux H, `screen.py conversations`) is not a snapshot: it prints the earlier
conversations with each finished run's request, which the chat's conversation list is titled and searched by.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from contracts import status as run_status
from contracts import screen as contract
from runs import actions
from screen import agent, images, store
from storage.errors import ContractError
from storage.files import AGENT_ID, reject_symlink, safe_read_json

DEFAULT_LIMIT = 20
CURRENT, NONE = "current", "none"
# Identifiers the extension accepts for runs and conversations (runtime-records.ts MANAGED_ID).
MANAGED_ID = agent.MANAGED_ID
CHANGED = "The conversation changed while history was loading. Reopen the conversation."


def _text(path: Path, strict: bool = False) -> str | None:
    """A run file's text; null when it is missing or unreadable. `strict`: a linked file is refused, not skipped."""
    try:
        reject_symlink(path)
        return path.read_text(encoding="utf-8")
    except ContractError:
        # A conversation page refuses a linked run file as the extension's own reader did: its paths come from the run.
        if strict:
            raise
        return None
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None


def _lines(path: Path, strict: bool = False) -> list[str]:
    text = _text(path, strict)
    return text.split("\n") if text else []


def _session(directory: Path) -> dict[str, Any]:
    try:
        session = safe_read_json(directory / "session.json")
    except (FileNotFoundError, ContractError, OSError, ValueError):
        return {}
    return session if isinstance(session, dict) else {}


def _current(session: dict[str, Any]) -> str | None:
    value = session.get("conversationId")
    return value if isinstance(value, str) else None


def _settled(state: dict[str, Any]) -> bool:
    return state.get("status") in run_status.RUN_TERMINAL


def _details(state: dict[str, Any], run_directory: Path, project_root: Path, strict: bool) -> dict[str, Any]:
    """The fields a timeline needs beyond the run summary: Goal mode, interview questions and generated images."""
    lines = _lines(run_directory / "events.jsonl", strict)
    questions = []
    for index, line in enumerate(lines):
        try:
            event = json.loads(line) if line.strip() else None
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "interview.question":
            questions.append({"line": index, "question": event.get("question")})
    options = state.get("executionOptions")
    working = state.get("workingDirectory")
    root = Path(working) if isinstance(working, str) and working else project_root
    return {"conversationId": state.get("conversationId"),
            "goalMode": isinstance(options, dict) and options.get("goalMode") is True,
            "interviewQuestions": questions, "images": images.of_run(lines, root, run_directory)}


def fork(location: store.Location, session: dict[str, Any]) -> dict[str, Any] | None:
    """The run a forked conversation starts from, and the source page (conversation, `before`) that ends at it."""
    source = session.get("forkFrom")
    if not isinstance(source, dict):
        return None
    agent_id, run_id = source.get("agentId"), source.get("runId")
    if not (isinstance(agent_id, str) and MANAGED_ID.match(agent_id) and isinstance(run_id, str) and MANAGED_ID.match(run_id)):
        return None
    runs = location.agents_root / agent_id / "runs"
    try:
        state = safe_read_json(runs / run_id / "state.json")
        later = sorted(item.name for item in runs.iterdir()
                       if item.is_dir() and MANAGED_ID.match(item.name) and item.name > run_id)
    except (FileNotFoundError, ContractError, OSError, ValueError):
        return {"agentId": agent_id, "runId": run_id, "available": False}
    value = state.get("conversationId") if isinstance(state, dict) else None
    return {"agentId": agent_id, "runId": run_id, "available": True,
            "conversationId": value if isinstance(value, str) else None, "before": later[0] if later else None}


def _selected(conversation: str, current: str | None) -> str | None:
    if conversation == CURRENT:
        return current
    if conversation == NONE:
        return None
    if not MANAGED_ID.match(conversation):
        raise ContractError("invalid_conversation_id", "conversation id is invalid")
    return conversation


def _inputs(location: store.Location, agent_id: str) -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
    """The agent's directory, session and run states, read once for a page and its basis."""
    if not AGENT_ID.fullmatch(agent_id):
        raise ContractError("invalid_agent_id", "agent id is invalid")
    directory = location.agents_root / agent_id
    if not directory.is_dir():
        raise ContractError("agent_not_found", f"agent was not found: {agent_id}")
    return directory, _session(directory), list(agent.run_states(directory))


def build(location: store.Location, agent_id: str, before: str | None, limit: int | None,
          conversation: str | None = None, inputs: tuple[Path, dict[str, Any], list[dict[str, Any]]] | None = None,
          loaded: actions.Agent | None = None) -> tuple[dict[str, Any], bool]:
    if limit is not None and limit < 1:
        raise ContractError("screen_history_limit", "--limit must be at least 1")
    directory, session, states = inputs or _inputs(location, agent_id)
    current = _current(session)
    chosen = states
    selected = None
    if conversation is not None:
        selected = _selected(conversation, current)
        # A conversation's timeline shows its finished runs; an active run is replayed from its events instead.
        chosen = [state for state in states if state.get("agentId") == agent_id and _settled(state)
                  and state.get("conversationId") == selected]
    newest_first = [state for state in reversed(chosen) if before is None or str(state.get("runId")) < before]
    page, rest = (newest_first, []) if limit is None else (newest_first[:limit], newest_first[limit:])
    entries = []
    # Judged against all the agent's runs: a later run outside the page still answers a decision in it.
    for state, item in zip(page, agent.summaries(location, page, loaded or actions.load(location.agents_root, agent_id, states)),
                           strict=True):
        run_directory = directory / "runs" / str(state.get("runId"))
        strict = conversation is not None
        entries.append({**item, "request": _text(run_directory / "request.md", strict),
                        "result": _text(run_directory / "result.md", strict),
                        **_details(state, run_directory, location.project_root, strict)})
    if conversation is not None and _current(_session(directory)) != current:
        raise ContractError("screen_history_conversation_changed", CHANGED)
    body = {"agentId": agent_id, "entries": entries,
            "page": {"before": before, "limit": limit, "next": page[-1].get("runId") if rest and page else None,
                     "total": len(states)},
            "conversation": None if conversation is None else {"id": selected, "current": current},
            "conversations": agent.conversations(states, current), "fork": fork(location, session)}
    return body, False


def publish(location: store.Location, agent_id: str, *, before: str | None = None, limit: int | None = DEFAULT_LIMIT,
            conversation: str | None = None, written: set[str] | None = None) -> dict[str, Any]:
    """Write one page and return it. A page of every run (unit P8) is `history/<agent>.json`.

    A conversation page (unit E4) is kept under the agent's history basis and its request key, together with the
    older pages it leads to (`page.next`), so a reader scrolling back reads files instead of asking again; the pages of
    earlier bases are removed. `written` collects the keys written, so one publish does not write a page twice.
    """
    if conversation is None:
        path = location.path("history", agent_id)
        return store.write(location, "history", path, lambda: build(location, agent_id, before, limit))
    inputs = _inputs(location, agent_id)
    _selected(conversation, _current(inputs[1]))  # An invalid conversation id is refused before anything is written.
    basis = agent.history_basis(inputs[1], inputs[2])
    loaded = actions.load(location.agents_root, agent_id, inputs[2])
    done = written if written is not None else set()
    first, cursor = None, before
    while True:
        key = contract.page_key(conversation, cursor, limit)
        if key in done:
            break
        path = location.screen_root / contract.history_page_path(agent_id, basis, key)
        document = store.write(location, "history", path, lambda cursor=cursor: (
            {**build(location, agent_id, cursor, limit, conversation, inputs, loaded)[0], "basis": basis,
             "request": {"conversation": conversation, "before": cursor, "limit": limit}}, False))
        done.add(key)
        first = first or document
        cursor = document["page"]["next"]
        if limit is None or not cursor:
            break
    folder = location.screen_root / "history" / agent_id
    for earlier in folder.iterdir():
        if earlier.name != basis and contract.PAGE_TOKEN.fullmatch(earlier.name) and earlier.is_dir() and not earlier.is_symlink():
            shutil.rmtree(earlier, ignore_errors=True)
    if first is None:  # Every page was written earlier in this publish; return the requested one.
        first = store.read(location.screen_root / contract.history_page_path(agent_id, basis, contract.page_key(conversation, before, limit)))
    return first


def republish_viewed(location: store.Location, agent_id: str, basis: str) -> list[dict[str, Any]]:
    """Rewrite under a new basis the conversation pages a screen read under an earlier one, so the screen reads them
    without asking (the agent snapshot's publish calls it when the basis changed). A page that fails is left to the
    next read."""
    folder = location.screen_root / "history" / agent_id
    try:
        earlier = [item for item in folder.iterdir() if item.name != basis and contract.PAGE_TOKEN.fullmatch(item.name)
                   and item.is_dir() and not item.is_symlink()]
    except (FileNotFoundError, NotADirectoryError):
        return []
    requests = set()
    for directory in earlier:
        for path in directory.glob("*.json"):
            request = (store.read(path) or {}).get("request")
            if isinstance(request, dict) and isinstance(request.get("conversation"), str):
                requests.add((request["conversation"], request.get("before"), request.get("limit")))
    written, done = [], set()
    # The newest pages first: each writes the older pages it leads to.
    for conversation, before, limit in sorted(requests, key=lambda item: (item[1] is not None, str(item))):
        if contract.page_key(conversation, before, limit) in done:
            continue
        try:
            written.append(publish(location, agent_id, before=before, limit=limit, conversation=conversation, written=done))
        except (ContractError, OSError, ValueError):
            continue
    for directory in earlier:
        shutil.rmtree(directory, ignore_errors=True)
    return written


def conversation_requests(location: store.Location, agent_id: str) -> dict[str, Any]:
    """The agent's earlier conversations (`agent.conversations`), each with its finished runs' requests, oldest first.

    `screen.py conversations` prints it for the chat's conversation list (single-uiux H): the extension separates each
    request's Human text from its recorded guidance, as it does for a page, to title and search the list. Only the
    request text is read (no results, events or images); a linked or unreadable request is null. `basis` is the
    agent snapshot's `historyBasis` for the same records, so a reader may keep the list while the snapshot shows it.
    """
    directory, session, states = _inputs(location, agent_id)
    current = _current(session)
    requests: dict[str | None, list[dict[str, Any]]] = {}
    for conversation_id, state in agent.earlier_runs(states, current):
        options = state.get("executionOptions")
        requests.setdefault(conversation_id, []).append({
            "runId": state.get("runId"), "taskMode": state.get("taskMode"),
            "goalMode": isinstance(options, dict) and options.get("goalMode") is True,
            "request": _text(directory / "runs" / str(state.get("runId")) / "request.md")})
    return {"schemaVersion": 1, "kind": "screen-conversations", "agentId": agent_id,
            "basis": agent.history_basis(session, states),
            "conversations": [{**group, "requests": requests.get(group["conversationId"], [])}
                              for group in agent.conversations(states, current)]}


def page_path(location: store.Location, document: dict[str, Any], conversation: str | None, before: str | None,
              limit: int | None) -> Path:
    """Where `publish` wrote a page."""
    if conversation is None:
        return location.path("history", document["agentId"])
    return location.screen_root / contract.history_page_path(document["agentId"], document["basis"],
                                                             contract.page_key(conversation, before, limit))
