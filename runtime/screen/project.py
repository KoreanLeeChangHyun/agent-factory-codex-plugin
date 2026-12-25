"""The `project` snapshot: the project's working owners and workflows (K10).

`workingOwners` lists the owner (Main) sessions working now (`owners.rooms.working_owners`). Workflows are the loops' own state files, summarized with the loop judgement values.

Each workflow carries its task's allowed actions (unit P9, K20): `canStop` and the `workerCommand` a Human instruction
to its worker applies, computed by `tasks.loop.commands`, the functions `loop.py stop-task`, `steer` and `revise` check.

Unit P10 adds the optional `requests` (K31): every queue-ledger input whose request has not ended, with its stage, the
actor that acts next, the reason and whether it stalled (`owners.queue.sends.requests`).

Unit P12 adds the optional `helpers` (K7: owner → helper → number, `tasks.helpers`) and `background` (the last
outcome of each background job, `owners.reports.snapshot`). The optional `owners` and `formerConductor` show what
an earlier version recorded, read-only (`owners.former_conductor`): the owner set per chat, and its designation,
never on. Both carry `readOnly: true` and no actions.

Unit 30 (마무리 플러그인) adds to each workflow what the extension read from the loop and its parent run to observe a
workflow and to run a Human decision on it (`agent-client.ts` `refreshWorkflows`, `workflowDecision`, `answerWorkflow`),
each only when it has a value: `createdAt`; `parent`, the Main run that started the loop (`agentId`, `runId`,
`statePath`, the binding `loop.py` takes as `AGENT_FACTORY_PARENT_STATE`, `conversationId`, `executionPolicy`), present
only when the loop's `parentStatePath` is that run's state file in this project; and `decisionQuestions`, each question
decision's `questionHash`, `taskId` and `runId`. Unit 30 lane 2 adds what a Human instruction to the loop's worker read
from the loop record (`applyWorkerCommand`, `stopWorkerTask`, `handoffWorker`): `taskIds`, the workflow's task IDs, and
`execution`, the loop's captured Work model, effort, approval policy, profile and execution policy.

helper-ux HP (2026-12-04): `parent` is always present, null when the loop has no Main run here (feature
`workflowParent`), so a reader tells "no parent" from "written by an older plugin". Each task's actions add `canRestart`
(`loop.py restart`, feature `taskRestart`). The optional `orphanQuestions` (feature `orphanQuestions`) lists the loops
that wait for a Human answer no chat can give, because the Main run that started them is gone: each with its loop,
worker, workflow and title, since when it waits, the reason and its actions (`canAnswer` blocked, `canClose` by
`loop.py close`, which keeps every record).

Performance H (2026-12-08): `background` changes at every background job (several times a minute) while nothing else
does, and each change rewrote the whole 0.9 MB snapshot. A job now leaves the `background` change mark; its outcome is
published in the small companion file `screen/project-background.json` (`publish_background`: kind
`project-background`, `jobs` as `background` gives them), and a rebuild that finds only `background` changed keeps the
snapshot (`store.COMPANION_FIELDS`). The snapshot's own `background` is then the value of its last write.

Single chat 2026-12-08 (retry): a workflow started with `loop.py start --retry-of` carries the optional `retryOf`
(`workAgentId`, `loopId`: the same Main's failed loop whose task it took over), and that failed workflow the optional
`retriedBy`, the loops that took it over, oldest first (`link_retries`). A chat counts such a failure as handed over.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from owners import former_conductor, reports as background_reports, rooms
from owners.queue import sends as queue_sends
from contracts import screen as contract
from screen import store
from screen.tasks import MANAGED_ID, read_record
from tasks import helpers as task_helpers
from tasks.loop import commands as loop_commands
from storage.errors import ContractError
from storage.files import safe_read_json


def loop_parent(agents_root: Path, loop: dict[str, Any], cache: dict[str, dict[str, Any] | None]) -> dict[str, Any] | None:
    """The Main run that started the loop, when its recorded parent state path is that run's state file here."""
    path = loop.get("parentStatePath")
    parts = path.split(os.sep) if isinstance(path, str) else []
    if len(parts) < 4 or parts[-3] != "runs" or parts[-1] != "state.json":
        return None
    agent_id, run_id = parts[-4], parts[-2]
    if not MANAGED_ID.match(agent_id) or not MANAGED_ID.match(run_id):
        return None
    own = agents_root / agent_id / "runs" / run_id / "state.json"
    # The same file, also when this process reaches the runtime through another spelling of its home (a link or a
    # remapped home; helper-ux HP L2: a writer that compared the text dropped every parent). The recorded text stays the
    # binding `loop.py` checks.
    if path != str(own):
        try:
            if not os.path.samefile(path, own):
                return None
        except OSError:
            return None
    if path not in cache:
        cache[path] = read_record(Path(path))
    parent = cache[path]
    if parent is None:
        return None
    return {"agentId": agent_id, "runId": run_id, "statePath": path, "conversationId": parent.get("conversationId"),
            **({"executionPolicy": parent["executionPolicy"]} if isinstance(parent.get("executionPolicy"), dict) else {})}


