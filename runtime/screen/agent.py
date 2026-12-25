"""The `agent` snapshot: one agent's running runs, open decisions, Goal, latest run and event cursor (K4, K10, K14).

Judgement values (`active`, `ended`, `decisionOpen`) are computed by `contracts.screen.judgement`, which uses the
status predicates the commands use. A dispatched run waiting for a decision is open only while a live loop holds
it, so loops are read when such a run exists; a conversation decision is open until a later run or a new
conversation answers it.

Unit P9 adds the run lifecycle (`activeRun`, `openDecision`, `goalWait`, `questions`) and the allowed actions: each
shown run and decision carries `actions`, and the agent carries `actions.canGoal` (and `actions.workerCommand` for a
worker with tasks). They are computed by `runs.actions` and `tasks.loop.commands`, the functions the commands check.

Unit P10 adds the optional `queue`: the agent's inputs in the queue ledger (waiting, being sent, or failed to start),
each with `actions.canWithdraw`, why they wait (`hold`) and the ids that leave next (`next`), computed by
`owners.queue.sends`, the functions `chat_queue.py take` and `withdraw` check. It is present only while the
ledger lists something for the agent.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterator

from contracts import screen as contract
from contracts import status as run_status
from owners.queue import sends as queue_sends
from runs import actions
from screen import events, store
from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json
from tasks.loop import commands as loop_commands

# Run state fields a screen shows, copied as they are.
RUN_FIELDS = ("runId", "agentId", "role", "actor", "status", "provider", "decisionKind", "decisionScope",
              "workOutcome", "attempt", "maxAttempts", "acceptedAt", "startedAt", "finishedAt", "updatedAt",
              "planProgress", "activity", "taskMode", "workProfile", "taskBinding", "parentAgentId", "parentRunId",
              "dispatchId", "unread", "error", "goal", "goalError")
SESSION_FIELDS = ("role", "provider", "model", "reasoningEffort", "fast", "conversationId", "conversationStartedAt",
                  "goal", "goalObservedAt", "goalError")


def run_states(directory: Path) -> Iterator[dict[str, Any]]:
    """Every readable run state of one agent, oldest first (run ids sort by time).

    A state that names another agent or run than its folder is not this agent's run and is skipped (unit E3: the
    extension used to check this identity itself before it read the plugin's snapshot)."""
    runs = directory / "runs"
    if not runs.is_dir() or runs.is_symlink():
        return
    for item in sorted(runs.iterdir(), key=lambda path: path.name):
        state = item / "state.json"
        if not item.is_dir() or item.is_symlink() or not state.is_file():
            continue
        try:
            value = safe_read_json(state)
        except (ContractError, OSError, ValueError):
            continue
        if value.get("agentId") == directory.name and value.get("runId") == item.name:
            yield value


# Identifiers the extension accepts for runs and conversations (runtime-records.ts MANAGED_ID).
MANAGED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def earlier_runs(states: list[dict[str, Any]], current: str | None) -> Iterator[tuple[str | None, dict[str, Any]]]:
    """The finished runs of earlier conversations with their conversation ID, in the order given."""
    for state in states:
        value = state.get("conversationId")
        conversation_id = value if isinstance(value, str) else None
        if conversation_id == current or (conversation_id is not None and not MANAGED_ID.match(conversation_id)):
            continue
        if state.get("status") in run_status.RUN_TERMINAL:
            yield conversation_id, state


def conversations(states: list[dict[str, Any]], current: str | None) -> list[dict[str, Any]]:
    """Earlier conversations with finished runs: first run time and run count, newest first."""
    groups: dict[str | None, dict[str, Any]] = {}
    for conversation_id, state in earlier_runs(states, current):
        accepted = state.get("acceptedAt")
        started = accepted if isinstance(accepted, str) else str(state.get("runId"))
        previous = groups.get(conversation_id)
        groups[conversation_id] = {"conversationId": conversation_id,
                                   "startedAt": min(previous["startedAt"], started) if previous else started,
                                   "runCount": (previous["runCount"] if previous else 0) + 1}
    return sorted(groups.values(), key=lambda group: group["startedAt"], reverse=True)


