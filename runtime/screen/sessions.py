"""The Main session list (`screen.py sessions`): what the Agent sidebar and its restore list show of every Main session.

The sidebar lists the chats a person keeps and the sessions that need them now; the rest are found by their first
question in the restore list (사용자님 2026-12-06, answer "1"). One call reads every Main session, so the extension
starts one process per refresh instead of one per session. Each entry carries:

- `runCount`, `active` (a run is running), `waiting` (an open decision or interview question waits for the person) and
  `lastActivity` (the newest run's last update), from the agent snapshot, the values every other screen shows.
- `requests`: the request text of the first runs of the session's current conversation (of its newest conversation
  when the current one has no run yet), oldest first, as `screen.py conversations` gives them. The extension takes the
  person's first question from them as it titles the conversation list; a request that is no question (a background
  notification) is skipped there, so the first few are given rather than one.
- `workingHelpers`: how many of the session's helpers (the project snapshot's `helpers`) have a running run.
- `joinedChat`: when the session joined another chat (the recorded owner set's `joined`), that chat's primary
  session.

Each entry carries its `revision` (a digest of the entry), and the list its own (`revision`, of every entry's in order).
A reader holding a list asks with `--part` and the entries it holds (`known`, agent → revision; performance P,
2026-12-09, as `exec.py list --part`): the plugin still reads every session as a full call does, then prints
`screen-sessions-unchanged` when the reader holds exactly this list, else `screen-sessions-part` with every listed
`agentIds` in order and only the entries the reader does not hold. The reader keeps its entries for the other ids and has
the list a full call prints; an added, removed or reordered session shows in `agentIds`.

Snapshots that are missing or stale are rewritten first, as `screen.py refresh` would. Besides them only the index of
the facts read from the session and run records is written (`screen/.sessions-index.json`, `screen.store.RecordIndex`,
performance D1): each session's role, model and conversation, and the runs each Main's first requests come from, kept
with the identity of every file they were read from, so a call reads only the records that changed.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from screen import agent, history, project, publish, store
from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json

# The first runs whose requests are given: enough to pass a background notification that opened a conversation.
FIRST_REQUESTS = 3
INDEX = ".sessions-index.json"
# The session fields this list reads.
SESSION_KEYS = ("role", "model", "conversationId", "conversationStartedAt")
LIST_REVISION_FORMAT = "screen-sessions-revision-1"
# Hex digits of an entry's revision (128 bits): a reader names every entry it holds on the command line.
ENTRY_REVISION_LENGTH = 32


def _snapshot(location: store.Location, agent_id: str) -> dict[str, Any]:
    document = store.read(location.path("agent", agent_id))
    return agent.publish(location, agent_id) if store.stale(document) else document


def _state(directory: Path, run_id: str) -> dict[str, Any] | None:
    """One run's state as `agent.run_states` reads it; None when unreadable or another run's."""
    path = directory / "runs" / run_id / "state.json"
    if path.parent.is_symlink() or not path.is_file():
        return None
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return None
    return value if value.get("agentId") == directory.name and value.get("runId") == run_id else None


def _conversation(state: dict[str, Any] | None) -> str | None:
    value = (state or {}).get("conversationId")
    return value if isinstance(value, str) else None


def _boundary(started: Any) -> str:
    """The run id prefix of a conversation start (`run-YYYYmmddTHHMMSS…`, ids sort by time); "" when unknown."""
    parsed = store.parse_timestamp(started)
    return "run-" + parsed.strftime("%Y%m%dT%H%M%S") if parsed else ""


def _first_runs(directory: Path, session: dict[str, Any], ids: list[str], read) -> list[dict[str, Any]]:
    """The first runs of the current conversation (of the newest one when the current has no run), oldest first.

    Run ids sort by time and a conversation's runs follow its start, so only runs from that start are read, and only
    until enough are found; a session with many runs is not read in full. `read(run_id)` reads one run's state."""
    current = _conversation(session)
    boundary = _boundary(session.get("conversationStartedAt")) if current else ""
    chosen = []
    for run_id in ids:
        if run_id < boundary:
            continue
        state = read(run_id)
        if state and _conversation(state) == current:
            chosen.append(state)
            if len(chosen) == FIRST_REQUESTS:
                break
    if not chosen:
        # The current conversation has no run yet: the newest conversation's first runs, read back from the newest.
        newest = next((state for state in map(read, reversed(ids)) if state), None)
        if newest is None:
            return []
        for run_id in reversed(ids):
            state = read(run_id)
            if state is None:
                continue
            if _conversation(state) != _conversation(newest):
                break
            chosen.insert(0, state)
        chosen = chosen[:FIRST_REQUESTS]
    return chosen