def decision_questions(loop: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each question decision's hash and binding, which an answer must repeat (`loop.py answer --response-json`)."""
    decisions = loop.get("decisions") if isinstance(loop.get("decisions"), dict) else {}
    return {key: {"questionHash": value["questionHash"],
                  "taskId": (value.get("taskBinding") if isinstance(value.get("taskBinding"), dict) else {}).get("taskId"),
                  "runId": value.get("runId")}
            for key, value in decisions.items() if isinstance(value, dict) and isinstance(value.get("questionHash"), str)}


def workflow(path: Path, loop: dict[str, Any], parents: dict[str, dict[str, Any] | None] | None = None) -> dict[str, Any]:
    tasks = [task for task in ((loop.get("workflow") or {}).get("tasks") or []) if isinstance(task, dict)]
    current = loop.get("currentChild") if isinstance(loop.get("currentChild"), dict) else None
    return {"loopId": loop.get("loopId") or path.parent.name, "workAgentId": path.parents[2].name,
            "verificationAgentId": loop.get("verificationAgentId"), "status": loop.get("status"),
            "judgement": contract.loop_judgement(loop), "workflowId": (loop.get("workflow") or {}).get("id"),
            "taskCount": len(tasks), "currentTaskId": loop.get("currentTaskId"),
            "currentChild": {key: current.get(key) for key in ("agentId", "runId", "role")} if current else None,
            "stateRevision": loop.get("stateRevision"), "updatedAt": loop.get("updatedAt"),
            "error": loop.get("error"), **_decision_fields(path, loop, {} if parents is None else parents)}


def loop_execution(loop: dict[str, Any]) -> dict[str, Any] | None:
    """The loop's captured settings a Human instruction to its worker reuses (`loop.py start` and its policy)."""
    execution = loop.get("execution") if isinstance(loop.get("execution"), dict) else None
    if execution is None:
        return None
    found: dict[str, Any] = {}
    models = (execution.get("agentModels") or {}).get("work") if isinstance(execution.get("agentModels"), dict) else None
    if isinstance(models, dict):
        found["agentModels"] = {"work": {key: models[key] for key in ("model", "reasoningEffort") if isinstance(models.get(key), str)}}
    permissions = (execution.get("agentPermissions") or {}).get("work") if isinstance(execution.get("agentPermissions"), dict) else None
    if isinstance(permissions, dict) and isinstance(permissions.get("humanApprovalPolicy"), str):
        found["agentPermissions"] = {"work": {"humanApprovalPolicy": permissions["humanApprovalPolicy"]}}
    if isinstance(execution.get("workProfile"), str):
        found["workProfile"] = execution["workProfile"]
    if isinstance(execution.get("executionPolicy"), dict):
        found["executionPolicy"] = execution["executionPolicy"]
    return found


def _decision_fields(path: Path, loop: dict[str, Any], parents: dict[str, dict[str, Any] | None]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    if isinstance(loop.get("createdAt"), str):
        found["createdAt"] = loop["createdAt"]
    tasks = [task.get("id") for task in ((loop.get("workflow") or {}).get("tasks") or []) if isinstance(task, dict)]
    if tasks:
        found["taskIds"] = [task for task in tasks if isinstance(task, str)]
    execution = loop_execution(loop)
    if execution is not None:
        found["execution"] = execution
    found["parent"] = loop_parent(path.parents[3], loop, parents)
    questions = decision_questions(loop)
    if questions:
        found["decisionQuestions"] = questions
    retry = loop.get("retryOf")
    if isinstance(retry, dict) and isinstance(retry.get("workAgentId"), str) and isinstance(retry.get("loopId"), str):
        found["retryOf"] = {"workAgentId": retry["workAgentId"], "loopId": retry["loopId"]}
    return found


def link_retries(workflows: list[dict[str, Any]]) -> None:
    """Give each failed workflow that another loop took over (`retryOf`, `loop.py start --retry-of`) its `retriedBy`:
    those loops, oldest first. Written only when there is one, from what the loops record, never inferred."""
    by_loop = {(entry["workAgentId"], entry["loopId"]): entry for entry in workflows}
    for entry in sorted(workflows, key=lambda item: (str(item.get("createdAt") or ""), item["loopId"])):
        retry = entry.get("retryOf")
        origin = by_loop.get((retry["workAgentId"], retry["loopId"])) if retry else None
        if origin is not None and origin is not entry:
            origin.setdefault("retriedBy", []).append({"workAgentId": entry["workAgentId"], "loopId": entry["loopId"]})


def orphan_questions(loops: list[tuple[Path, dict[str, Any]]], workflows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Loops waiting for a Human answer whose Main run is gone, so no chat shows or answers them (L4)."""
    from contracts import actions
    by_loop = {(entry["workAgentId"], entry["loopId"]): entry for entry in workflows}
    found = []
    for path, loop in loops:
        entry = by_loop.get((path.parents[2].name, loop["loopId"]))
        if entry is None or not entry["judgement"]["decisionOpen"] or entry.get("parent") is not None:
            continue
        recorded = loop.get("parentStatePath")
        parts = recorded.split(os.sep) if isinstance(recorded, str) else []
        workflow = loop.get("workflow") if isinstance(loop.get("workflow"), dict) else {}
        found.append({"loopId": entry["loopId"], "workAgentId": entry["workAgentId"], "workflowId": entry["workflowId"],
                      "title": workflow.get("title") if isinstance(workflow.get("title"), str) else None,
                      "mainAgentId": parts[-4] if len(parts) >= 4 and MANAGED_ID.match(parts[-4]) else None,
                      "since": entry.get("updatedAt"), "reason": "orphan_parent_missing",
                      "actions": {"canAnswer": actions.block("orphan_parent_missing"),
                                  "canClose": actions.verdict(loop_commands.close_reason(loop))}})
    return found


def build(location: store.Location) -> tuple[dict[str, Any], bool]:
    loops: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(location.agents_root.glob("*/loops/*/state.json")):
        try:
            loop = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        loops.append((path, {**loop, "loopId": loop.get("loopId") or path.parent.name}))
    by_worker: dict[str, list[dict[str, Any]]] = {}
    for path, loop in loops:
        by_worker.setdefault(path.parents[2].name, []).append(loop)
    workflows = []
    parents: dict[str, dict[str, Any] | None] = {}
    for path, loop in loops:
        try:
            entry = workflow(path, loop, parents)
            entry["actions"] = loop_commands.task_actions(loop, by_worker[path.parents[2].name])
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        workflows.append(entry)
    link_retries(workflows)
    working = rooms.working_owners(location.agents_root)
    body = {"workingOwners": working, "workflows": workflows, "orphanQuestions": orphan_questions(loops, workflows)}
    requests = queue_sends.requests(location.runtime_root, location.agents_root)
    if requests is not None:
        body["requests"] = requests
    numbers = task_helpers.loop_numbers(loop for _path, loop in loops)
    if numbers:
        body["helpers"] = numbers
    background = background_reports.snapshot(location.runtime_root)
    if background is not None:
        body["background"] = background
    owners = former_conductor.owners(location.runtime_root, location.agents_root)
    if owners is not None:
        body["owners"] = owners
    designated = former_conductor.designation(location.runtime_root, location.agents_root)
    if designated is not None:
        body["formerConductor"] = designated
    return body, (any(item["judgement"]["active"] for item in workflows) or any(item.get("active") for item in working)
                  or bool(requests))


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    return store.write(location, "project", location.path("project"), lambda: build(location),
                       expected_revision=expected_revision)


BACKGROUND = "project-background.json"
BACKGROUND_KIND = "project-background"


def background_path(location: store.Location) -> Path:
    return location.screen_root / BACKGROUND


def read_background(location: store.Location) -> dict[str, Any] | None:
    found = store.read(background_path(location))
    return found if found and found.get("kind") == BACKGROUND_KIND and isinstance(found.get("jobs"), dict) else None


def publish_background(location: store.Location) -> dict[str, Any]:
    """Write the background jobs' last outcomes to `project-background.json` when they changed (a companion file, not a
    snapshot kind: the project snapshot's header with its own `revision`, `freshUntil` null, and `jobs`)."""
    path = background_path(location)
    with store.locked(location, path):
        shown = read_background(location)
        jobs = background_reports.snapshot(location.runtime_root) or {}
        if shown is not None and store.same_json(shown["jobs"], jobs) \
                and all(shown.get(name) == value for name, value in (("schemaVersion", contract.SCHEMA_VERSIONS["project"]),
                                                                     ("projectId", location.project_id))):
            return {**shown, "unchanged": True}
        document = {**store.header(location, "project", store.revision_of(shown) + 1, fresh=False),
                    "kind": BACKGROUND_KIND, "jobs": jobs}
        document.pop("features", None)
        store.atomic_write_json(path, document, durable=False)
        return document
