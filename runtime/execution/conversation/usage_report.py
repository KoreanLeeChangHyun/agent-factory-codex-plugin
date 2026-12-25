"""`exec.py conversation-usage`: one conversation's tokens and cost by answer, by helper and in total.

Claude Code's `/cost` shows a session's tokens and cost; a chat here is the owner's conversation and the helpers it
started (design-main-chat 32.4). Every number is what the runs recorded (`execution.usage`): a run that reported
nothing adds nothing, and a provider that reports no cost leaves cost unknown, never zero.
"""
from __future__ import annotations

import contextlib
import os
from typing import Any

from execution.usage import EXTRA_FIELDS, FIELDS, dispatched_usage, sum_runs

SHOWN = (*FIELDS, *EXTRA_FIELDS, "costReports", "costBasis", "reports")


def shown(usage: Any, provider: Any) -> dict[str, Any]:
    usage = usage if isinstance(usage, dict) else {}
    return {**{key: usage.get(key) for key in SHOWN}, "provider": provider if isinstance(provider, str) else None}


def report(runtime, args) -> dict[str, Any]:
    root = runtime.resolve_project_root(args.project_root)
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    session: dict[str, Any] = {}
    with contextlib.suppress(runtime.ContractError, OSError, ValueError):
        session = runtime.safe_read_json(runtime.session_file(root, args.agent)) or {}
    conversation = getattr(args, "conversation", None) or session.get("conversationId")
    runs = [state for state in runtime.iter_run_states(root, args.agent)
            if isinstance(state.get("runId"), str) and (conversation is None or state.get("conversationId") == conversation)]
    parents = {os.path.realpath(state["statePath"]) for state in runs if isinstance(state.get("statePath"), str)}
    helpers: dict[str, Any] = {}
    helper_runs: list[Any] = []
    agents = runtime.agent_root(root, create=False)
    for path in sorted(agents.glob("*/loops/*/state.json")) if agents.is_dir() else []:
        loop = None
        with contextlib.suppress(runtime.ContractError, OSError, ValueError):
            loop = runtime.safe_read_json(path)
        parent = loop.get("parentStatePath") if isinstance(loop, dict) else None
        if not isinstance(parent, str) or os.path.realpath(parent) not in parents:
            continue
        usages = dispatched_usage(loop, lambda agent, run: runtime.find_run(root, agent, run))
        helper_runs.extend(usages)
        helpers[f"{path.parents[2].name}/{loop.get('loopId') or path.parent.name}"] = sum_runs(usages)
    return {"schemaVersion": 1, "kind": "conversation-usage", "agentId": args.agent, "conversationId": conversation,
            "answers": {state["runId"]: shown(state.get("tokenUsage"), state.get("provider")) for state in runs},
            "helpers": helpers,
            "total": sum_runs([state.get("tokenUsage") for state in runs] + helper_runs)}