def history_basis(session: dict[str, Any] | None, states: list[dict[str, Any]]) -> str:
    """A digest of what an agent's conversation pages show: its session's conversation and fork, and every run state.

    The agent snapshot carries it as `historyBasis` and each conversation page is kept under it (unit E4): a page under
    the current basis is current. Run files a state does not name (request, result, events) are written before the
    state transition that finishes the run, so they change with it. Entry judgements that depend on other agents'
    loops are as of the page's writing.
    """
    session = session or {}
    # An active run counts by its id only: its progress writes change nothing a conversation page shows (pages hold
    # finished runs), while its existence does (the page total, a decision it answers). Finished runs count in full.
    runs = [{"runId": state.get("runId"), "active": True} if state.get("status") in run_status.RUN_ACTIVE else state
            for state in states]
    text = json.dumps({"conversationId": session.get("conversationId"), "forkFrom": session.get("forkFrom"),
                       "runs": runs}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


# Every loop that has not ended, of every agent (only read when a dispatched run waits for a decision).
live_loops = actions.live_loops


def summaries(location: store.Location, states: list[dict[str, Any]],
              agent: actions.Agent | None = None) -> list[dict[str, Any]]:
    """Run summaries with judgement values; loops are read only when a dispatched run waits for a decision."""
    if agent is None:
        loops = live_loops(location.agents_root) if actions.needs_loops(states) else []
        agent = actions.Agent(None, actions.ordered(states), loops)
    return [summary(state, agent) for state in states]


def summary(state: dict[str, Any], agent: actions.Agent) -> dict[str, Any]:
    return {**{key: state[key] for key in RUN_FIELDS if key in state},
            "judgement": contract.judgement(state, agent.loops, superseded=actions.superseded(state, agent)
                                            if state.get("status") == run_status.DECISION else False)}


def decision(state: dict[str, Any], agent: actions.Agent) -> dict[str, Any]:
    entry = actions.decision_entry(state, agent)
    return {key: entry[key] for key in ("runId", "decisionKind", "decisionScope", "details", "heldBy", "actions")}


def worker_loops(directory: Path) -> list[dict[str, Any]]:
    """This agent's own task loops (a worker's), each with its `loopId`."""
    loops = []
    for path in sorted(directory.glob("loops/*/state.json")):
        try:
            loop = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        loops.append({**loop, "loopId": loop.get("loopId") or path.parent.name})
    return loops


def build(location: store.Location, agent_id: str) -> tuple[dict[str, Any], bool]:
    if not AGENT_ID.fullmatch(agent_id):
        raise ContractError("invalid_agent_id", "agent id is invalid")
    directory = location.agents_root / agent_id
    states = list(run_states(directory))
    agent = actions.load(location.agents_root, agent_id, states)
    session = agent.session
    judged = summaries(location, states, agent)
    shown = [item for item in judged if item["judgement"]["active"] or item["judgement"]["decisionOpen"]]
    latest = judged[-1] if judged else None
    by_run = {state.get("runId"): state for state in states}
    for item in {id(value): value for value in [*shown, *([latest] if latest else [])]}.values():
        item["actions"] = actions.run_actions(by_run[item.get("runId")], agent)
    lifecycle = actions.lifecycle(agent)
    agent_actions = dict(lifecycle.pop("actions"))
    loops = worker_loops(directory)
    if loops:
        agent_actions["workerCommand"] = loop_commands.worker_command(loops)
    # Event cursors for every run a screen follows: the running ones and the latest.
    followed = {item["runId"]: item for item in [*shown, *([latest] if latest else [])] if item.get("runId")}
    for run_id, item in followed.items():
        item["events"] = events.sync(location, agent_id, run_id)
    body = {
        "agentId": agent_id,
        "session": {key: session[key] for key in SESSION_FIELDS if key in session} if session else None,
        "runs": shown,
        "decisions": [decision(state, agent) for state, item in zip(states, judged, strict=True)
                      if item["judgement"]["decisionOpen"]],
        "latestRun": latest,
        "eventCursor": {"runId": latest["runId"], **latest["events"]} if latest and latest.get("runId") else None,
        "runCount": len(states),
        # Unit E4: the timeline reads conversation pages under this basis and the earlier conversations directly.
        "historyBasis": history_basis(session, states),
        "conversations": conversations(states, session.get("conversationId") if isinstance(session, dict)
                                       and isinstance(session.get("conversationId"), str) else None),
        **lifecycle,
        "actions": agent_actions,
    }
    queue = queue_sends.agent_queue(location.runtime_root, agent_id, agent)
    if queue is not None:
        body["queue"] = queue
    return body, bool(shown) or bool(queue)


def publish(location: store.Location, agent_id: str, *, expected_revision: int | None = None) -> dict[str, Any]:
    path = location.path("agent", agent_id)
    return store.write(location, "agent", path, lambda: build(location, agent_id), expected_revision=expected_revision)
