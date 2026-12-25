"""The `tasks` snapshot: the project's task list, every brief with its tasks, runs and commands (unit 30, 마무리 플러그인).

Until now the extension built this list itself from the runtime records (`agent-client.ts` `readProjectTasks`): every
Work agent's loop states, the runs each task dispatched, their receipts, results and requests, and the Main request
that started them. The plugin now publishes the same projection so the extension can stop reading those records.

- `briefs`: one entry per workflow ID, in the shape of the extension's `ProjectTaskEntry` (`project-tasks.ts`
  `projectTaskEntry`, `projectTaskRun`, `projectTaskCommands`). A brief keeps its newest loop's task state; runs of its
  earlier loops stay in its tasks. Newest brief first.
- Each run's `result` is `{availability: recorded|missing|error}`; a recorded result carries `lead`, the report's
  beginning up to the end of the paragraph that holds its second prose paragraph and its first prose line, which is
  everything the extension's summary line and highlight read (`resultSummaryLine`, `resultHighlight`). `leadComplete`
  is false only when that beginning is longer than `LEAD_LIMIT` characters and was cut. An error carries its `error`
  code, which the extension localizes.
- Each run's `judgement` (helper screens HT, H1/H8) is `{active, ended, decisionOpen}` as the commands judge the run
  (`contracts.screen.judgement` over every loop of the project): a run left at `needs-human-decision` that no live loop
  holds any longer is ended, not an open question. The work tree, the flow graph and the chat helper column read their
  state from it instead of each spelling the run statuses.
- Each run's `origin` names the Main run whose request started it; `origins["<agent>/<run>"].request` is that run's
  request text once (the extension presents it: `historyPresentation`, background continuations hidden).
- The agents whose run state changes change this list (Work agents with loops and every agent with a listed run) are
  kept beside it in `screen/.tasks-followed`, a small file `screen.publish` reads to decide, without reading the list,
  whether an agent's change rewrites it (`follows`). Any loop state change rewrites it as well.

Reading is read-only: a loop that lost its driver is healed by `background.py heal`, never here.
"""
from __future__ import annotations

import functools
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from contracts import screen as contract
from contracts import status as run_status
from screen import store
from storage.errors import ContractError
from storage.files import atomic_write, reject_symlink

MANAGED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")  # runtime-records.ts MANAGED_ID
MESSAGE_REFERENCE = re.compile(r"message:([A-Za-z0-9][A-Za-z0-9_-]*)\Z")
LEAD_LIMIT = 16384
FOLLOWED = ".tasks-followed"
HANDOFF_TEXT_LIMIT = 2000
SAFE_INTEGER = 2 ** 53 - 1
_MISSING = object()
# JavaScript's whitespace (String.prototype.trim, RegExp \s), so the lead ends where the extension's split does.
_JS_SPACE = "\t\n\v\f\r              " \
            "    　﻿"
_PARAGRAPH_BREAK = re.compile(r"\r?\n[" + re.escape(_JS_SPACE) + r"]*\r?\n")
_LINE_BREAK = re.compile(r"\r?\n")
_HIGHLIGHT_SKIP = re.compile(r"(#{1,6}[" + re.escape(_JS_SPACE) + r"]|```|~~~|\||-{3,}\Z|>)")
_SUMMARY_SKIP = re.compile(r"(#{1,6}[" + re.escape(_JS_SPACE) + r"]|```|~~~|\||-{3,}\Z|\*{3,}\Z|_{3,}\Z)")