def _entries(directory: Path, chosen: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The request entries of the chosen runs; the request texts are read on every call."""
    return [{"runId": item.get("runId"), "taskMode": item.get("taskMode"), "goalMode": item.get("goalMode") is True,
             "request": history._text(directory / "runs" / str(item.get("runId")) / "request.md")} for item in chosen]


def _chosen(state: dict[str, Any]) -> dict[str, Any]:
    """What an entry takes from a chosen run's state."""
    options = state.get("executionOptions")
    return {"runId": state.get("runId"), "taskMode": state.get("taskMode"),
            "goalMode": isinstance(options, dict) and options.get("goalMode") is True}


def _first_requests(directory: Path, session: dict[str, Any],
                    index: store.RecordIndex | None = None) -> list[dict[str, Any]]:
    """The first runs' request entries of the session's conversation (`_first_runs`); with an index, the runs are
    taken from it while the run folders, the session's conversation and every state read for them are unchanged."""
    runs = directory / "runs"
    if not runs.is_dir() or runs.is_symlink():
        return []
    ids = store.run_folders(runs)
    if index is None:
        return _entries(directory, [_chosen(state) for state in _first_runs(directory, session, ids,
                                                                              lambda run_id: _state(directory, run_id))])
    key = f"r:{directory.name}"
    basis = [_conversation(session), session.get("conversationStartedAt") if _conversation(session) else None,
             store.listing(ids)]
    known = index.entry(key)
    if known is not None and known.get("basis") == basis and isinstance(known.get("reads"), dict) \
            and isinstance(known.get("chosen"), list):
        try:
            current = all(store.file_stamp(runs / run_id / "state.json") == found
                          for run_id, found in known["reads"].items())
        except OSError:
            current = False
        if current:
            index.kept[key] = known
            return _entries(directory, known["chosen"])
    at, reads, unstamped = time.time_ns(), {}, []

    def read(run_id: str) -> dict[str, Any] | None:
        if run_id not in reads:
            try:
                reads[run_id] = store.file_stamp(runs / run_id / "state.json")
            except OSError:
                reads[run_id] = None
                unstamped.append(run_id)  # Read as before, but nothing is kept without the file's identity.
        return _state(directory, run_id)

    chosen = [_chosen(state) for state in _first_runs(directory, session, ids, read)]
    if not unstamped:
        index.keep(key, {"at": at, "basis": basis, "reads": reads, "chosen": chosen}, reads.values())
    return _entries(directory, chosen)


def _last_activity(snapshot: dict[str, Any]) -> str | None:
    latest = snapshot.get("latestRun") if isinstance(snapshot.get("latestRun"), dict) else {}
    for key in ("updatedAt", "finishedAt", "startedAt", "acceptedAt"):
        if isinstance(latest.get(key), str):
            return latest[key]
    return None


def _project(location: store.Location) -> dict[str, Any]:
    """The project snapshot, rewritten first when it is missing or stale."""
    shown = store.read(location.path("project"))
    return project.publish(location) if store.stale(shown) else shown


def _helpers(document: dict[str, Any]) -> dict[str, Any]:
    """The owner → helper → number map (`project.helpers`)."""
    value = document.get("helpers")
    return value if isinstance(value, dict) else {}


def _joined(document: dict[str, Any]) -> dict[str, str]:
    """Each session that joined another chat as its owner, with that chat's primary session (`owners.chats`)."""
    owners = document.get("owners") if isinstance(document.get("owners"), dict) else {}
    chats = owners.get("chats") if isinstance(owners.get("chats"), list) else []
    return {agent_id: chat["primary"] for chat in chats if isinstance(chat, dict) and isinstance(chat.get("primary"), str)
            for agent_id in (chat.get("joined") if isinstance(chat.get("joined"), list) else []) if isinstance(agent_id, str)}


def _session(index: store.RecordIndex | None, directory: Path) -> dict[str, Any]:
    """The session fields this list reads (`SESSION_KEYS`), from the index while `session.json` is unchanged."""
    if index is None:
        return history._session(directory)
    key, path = f"s:{directory.name}", directory / "session.json"
    try:
        found = store.file_stamp(path)
    except OSError:
        return history._session(directory)
    known = index.entry(key)
    if known is not None and known.get("stamp") == found and isinstance(known.get("fields"), dict):
        index.kept[key] = known
        return known["fields"]
    at = time.time_ns()
    session = history._session(directory)
    fields = {name: session[name] for name in SESSION_KEYS if name in session}
    index.keep(key, {"at": at, "stamp": found, "fields": fields}, [found])
    return fields


def entry_revision(entry: dict[str, Any]) -> str:
    """The digest of an entry as printed (without its `revision`): equal entries have equal revisions."""
    text = json.dumps({key: value for key, value in entry.items() if key != "revision"}, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()[:ENTRY_REVISION_LENGTH]


def list_revision(entries: list[dict[str, Any]]) -> str:
    """The list's revision: every entry's id and revision, in order."""
    digest = hashlib.sha256(LIST_REVISION_FORMAT.encode())
    for entry in entries:
        digest.update(f"\0{entry['agentId']}\0{entry['revision']}".encode())
    return digest.hexdigest()


def answer(entries: list[dict[str, Any]], known: dict[str, str] | None) -> dict[str, Any]:
    """The full list, or for a reader holding `known` (agent → entry revision) only what it lacks."""
    revision = list_revision(entries)
    if known is None:
        return {"schemaVersion": 1, "kind": "screen-sessions", "revision": revision, "sessions": entries}
    if len(known) == len(entries) and all(known.get(entry["agentId"]) == entry["revision"] for entry in entries):
        return {"schemaVersion": 1, "kind": "screen-sessions-unchanged", "revision": revision}
    return {"schemaVersion": 1, "kind": "screen-sessions-part", "revision": revision,
            "agentIds": [entry["agentId"] for entry in entries],
            "sessions": [entry for entry in entries if known.get(entry["agentId"]) != entry["revision"]]}


def sessions(project_root, known: dict[str, str] | None = None) -> dict[str, Any]:
    """Every Main session (`screen-sessions`); with `known`, the part a reader holding those entries lacks."""
    publish.publish_changes(project_root)
    location = store.locate(project_root)
    index = store.RecordIndex(location, INDEX) if store.index_chain_safe(location) else None
    if index is not None and not index.usable:
        index = None
    shown = _project(location)
    helpers, joined = _helpers(shown), _joined(shown)
    working: dict[str, bool] = {}

    def helper_working(agent_id: str) -> bool:
        if agent_id not in working:
            directory = location.agents_root / agent_id
            working[agent_id] = bool(AGENT_ID.fullmatch(agent_id) and directory.is_dir() and not directory.is_symlink()
                                     and _snapshot(location, agent_id).get("activeRunCount"))
        return working[agent_id]

    entries = []
    for directory in sorted(location.agents_root.iterdir(), key=lambda path: path.name):
        if not AGENT_ID.fullmatch(directory.name) or not directory.is_dir() or directory.is_symlink():
            continue
        session = _session(index, directory)
        if session.get("role") != "main":
            continue
        snapshot = _snapshot(location, directory.name)
        latest = snapshot.get("latestRun") if isinstance(snapshot.get("latestRun"), dict) else {}
        judgement = latest.get("judgement") if isinstance(latest.get("judgement"), dict) else {}
        owned = helpers.get(directory.name) if isinstance(helpers.get(directory.name), dict) else {}
        entries.append({
            "agentId": directory.name,
            **({"model": session["model"]} if isinstance(session.get("model"), str) and session["model"] else {}),
            "runCount": int(snapshot.get("runCount") or 0),
            "active": bool(snapshot.get("activeRunCount")),
            "waiting": bool(snapshot.get("openDecision") or snapshot.get("questions") or judgement.get("decisionOpen")),
            "lastActivity": _last_activity(snapshot),
            "requests": _first_requests(directory, session, index),
            "workingHelpers": sum(1 for helper in owned if helper_working(helper)),
            **({"joinedChat": joined[directory.name]} if directory.name in joined else {}),
        })
        entries[-1]["revision"] = entry_revision(entries[-1])
    if index is not None:
        index.save()
    return answer(entries, known)