def _record(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _coalesce(*values: Any) -> Any:
    """JavaScript `a ?? b`: the first value that is neither missing nor null."""
    for value in values:
        if value is not None and value is not _MISSING:
            return value
    return None


def _truthy(value: Any) -> bool:
    """JavaScript truthiness (an empty list or object is true)."""
    if isinstance(value, (list, dict)):
        return True
    return bool(value) and value == value


def _integer(value: Any) -> bool:
    """JavaScript `Number.isInteger`."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _safe_integer(value: Any) -> bool:
    return _integer(value) and abs(value) <= SAFE_INTEGER


def _managed(value: Any) -> bool:
    return isinstance(value, str) and bool(MANAGED_ID.match(value))


def _js_string(value: Any) -> str:
    """JavaScript `String(value)` for the values runtime records hold."""
    if value is None or value is _MISSING:
        return "null" if value is None else "undefined"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return "[object Object]" if isinstance(value, dict) else ",".join(_js_string(item) for item in value)
    return str(value)


# ---------------------------------------------------------------------------------------------------- record files

def read_record(path: Path) -> dict[str, Any] | None:
    """A runtime JSON record, or None when it is missing, linked, unreadable or not an object."""
    try:
        reject_symlink(path)
        if not path.is_file():
            return None
        return _record(json.loads(path.read_bytes().decode("utf-8")))
    except (ContractError, OSError, ValueError):
        return None


def result_lead(text: str, limit: int = LEAD_LIMIT) -> tuple[str, bool]:
    """The report's beginning the extension's summary line and highlight read, and whether it is whole.

    It ends at a paragraph break (the extension splits paragraphs the same way), after the second paragraph with a
    prose line (the highlight reads the first two) and after the first prose line (the summary line), else at the end.
    """
    paragraphs, summary, start, cut = 0, False, 0, len(text)
    breaks = [(found.start(), found.end()) for found in _PARAGRAPH_BREAK.finditer(text)] + [(len(text), len(text))]
    for end, following in breaks:
        lines = [line.strip(_JS_SPACE) for line in _LINE_BREAK.split(text[start:end])]
        summary = summary or any(line and not _SUMMARY_SKIP.match(line) for line in lines)
        paragraphs += any(line and not _HIGHLIGHT_SKIP.match(line) for line in lines)
        if paragraphs >= 2 and summary:
            cut = end
            break
        start = following
    return (text[:cut], True) if cut <= limit else (text[:limit], False)


def _result(location: store.Location, run: dict[str, Any], agent_id: str, run_id: str) -> dict[str, Any] | None:
    path = run.get("resultPath")
    if not isinstance(path, str):
        return None
    expected = location.agents_root / agent_id / "runs" / run_id / "result.md"
    if os.path.abspath(path) != str(expected):
        return {"availability": "error", "error": "result_path_outside_scope"}
    try:
        os.lstat(expected)
    except FileNotFoundError:
        return {"availability": "missing"}
    except OSError:
        return {"availability": "error", "error": "result_unreadable"}
    if not os.path.isfile(expected) or os.path.islink(expected):
        return {"availability": "error", "error": "result_file_invalid"}
    try:
        text = expected.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return {"availability": "missing"}
    except OSError:
        return {"availability": "error", "error": "result_unreadable"}
    lead, complete = result_lead(text)
    return {"availability": "recorded", "lead": lead, "leadComplete": complete}


# ------------------------------------------------------------------------------- projections (project-tasks.ts)

def task_allocation(value: Any) -> dict[str, Any] | None:
    """Only the known allocation fields (`projectTaskAllocation`)."""
    allocation = _record(value)
    if not allocation or allocation.get("schemaVersion") != 1:
        return None

    def strings(record: Any, keys: Iterable[str]) -> dict[str, Any]:
        source = _record(record)
        return {key: source[key] for key in keys if source and isinstance(source.get(key), (str, bool))} if source else {}

    def listed(key: str, keys: tuple[str, ...]) -> list[dict[str, Any]]:
        items = allocation.get(key)
        return [strings(item, keys) for item in items] if isinstance(items, list) else []

    read_scope = allocation.get("readScope")
    return {"schemaVersion": 1, **strings(allocation, ("unitReason", "writeScopeReason", "parallelCandidate")),
            "profile": strings(allocation.get("profile"), ("id", "reason")),
            "session": strings(allocation.get("session"), ("strategy", "reason")),
            "readScope": [item for item in read_scope if isinstance(item, str)] if isinstance(read_scope, list) else [],
            "inputs": listed("inputs", ("source", "revision", "capturedAt", "confirmed")),
            "dependencies": listed("dependencies", ("taskId", "source", "revision", "capturedAt", "confirmed")),
            "sharedResources": listed("sharedResources", ("resource", "ownerTaskId", "confirmed", "evidence"))}


def task_handoffs(values: list[Any]) -> list[dict[str, Any]]:
    """Handoff facts for display (`projectTaskHandoffs`); authorization, evidence and bundle stay in the loop."""
    found = []
    for value in values:
        record = _record(value)
        if not record or not all(isinstance(record.get(key), str) for key in ("id", "fromAgentId", "toAgentId")):
            continue
        texts = {key: record[key][:HANDOFF_TEXT_LIMIT] for key in ("taskId", "fromProvider", "toProvider", "fromModel",
                                                                   "toModel", "reason", "actor", "createdAt", "toRunId")
                 if _text(record.get(key))}
        found.append({"id": record["id"], "fromAgentId": record["fromAgentId"], "toAgentId": record["toAgentId"], **texts})
    return found


def task_entry(state: dict[str, Any], work_agent_id: str | None = None, loop_id: str | None = None) -> dict[str, Any] | None:
    """One loop's brief (`projectTaskEntry`): the complete brief, private paths stay in the plugin."""
    workflow = _record(state.get("workflow"))
    if (not workflow or not _managed(workflow.get("id")) or not isinstance(workflow.get("title"), str)
            or not isinstance(workflow.get("tasks"), list)):
        return None
    parent = state["parentStatePath"].split(os.sep) if isinstance(state.get("parentStatePath"), str) else []
    main_agent_id = parent[-4] if len(parent) >= 4 else None
    contract = _record(state.get("contract"))
    task_mode = (_record(state.get("execution")) or {}).get("taskMode")
    tasks = []
    for value in workflow["tasks"]:
        task = _record(value)
        if not task or not isinstance(task.get("id"), str) or not isinstance(task.get("title"), str):
            continue
        work = _coalesce(task.get("workAgentId", _MISSING), state.get("workAgentId", _MISSING))
        verification = _coalesce(task.get("verificationAgentId", _MISSING), state.get("verificationAgentId", _MISSING))
        allocation = task_allocation(task.get("allocation"))
        item: dict[str, Any] = {"id": task["id"], "title": task["title"]}
        for key in ("description", "completionCriteria"):
            if isinstance(task.get(key), str):
                item[key] = task[key]
        if _safe_integer(task.get("userRevisionCount")):
            item["userRevisionCount"] = int(task["userRevisionCount"])
        if allocation:
            item["allocation"] = allocation
        if isinstance(task.get("workStatus"), str):
            item["workStatus"] = task["workStatus"]
        if _managed(work):
            item["workAgentId"] = work
        if _managed(verification):
            item["verificationAgentId"] = verification
        if _js_string(task_mode) in ("work", "plan-work"):
            item["verificationDisposition"] = "not-requested"
        elif (_truthy(state.get("humanSkip")) and task.get("verificationStatus") != "completed"
              and task.get("workStatus") == "completed"):
            item["verificationDisposition"] = "human-skipped"
        if isinstance(task.get("verificationStatus"), str):
            item["verificationStatus"] = task["verificationStatus"]
        tasks.append(item)
    entry: dict[str, Any] = {"id": workflow["id"], "title": workflow["title"]}
    if work_agent_id:
        entry["workAgentId"] = work_agent_id
    if loop_id:
        entry["loopId"] = loop_id
    if state.get("requestedBy") == "human":
        entry["requestedBy"] = "human"
    if _managed(state.get("latestWorkRunId")):
        entry["latestWorkRunId"] = state["latestWorkRunId"]
    if isinstance(state.get("handoffs"), list) and state["handoffs"]:
        entry["handoffs"] = task_handoffs(state["handoffs"])
    if isinstance(state.get("phase"), str):
        entry["phase"] = state["phase"]
    entry["status"] = state["status"] if isinstance(state.get("status"), str) else "unknown"
    entry["tasks"] = tasks
    for key in ("createdAt", "updatedAt"):
        if isinstance(state.get(key), str):
            entry[key] = state[key]
    if _managed(main_agent_id) and len(parent) >= 3 and parent[-3] == "runs":
        entry["mainAgentId"] = main_agent_id
    if contract and _text(contract.get("id")):
        entry["contract"] = {"id": contract["id"], **({"version": int(contract["version"])}
                                                      if _integer(contract.get("version")) else {})}
    return entry


def _receipt_findings(raw: list[Any]) -> list[dict[str, str]]:
    keys = ("id", "path", "location", "problem", "evidence", "correction")
    found = []
    for value in raw:
        finding = _record(value)
        if (not finding or any(not isinstance(finding.get(key), str) for key in keys)
                or not finding["id"] or not finding["problem"] or not finding["evidence"] or not finding["correction"]):
            continue
        found.append({key: finding[key] for key in keys})
    return found


def task_run(run: dict[str, Any], receipt: dict[str, Any] | None = None,
             expected_work_run_id: str | None = None) -> dict[str, Any]:
    """One task run's facts (`projectTaskRun`): receipts bound to the exact run and request only."""
    receipt = receipt or {}
    options = _record(run.get("executionOptions")) or {}
    binding = _record(run.get("taskBinding")) or {}
    tokens = _record(run.get("tokenUsage"))
    context_source = _record(run.get("contextUsage"))
    handoff = _record(run.get("handoffBinding"))
    error = _record(run.get("error")) or {}
    checks = _record(receipt.get("tests")) or {}
    # `run.receiptRequestHash ?? run.requestHash`, keeping a recorded null apart from a missing field.
    expected_value = run["receiptRequestHash"] if run.get("receiptRequestHash") is not None else run.get("requestHash", _MISSING)
    expected_hash = expected_value if isinstance(expected_value, str) else None
    bound_receipt = (run.get("role") == "work" and receipt.get("runId", _MISSING) == run.get("runId", _MISSING)
                     and receipt.get("requestHash", _MISSING) == expected_value
                     and _js_string(receipt.get("outcome", _MISSING)) in ("completed", "implemented"))
    verified_work_run_id = _coalesce(expected_work_run_id, run.get("verifiedWorkRunId", _MISSING))
    raw_findings = receipt.get("findings") if isinstance(receipt.get("findings"), list) else None
    findings = _receipt_findings(raw_findings) if raw_findings is not None else None
    bound_verification = (
        run.get("role") == "verification" and receipt.get("schemaVersion") == "0.1.0"
        and receipt.get("kind") == "verification-receipt" and receipt.get("runId", _MISSING) == run.get("runId", _MISSING)
        and isinstance(expected_hash, str) and len(expected_hash) > 0 and receipt.get("verifiedRequestHash") == expected_hash
        and isinstance(verified_work_run_id, str) and receipt.get("verifiedWorkRunId") == verified_work_run_id
        and ("verifiedWorkRunId" not in run or run["verifiedWorkRunId"] == verified_work_run_id)
        and findings is not None and len(findings) == len(raw_findings or [])
        and (len(findings) == 0 if receipt.get("decision") == "pass" else receipt.get("decision") == "fail" and len(findings) > 0))
    projected: dict[str, Any] = {"agentId": _js_string(run.get("agentId", _MISSING)),
                                 "runId": _js_string(run.get("runId", _MISSING)),
                                 "role": "verification" if run.get("role") == "verification" else "work",
                                 "status": run["status"] if isinstance(run.get("status"), str) else "unknown"}
    for key in ("parentRunId", "sessionId", "acceptedAt", "startedAt", "finishedAt", "updatedAt", "workProfile"):
        if _text(run.get(key)):
            projected[key] = run[key]
    for key in ("model", "reasoningEffort"):
        if isinstance(options.get(key), str):
            projected[key] = options[key]
    if isinstance(binding.get("description"), str):
        projected["instruction"] = binding["description"]
    if _text(run.get("provider")):
        projected["provider"] = run["provider"]
    if _integer(run.get("attempt")):
        projected["attempt"] = int(run["attempt"])
    if bound_receipt:
        summary: dict[str, Any] = {"outcome": _js_string(receipt.get("outcome"))}
        if isinstance(checks.get("run"), bool):
            summary["checksRun"] = checks["run"]
        if isinstance(checks.get("reason"), str):
            summary["checks"] = checks["reason"]
        if isinstance(receipt.get("changedPaths"), list):
            summary["changedPaths"] = [path for path in receipt["changedPaths"] if isinstance(path, str)]
        projected["receipt"] = summary
    if bound_verification:
        projected["verification"] = {"decision": receipt["decision"], "verifiedWorkRunId": str(verified_work_run_id),
                                     "findings": findings}
    if tokens is not None:
        projected["usage"] = {key: tokens[key] if _safe_integer(tokens.get(key)) and tokens[key] >= 0 else None
                              for key in ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")}
    if context_source is not None:
        projected["context"] = {key: context_source[key] for key in (
            "availability", "usedTokens", "contextWindowTokens", "usedPercent", "observedAt", "source", "estimated",
            "sessionId", "turnId") if key in context_source and (context_source[key] is None or (
                isinstance(context_source[key], (str, int, float, bool))))}
    if handoff is not None:
        projected["handoff"] = {**({"slot": handoff["slot"]} if isinstance(handoff.get("slot"), str) else {}),
                                **({"epoch": int(handoff["epoch"])} if _integer(handoff.get("epoch")) else {})}
    if isinstance(error.get("code"), str):
        projected["errorCode"] = error["code"]
    return projected


def task_commands(state: dict[str, Any], task: dict[str, Any], runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The commands one task's worker received, from the loop record (`projectTaskCommands`)."""
    ended = state.get("status") in run_status.ENDED
    first_work = next((run for run in runs if run.get("role") == "work"), None)
    sender = "human" if state.get("requestedBy") == "human" else "main" if isinstance(state.get("parentStatePath"), str) else None
    commands: list[dict[str, Any]] = []
    if isinstance(task.get("description"), str):
        command: dict[str, Any] = {"kind": "request", "text": task["description"]}
        if sender:
            command["sender"] = sender
        if isinstance(state.get("createdAt"), str):
            command["at"] = state["createdAt"]
        # Delivery is recorded only once a Work run exists; before that the request is accepted and waiting.
        command["status"] = "delivered" if first_work else "undelivered" if ended else "queued"
        if first_work:
            command["runId"] = first_work["runId"]
        commands.append(command)
    for value in state.get("steering") if isinstance(state.get("steering"), list) else []:
        item = _record(value)
        if not item or item.get("taskId") != task["id"] or not isinstance(item.get("message"), str):
            continue
        delivered = item.get("status") == "delivered"
        command = {"kind": "addition", "text": item["message"]}
        if item.get("actor") in ("human", "ai", "main"):
            command["sender"] = item["actor"]
        if isinstance(item.get("createdAt"), str):
            command["at"] = item["createdAt"]
        command["status"] = "delivered" if delivered else "undelivered" if ended else "queued"
        if delivered and isinstance(item.get("continuationRunId"), str):
            command["runId"] = item["continuationRunId"]
        commands.append(command)
    for value in state.get("userRevisions") if isinstance(state.get("userRevisions"), list) else []:
        item = _record(value)
        if not item or item.get("taskId") != task["id"] or not isinstance(item.get("message"), str):
            continue
        command = {"kind": "revision", "text": item["message"]}
        if _safe_integer(item.get("number")):
            command["number"] = int(item["number"])
        if _safe_integer(item.get("baseRequestRevision")):
            command["baseRevision"] = int(item["baseRequestRevision"])
        if item.get("actor") in ("human", "main"):
            command["sender"] = item["actor"]
        if _text(item.get("createdAt")):
            command["at"] = item["createdAt"]
        command["status"] = "delivered" if item.get("status") == "delivered" else "undelivered" if ended else "queued"
        if _text(item.get("continuationRunId")):
            command["runId"] = item["continuationRunId"]
        commands.append(command)

    def order(left: dict[str, Any], right: dict[str, Any]) -> int:
        if left["kind"] == "request":
            return -1
        if right["kind"] == "request":
            return 1
        if left.get("at") and right.get("at"):
            return (left["at"] > right["at"]) - (left["at"] < right["at"])
        return 0
    return sorted(commands, key=functools.cmp_to_key(order))


def _run_order(run: dict[str, Any]) -> tuple[str, str]:
    return (run.get("acceptedAt") or run.get("startedAt") or "", run["runId"])


# ----------------------------------------------------------------------------------------------------- the list

class _Reader:
    """One build's reads: every record file is read once."""

    def __init__(self, location: store.Location):
        self.location = location
        self.records: dict[Path, dict[str, Any] | None] = {}
        self.origins: dict[str, dict[str, Any] | None] = {}

    def record(self, path: Path) -> dict[str, Any] | None:
        if path not in self.records:
            self.records[path] = read_record(path)
        return self.records[path]

    def run(self, agent_id: str, run_id: str, name: str = "state.json") -> dict[str, Any] | None:
        return self.record(self.location.agents_root / agent_id / "runs" / run_id / name)

    def origin(self, run: dict[str, Any]) -> dict[str, str] | None:
        """The Main run whose request started this run, its request text kept once in `origins`."""
        agent_id, run_id = _text(run.get("parentAgentId")), _text(run.get("parentRunId"))
        if not _managed(agent_id) or not _managed(run_id):
            return None
        key = f"{agent_id}/{run_id}"
        if key not in self.origins:
            parent = self.run(agent_id, run_id)
            request = None
            if parent and parent.get("role") == "main" and parent.get("agentId") == agent_id and parent.get("runId") == run_id:
                path = self.location.agents_root / agent_id / "runs" / run_id / "request.md"
                try:
                    reject_symlink(path)
                    request = path.read_bytes().decode("utf-8", errors="replace")
                except (ContractError, OSError):
                    request = None
            self.origins[key] = {"agentId": agent_id, "runId": run_id, "request": request} if request is not None else None
        return {"agentId": agent_id, "runId": run_id} if self.origins[key] else None


def _task_runs(reader: _Reader, state: dict[str, Any], entry: dict[str, Any], task: dict[str, Any],
               followed: set[str], loops: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    workflow_tasks = (_record(state.get("workflow")) or {}).get("tasks") or []
    original = next((value for value in workflow_tasks if isinstance(value, dict) and value.get("id") == task["id"]), None) or {}
    sources: dict[str, dict[str, None]] = {}
    changes = [*(state.get("steering") if isinstance(state.get("steering"), list) else []),
               *(state.get("userRevisions") if isinstance(state.get("userRevisions"), list) else [])]
    for value in changes:
        change = _record(value) or {}
        reference = _text(change.get("authorizationReference"))
        message = MESSAGE_REFERENCE.match(reference) if reference else None
        continuation = _text(change.get("continuationRunId"))
        if change.get("taskId") != task["id"] or change.get("status") != "delivered" or not continuation or not message:
            continue
        sources.setdefault(continuation, {})[message.group(1)] = None
    references: dict[str, tuple[str, Any, Any]] = {}
    for role in ("work", "verification"):
        agent_id = _coalesce(original.get(role + "AgentId", _MISSING), state.get(role + "AgentId", _MISSING))
        run_id = original.get(role + "RunId")
        if isinstance(agent_id, str) and isinstance(run_id, str):
            references[f"{agent_id}/{run_id}"] = (role, agent_id, run_id)
    for value in state.get("dispatchHistory") if isinstance(state.get("dispatchHistory"), list) else []:
        item = _record(value)
        if (not item or item.get("workflowId") != entry["id"] or item.get("taskId") != task["id"]
                or _js_string(item.get("role", _MISSING)) not in ("work", "verification")):
            continue
        references[f"{_js_string(item.get('agentId', _MISSING))}/{_js_string(item.get('runId', _MISSING))}"] = (
            item["role"], item.get("agentId"), item.get("runId"))
    for value in state.get("userRevisions") if isinstance(state.get("userRevisions"), list) else []:
        item = _record(value)
        if not item or item.get("taskId") != task["id"] or not isinstance(item.get("previousRunId"), str):
            continue
        agent_id = _coalesce(item.get("agentId", _MISSING), original.get("workAgentId", _MISSING),
                             state.get("workAgentId", _MISSING))
        references[f"{_js_string(_MISSING if agent_id is None else agent_id)}/{item['previousRunId']}"] = (
            "work", agent_id, item["previousRunId"])
    runs = []
    for role, agent_id, run_id in references.values():
        if not _managed(agent_id) or not _managed(run_id):
            continue
        run = reader.run(agent_id, run_id)
        if not run or run.get("agentId") != agent_id or run.get("runId") != run_id or run.get("role") != role:
            continue
        binding = _record(run.get("taskBinding")) or {}
        if binding.get("workflowId") != entry["id"] or binding.get("taskId") != task["id"]:
            continue
        followed.add(agent_id)
        verified = run.get("verifiedWorkRunId") if role == "verification" and isinstance(run.get("verifiedWorkRunId"), str) else None
        projected = task_run(run, reader.run(agent_id, run_id, "receipt.json"), verified)
        projected["judgement"] = contract.judgement(run, [state] if loops is None else loops)
        source = _text(run.get("verifiedWorkRunId")) if role == "verification" else run_id
        messages = list(sources.get(source, {})) if source else []
        if messages:
            projected["sourceMessageIds"] = messages
        origin = reader.origin(run)
        if origin:
            projected["origin"] = origin
        result = _result(reader.location, run, agent_id, run_id)
        if result:
            projected["result"] = result
        request = reader.location.agents_root / agent_id / "runs" / run_id / "request.md"
        projected["request"] = {"availability": "recorded" if os.path.lexists(request) else "missing"}
        runs.append(projected)
    return sorted(runs, key=_run_order)


def _merge(known: dict[str, Any] | None, entry: dict[str, Any]) -> dict[str, Any]:
    """A brief keeps its newest task state; earlier loops' runs remain in its tasks."""
    newer = known if known and (known.get("updatedAt") or "") > (entry.get("updatedAt") or "") else entry
    older = known if newer is entry else entry
    tasks = {task["id"]: task for task in newer["tasks"]}
    for old in (older or {}).get("tasks", []):
        current = tasks.get(old["id"])
        if current is None:
            tasks[old["id"]] = old
            continue
        runs = {f"{run['agentId']}/{run['runId']}": run for run in [*old.get("runs", []), *current.get("runs", [])]}
        tasks[old["id"]] = {**current, "runs": sorted(runs.values(), key=_run_order)}
    return {**newer, "tasks": list(tasks.values())}


def loop_states(location: store.Location) -> Iterable[tuple[str, str, dict[str, Any]]]:
    """Every loop state of the project: (Work agent, loop ID, state), in name order."""
    try:
        agents = sorted(os.scandir(location.agents_root), key=lambda item: item.name)
    except OSError:
        return
    for agent in agents:
        if not agent.is_dir(follow_symlinks=False) or not MANAGED_ID.match(agent.name):
            continue
        loops = Path(agent.path) / "loops"
        if not loops.is_dir() or loops.is_symlink():
            continue
        for loop in sorted(os.scandir(loops), key=lambda item: item.name):
            if not loop.is_dir(follow_symlinks=False) or not MANAGED_ID.match(loop.name):
                continue
            state = read_record(Path(loop.path) / "state.json")
            if state is not None:
                yield agent.name, loop.name, state


def build(location: store.Location, followed: set[str] | None = None) -> tuple[dict[str, Any], bool]:
    """The snapshot body and whether it can change without a command (an active loop); `followed` collects the
    agents whose run changes change it."""
    reader = _Reader(location)
    latest: dict[str, dict[str, Any]] = {}
    followed = set() if followed is None else followed
    active = False
    states = list(loop_states(location))
    # A run's judgement weighs every loop: another live loop may still hold a run this loop no longer does.
    loops = [state for _agent, _loop, state in states]
    for agent_id, loop_id, state in states:
        followed.add(agent_id)
        entry = task_entry(state, agent_id, loop_id)
        if entry is None:
            continue
        active = active or state.get("status") == "active"
        for task in entry["tasks"]:
            runs = _task_runs(reader, state, entry, task, followed, loops)
            workspace = _record((_record(state.get("taskWorkspaces")) or {}).get(task["id"]))
            repositories = workspace.get("repositories") if workspace else None
            if isinstance(repositories, list):
                task["integration"] = [
                    {"repository": unit["repositoryRoot"],
                     **({"phase": unit["phase"]} if isinstance(unit.get("phase"), str) else {}),
                     **({"mergeCommit": unit["mergeCommit"]} if isinstance(unit.get("mergeCommit"), str) else {})}
                    for unit in repositories if isinstance(unit, dict) and isinstance(unit.get("repositoryRoot"), str)]
            task["runs"] = runs
            task["commands"] = task_commands(state, task, runs)
        latest[entry["id"]] = _merge(latest.get(entry["id"]), entry)
    briefs = sorted(sorted(latest.values(), key=lambda brief: brief["id"]),
                    key=lambda brief: brief.get("createdAt") or "", reverse=True)
    origins = {key: value for key, value in sorted(reader.origins.items()) if value}
    return {"briefs": briefs, "origins": origins}, active


def follows(location: store.Location, agents: Iterable[str]) -> bool:
    """Whether a state change of one of these agents can change the published list."""
    try:
        reject_symlink(location.screen_root / FOLLOWED)
        followed = set((location.screen_root / FOLLOWED).read_text(encoding="utf-8").split())
    except FileNotFoundError:
        return False  # No list was published yet: a loop change or `screen.py refresh` builds it.
    except (ContractError, OSError, UnicodeDecodeError):
        return True
    return bool(followed & set(agents))


# ------------------------------------------------------------------------------------------------ changing fields
# The run fields that change while nothing else does (performance D1, 2026-12-08): across 73 rebuilds in 4 minutes of
# live work only a running run's `updatedAt` (its heartbeat) changed, yet each change rewrote the whole 8.7 MB list.
# `tasks.json` is now written when anything else changes; the newer values of these fields are published in the small
# `tasks-live.json` beside it, and a reader merges them (`merged`): the merged list is the list a full write would give.
VOLATILE = ("updatedAt",)
LIVE = "tasks-live.json"
LIVE_KIND = "tasks-live"


def _task_run_lists(body: dict[str, Any]) -> Iterable[list[Any]]:
    for brief in body.get("briefs") or []:
        for task in (brief.get("tasks") or []) if isinstance(brief, dict) else []:
            if isinstance(task, dict) and isinstance(task.get("runs"), list):
                yield task["runs"]


def _run_key(run: dict[str, Any]) -> str:
    return f"{run.get('agentId')}/{run.get('runId')}"


def volatile(body: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Each listed run's changing fields; None when one run is listed with two different values (never expected)."""
    found: dict[str, dict[str, Any]] = {}
    for runs in _task_run_lists(body):
        for run in runs:
            if not isinstance(run, dict):
                continue
            fields = {name: run[name] for name in VOLATILE if name in run}
            if found.setdefault(_run_key(run), fields) != fields:
                return None
    return found


def stable(body: dict[str, Any]) -> dict[str, Any]:
    """The list without the changing fields (shallow copies; the body is not changed)."""
    def runs(items: list[Any]) -> list[Any]:
        return [{name: value for name, value in run.items() if name not in VOLATILE} if isinstance(run, dict) else run
                for run in items]

    def task(item: Any) -> Any:
        return {**item, "runs": runs(item["runs"])} if isinstance(item, dict) and isinstance(item.get("runs"), list) else item

    def brief(item: Any) -> Any:
        return {**item, "tasks": [task(entry) for entry in item["tasks"]]} \
            if isinstance(item, dict) and isinstance(item.get("tasks"), list) else item

    return {**body, "briefs": [brief(item) for item in body.get("briefs") or []]}


def merged(document: dict[str, Any], live: dict[str, Any] | None) -> dict[str, Any]:
    """The task list a reader shows: `tasks.json` with the newer changing fields of `tasks-live.json` when that names
    this revision as its base (the extension's `ScreenClient.tasks` merges the same way)."""
    if not live or live.get("kind") != LIVE_KIND or live.get("base") != document.get("revision") \
            or not isinstance(live.get("runs"), dict) or not isinstance(live.get("fields"), list):
        return document
    names, newer = [name for name in live["fields"] if isinstance(name, str)], live["runs"]

    def run(item: Any) -> Any:
        fields = newer.get(_run_key(item)) if isinstance(item, dict) else None
        if not isinstance(fields, dict):
            return item
        kept = {name: value for name, value in item.items() if name not in names or name in fields}
        return {**kept, **{name: fields[name] for name in names if name in fields}}

    def task(item: Any) -> Any:
        return {**item, "runs": [run(entry) for entry in item["runs"]]} \
            if isinstance(item, dict) and isinstance(item.get("runs"), list) else item

    def brief(item: Any) -> Any:
        return {**item, "tasks": [task(entry) for entry in item["tasks"]]} \
            if isinstance(item, dict) and isinstance(item.get("tasks"), list) else item

    return {**document, "briefs": [brief(item) for item in document.get("briefs") or []],
            **({"freshUntil": live["freshUntil"]} if "freshUntil" in live else {})}


def read_live(location: store.Location) -> dict[str, Any] | None:
    found = store.read(location.screen_root / LIVE)
    return found if found and found.get("kind") == LIVE_KIND else None


def stale(location: store.Location, now=None, headers: store.SnapshotHeaders | None = None) -> bool:
    """`store.stale` of the task list as a reader sees it: its freshness is the live file's while that names it.
    With `headers` only the list's header fields are read (`store.SnapshotHeaders`); they decide alone."""
    shown = headers.read(location.path("tasks")) if headers is not None else store.read(location.path("tasks"))
    if shown is None or contract.compatibility(shown) != "current" or contract.missing_features(shown):
        return True
    return store.stale(merged(shown, read_live(location)), now)


def _keeps(location: store.Location, shown: dict[str, Any] | None, body: dict[str, Any]) -> bool:
    """Whether the published list differs from the rebuilt one in the changing fields only."""
    if shown is None or contract.compatibility(shown) != "current" or contract.missing_features(shown):
        return False
    if not store.same_header(location, "tasks", shown):  # Another plugin version's equal list is kept (performance H).
        return False
    published = {name: value for name, value in shown.items() if name not in contract.HEADER and name != "features"}
    return store.same_json(stable(published), stable(body))


def _publish_live(location: store.Location, base: int, runs: dict[str, Any], fresh: bool) -> None:
    """Write `tasks-live.json` when its base, values or freshness change (`store.unchanged`'s freshness rule)."""
    path = location.screen_root / LIVE
    shown = read_live(location)
    body = {"base": base, "fields": list(VOLATILE), "runs": runs}
    now = datetime.now(timezone.utc)
    seconds = contract.FRESH_SECONDS["tasks"]
    head = store.header(location, "tasks", 0, fresh=fresh, generated=now)
    if shown is not None and all(shown.get(name) == head.get(name) for name in ("schemaVersion", "projectId")) \
            and store.same_json({name: shown.get(name) for name in body}, body):
        until = store.parse_timestamp(shown.get("freshUntil"))
        if (until is not None and until - now >= timedelta(seconds=seconds / 2)) if fresh else shown.get("freshUntil") is None:
            return
    document = {**body, **head, "kind": LIVE_KIND, "revision": store.revision_of(shown) + 1}
    document.pop("features", None)
    store.atomic_write_json(path, document, durable=False)


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    """Rebuild the list; write `tasks.json` when more than its runs' changing fields changed, else only `tasks-live.json`
    (whose base is then the published revision). Both are written under the list's lock."""
    followed: set[str] = set()
    path = location.path("tasks")
    with store.locked(location, path):
        shown = store.read(path)
        current = store.revision_of(shown)
        if expected_revision is not None and expected_revision != current:
            raise ContractError("screen_revision_stale",
                                f"snapshot is at revision {current}, not the expected {expected_revision}")
        body, fresh = build(location, followed)
        values = volatile(body)
        if values is not None and _keeps(location, shown, body):
            published = volatile({name: value for name, value in shown.items() if name == "briefs"}) or {}
            _publish_live(location, current, {key: fields for key, fields in values.items() if published.get(key) != fields},
                          fresh)
            document = {**shown, "unchanged": True}
        else:
            document = store.put(location, "tasks", path, body, fresh, current + 1)
            _publish_live(location, document["revision"], {}, fresh)
    listed = "".join(f"{agent}\n" for agent in sorted(followed)).encode()
    try:
        reject_symlink(location.screen_root / FOLLOWED)
        same = (location.screen_root / FOLLOWED).read_bytes() == listed
    except (ContractError, OSError):
        same = False
    if not same:
        atomic_write(location.screen_root / FOLLOWED, listed)
    return document
