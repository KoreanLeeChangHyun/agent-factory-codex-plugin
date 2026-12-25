"""Result reports, background continuation and the background job runner (refactoring unit P12, K6, K8, K19).

The extension host decided which finished work to report to the owner session, wrote the report text and dispatch ID,
and kept the delivery record in its workspace state (`chat-panel-manager.ts` `reportWorkflowResults`,
`continueBackgroundWork`). The plugin now decides and puts each report on the queue ledger
(`owners.queue.sends`) for the session that dispatched the work; the ledger holds it while that session runs,
answers or applies a Goal control, and the take that sends it uses the ledger's batch dispatch ID.

- workflow report: a loop that is no longer `active`, whose parent Main run belongs to its session's current
  conversation. One report per completion event (`workflow_event`: loop, status, latest Work and Verification runs,
  the pending decision's identity), under `dispatch-report-<sha256 of the event>-1`, the ID the extension used.
- background continuation: a settled child run with a task mode other than `direct`, dispatched by a Main session in
  its current conversation and not owned by a loop (loops report themselves), under
  `dispatch-child-<sha256 of [owner, agent, run, status]>`, the ID the extension used.
- A report the runtime already accepted under that ID (a run state with the same `dispatchId`) is not queued again,
  and the ledger accepts one input per ID. The first `reports` run of a project records the events that already
  exist as seen and queues none, so installing this never replays the history.

`run` executes one background job (`heal`, `sweep`, `reports`, `reservations`) under the project lease
`background/.lease`: a second caller while one runs gets `busy` and changes nothing. Every job is idempotent, so a
repeated call does only what is still due. The outcome of each job is kept in `background/state.json` and shown by
the project snapshot (`background`). No process stays behind: the caller's timer decides when to call again.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from owners import rooms
from owners import reservations
from owners.queue import sends as queue_sends
from contracts import status as run_status
from storage import screen_changes
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write_json, ensure_directory, file_lock, find_project_anchor, safe_read_json
from tasks.loop import maintenance

FOLDER = "background"
JOBS = ("heal", "sweep", "reports", "reservations")
SCHEMA_VERSION = 1
WORKFLOW_MARKER = "[Engine workflow result — not a new Human request]"
CHILD_MARKER = "[Background workflow continuation — not a new Human request]"
# The report guidance the owner session follows (the extension's common/request-envelope.ts, unchanged text).
REPORT_STATUS = ("Your status is this report's: completed once you reported the outcome, even a failure or "
                 "cancellation; failed only if you could not report it.")
RELAY = ("Report the performer's result exactly as reported: outcome, changed paths, checks, evidence, limitations and "
         "open questions, with a link to it. Do not review implementation or rerun tests. Do not compare it with "
         "criteria of your own. ")
FOLLOW_THROUGH = ("Then continue the request's plan in this turn: start its next dependent step with this result as a "
                  "Reference, or send the performer's own reported failure, blocker or unfinished part back to it once "
                  "(loop.py revise --actor main, or one retry on the work profile). Stop for the Human only for a "
                  "Human-owned decision, missing input or credential, a performer's question, or a second failure of "
                  "the same step; report progress against the plan. ")
WORKFLOW_REPORT_GUIDANCE = ("Reference index only. The engine owns execution. Read omitted task and run details from "
                            "statePath. " + RELAY + FOLLOW_THROUGH + "Distinguish work, Verification, integration, "
                            "preservation, cleanup and blockers; Goal completion alone is not a pass. Never restart "
                            "this loop or grant approval. " + REPORT_STATUS)
CHILD_REPORT_RULES = ("The engine owns transitions inside a loop; do not reconcile or advance a running loop or "
                      "automatically grant approval. Report the captured route's stage or result, failures and "
                      "required input; work or Goal completion is not a Verification pass. Preserve IDs and pending "
                      "user questions. Record terminal tasks and evidence in bound Main progress. ")
HELPER = ("If you started this helper yourself while working directly (direct mode), do not relay it: check its "
          "result as you would your own work, send gaps back to it or fix them yourself, and answer the Human once "
          "with the integrated result when every part is done; while other helpers still run, end with a one-line "
          "progress note. Otherwise: ")
CHILD_REPORT_GUIDANCE = ("Use installed exec.py with agentId and runId to read needed state/result/receipt records. "
                         + HELPER + RELAY + FOLLOW_THROUGH + CHILD_REPORT_RULES + REPORT_STATUS)
WORKFLOW_DECISION_GUIDANCE = ("pendingDecision.question is the performer's question. In the Main conversation, relay "
                              "it to the Human exactly as asked, without rewording, shortening or adding to it, and "
                              "without inventing an approval request. Preserve loop/decision IDs; relay the Human's "
                              "answer verbatim only after it is received.")
# The child report's index: the run's identity, outcome and record paths (no activity, timing or model details).
CHILD_FIELDS = ("agentId", "runId", "status", "role", "taskMode", "parentAgentId", "parentRunId", "decisionKind",
                "error", "goalError", "statePath", "resultPath", "receiptPath", "requestPath")
BINDING_FIELDS = ("workflowId", "taskId", "title", "taskListFile", "taskListPath", "requestFile", "requestPath",
                  "requestRevision", "contract")
TASK_FIELDS = ("id", "title", "workStatus", "verificationStatus", "workAgentId", "workRunId", "verificationAgentId",
               "verificationRunId", "requestPath", "requestRevision")


def stringify(value: Any) -> str:
    """JSON text as the extension's JSON.stringify wrote it."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(text: str, length: int = 32) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def now_text(clock: Callable[[], float]) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat().replace("+00:00", "Z")


# -- what is reported -------------------------------------------------------------------------------------------------

def workflow_event(loop: Mapping[str, Any]) -> str:
    """A loop's completion event. Error wording and field order are not new events; a new terminal run is."""
    decision = (loop.get("decisions") or {}).get(loop.get("pendingDecisionId")) if isinstance(loop.get("decisions"), Mapping) else None
    decision = decision if isinstance(decision, Mapping) else {}
    return stringify([loop.get("loopId"), loop.get("status"), loop.get("latestWorkRunId"),
                      loop.get("latestVerificationRunId"), decision.get("id"), decision.get("questionHash"),
                      decision.get("status")])


def workflow_context(loop: Mapping[str, Any], session: str, parent_run: str) -> dict[str, Any]:
    """The report's reference index; the full record stays at `statePath`."""
    workflow = loop.get("workflow") if isinstance(loop.get("workflow"), Mapping) else {}
    tasks = [{key: task[key] for key in TASK_FIELDS if task.get(key) is not None}
             for task in workflow.get("tasks") or [] if isinstance(task, Mapping)]
    decisions = loop.get("decisions") if isinstance(loop.get("decisions"), Mapping) else {}
    value = {"loopId": loop.get("loopId"), "status": loop.get("status"), "phase": loop.get("phase"),
             "statePath": loop.get("statePath"), "parentAgentId": session, "parentRunId": parent_run,
             "workAgentId": loop.get("workAgentId"), "verificationAgentId": loop.get("verificationAgentId"),
             "workflow": {"id": workflow.get("id"), "title": workflow.get("title"), "tasks": tasks},
             "latestWorkRunId": loop.get("latestWorkRunId"), "latestVerificationRunId": loop.get("latestVerificationRunId"),
             "terminalReason": loop.get("terminalReason"), "controlPlaneError": loop.get("controlPlaneError"),
             "pendingDecision": decisions.get(loop.get("pendingDecisionId"))}
    return {key: item for key, item in value.items() if item is not None}


def workflow_message(loop: Mapping[str, Any], session: str, parent_run: str) -> str:
    context = workflow_context(loop, session, parent_run)
    guidance = WORKFLOW_REPORT_GUIDANCE + ("\n" + WORKFLOW_DECISION_GUIDANCE if context.get("pendingDecision") else "")
    return f"{WORKFLOW_MARKER}\n{stringify(context)}\n{guidance}"


def child_context(state: Mapping[str, Any]) -> dict[str, Any]:
    value = {key: state.get(key) for key in CHILD_FIELDS if state.get(key) is not None}
    binding = state.get("taskBinding")
    if isinstance(binding, Mapping):
        value["taskBinding"] = {key: binding[key] for key in BINDING_FIELDS if key in binding}
    return value


def child_message(state: Mapping[str, Any]) -> str:
    return f"{CHILD_MARKER}\n{stringify(child_context(state))}\n{CHILD_REPORT_GUIDANCE}"


class Project:
    """Cached reads of one project's sessions and runs during one job."""

    def __init__(self, agents_root: Path):
        self.agents_root = Path(agents_root)
        self.sessions: dict[str, dict[str, Any] | None] = {}
        self.dispatches: dict[str, set[str]] = {}

    def read(self, path: Path) -> dict[str, Any] | None:
        if path.is_symlink():
            return None
        try:
            value = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def main_session(self, agent_id: str) -> dict[str, Any] | None:
        if agent_id not in self.sessions:
            session = self.read(self.agents_root / agent_id / "session.json") if AGENT_ID.fullmatch(agent_id or "") else None
            self.sessions[agent_id] = session if session and session.get("role") == "main" else None
        return self.sessions[agent_id]

    def current(self, session: str, parent_run: Mapping[str, Any] | None) -> bool:
        """Whether a parent Main run belongs to its session's current conversation."""
        found = self.main_session(session)
        return bool(found) and parent_run is not None and parent_run.get("conversationId") == found.get("conversationId")

    def accepted(self, session: str, dispatch_id: str) -> bool:
        if session not in self.dispatches:
            self.dispatches[session] = {str(state.get("dispatchId")) for path in
                                        sorted((self.agents_root / session / "runs").glob("*/state.json"))
                                        if (state := self.read(path)) and state.get("dispatchId")}
        return dispatch_id in self.dispatches[session]


def due_reports(agents_root: Path, observed: dict[str, str], seen: dict[str, int]) -> list[dict[str, Any]]:
    """Every report that is due and not yet observed. `observed` maps a report key to its event digest; `seen` maps a
    settled run's state path to its modification time, so an unchanged settled run is not read again."""
    project, due, loop_members = Project(agents_root), [], set()
    for _agent, loop_id, _path, loop in maintenance.loops(agents_root):
        for role in ("workAgentId", "verificationAgentId"):
            loop_members.add(loop.get(role))
        for task in ((loop.get("workflow") or {}).get("tasks") or []) if isinstance(loop.get("workflow"), Mapping) else []:
            if isinstance(task, Mapping):
                loop_members.update((task.get("workAgentId"), task.get("verificationAgentId")))
        if loop.get("status") == "active":
            continue
        found = maintenance.parent_state(agents_root, loop)
        if not found:
            continue
        session, parent_run = found[0].parts[-4], found[0].parts[-2]
        if not project.current(session, found[1]):
            continue
        event = workflow_event(loop)
        key = f"workflow:{session}:{loop_id}"
        if observed.get(key) == digest(event):
            continue
        due.append({"key": key, "kind": "workflow", "session": session, "event": digest(event),
                    "dispatchId": f"dispatch-report-{digest(event)}-1", "loopId": loop_id,
                    "text": lambda loop=loop, session=session, parent_run=parent_run:
                        workflow_message(loop, session, parent_run)})
    settled: dict[str, int] = {}
    for path in sorted(Path(agents_root).glob("*/runs/*/state.json")):
        relative = path.relative_to(agents_root).as_posix()
        try:
            modified = path.stat().st_mtime_ns
        except OSError:
            continue
        if seen.get(relative) == modified:
            settled[relative] = modified
            continue
        state = project.read(path)
        if state is None or state.get("status") not in run_status.RUN_TERMINAL:
            continue
        settled[relative] = modified
        session, agent_id = state.get("parentAgentId"), path.parents[2].name
        if (not isinstance(session, str) or state.get("taskMode") in (None, "direct") or agent_id in loop_members
                or not project.main_session(session)):
            continue
        parent_id = state.get("parentRunId")
        parent_run = project.read(Path(agents_root) / session / "runs" / parent_id / "state.json") \
            if isinstance(parent_id, str) and AGENT_ID.fullmatch(parent_id) else None
        if not project.current(session, parent_run):
            continue
        identity = stringify([rooms.primary_of(session), agent_id, state.get("runId"), state.get("status")])
        key = f"child:{agent_id}/{state.get('runId')}"
        if observed.get(key) == digest(identity):
            continue
        due.append({"key": key, "kind": "child", "session": session, "event": digest(identity),
                    "dispatchId": f"dispatch-child-{digest(identity)}", "runId": state.get("runId"), "agentId": agent_id,
                    "text": lambda state=state: child_message(state)})
    seen.clear()
    seen.update(settled)
    for item in due:
        item["accepted"] = project.accepted(item["session"], item["dispatchId"])
    return due


def reports_job(binding: Mapping[str, Any], record: dict[str, Any], clock: Callable[[], float]) -> dict[str, Any]:
    agents_root = Path(binding["agentsRoot"])
    memory = record.setdefault("reports", {})
    observed, seen = memory.setdefault("observed", {}), memory.setdefault("seen", {})
    due = due_reports(agents_root, observed, seen)
    if not memory.get("initialized"):
        # The first run records what already exists; it never replays the project's history.
        for item in due:
            observed[item["key"]] = item["event"]
        memory["initialized"] = now_text(clock)
        return {"baseline": len(due), "queued": [], "accepted": []}
    queued, accepted = [], []
    ledger = queue_sends.Ledger.for_project(binding["projectRoot"], runtime_home=binding["home"],
                                            project_id=binding["projectId"])
    try:
        for item in due:
            if item["accepted"]:
                accepted.append(item["dispatchId"])
            else:
                entry = ledger.enqueue(item["session"], {"dispatchId": item["dispatchId"], "text": item["text"](),
                                                         "execution": {"taskMode": "direct",
                                                                       "deliveryId": item["dispatchId"]}})
                queued.append({"agentId": item["session"], "dispatchId": item["dispatchId"], "kind": item["kind"],
                               "deduplicated": entry.get("deduplicated", False)})
            observed[item["key"]] = item["event"]
    finally:
        ledger.close()
    return {"queued": queued, "accepted": accepted}


# -- the background jobs ----------------------------------------------------------------------------------------------

def loops_job(command: str, binding: Mapping[str, Any], record: dict[str, Any], clock: Callable[[], float],
              loop_runner: Callable[..., subprocess.CompletedProcess]) -> dict[str, Any]:
    agents_root = Path(binding["agentsRoot"])
    if command == "heal":
        last = record.setdefault("heals", {})
        targets = maintenance.heal_targets(agents_root, last, clock())
        current = {f"{agent}/{loop}" for agent, loop, _path, _state in maintenance.loops(agents_root)}
        for key in [key for key in last if key not in current]:
            del last[key]
    else:
        targets = maintenance.sweep_targets(agents_root)
    results = []
    for target in targets:
        if command == "heal":
            record["heals"][target["key"]] = clock()
        document = maintenance.run_loop_command(command, binding, target, agents_root, runner=loop_runner)
        error = document.get("error") if document.get("kind") == "error" else None
        results.append({"workAgentId": target["workAgentId"], "loopId": target["loopId"], "from": target["status"],
                        **({"error": error} if error else {"to": document.get("status")}),
                        **({"swept": bool(document.get("swept"))} if command == "sweep" and not error else {})})
    summary = {"targets": len(targets), "loops": results}
    if command == "sweep":
        summary["swept"] = sum(1 for item in results if item.get("swept"))
    else:
        summary["healed"] = sum(1 for item in results if not item.get("error") and item.get("to") != item["from"])
    return summary


def reservations_job(binding: Mapping[str, Any], record: dict[str, Any], clock: Callable[[], float]) -> dict[str, Any]:
    ledger = queue_sends.Ledger.for_project(binding["projectRoot"], runtime_home=binding["home"],
                                            project_id=binding["projectId"])
    try:
        return reservations.start_due(Path(binding["runtimeRoot"]), ledger.enqueue,
                                      datetime.fromtimestamp(clock(), timezone.utc))
    finally:
        ledger.close()


def folder(runtime_root: Path) -> Path:
    return Path(runtime_root) / FOLDER


def read_record(runtime_root: Path) -> dict[str, Any]:
    path = folder(runtime_root) / "state.json"
    if not path.is_file() or path.is_symlink():
        return {"schemaVersion": SCHEMA_VERSION, "jobs": {}}
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return {"schemaVersion": SCHEMA_VERSION, "jobs": {}}
    return value if isinstance(value, dict) and isinstance(value.get("jobs"), dict) else {"schemaVersion": SCHEMA_VERSION, "jobs": {}}


def run(binding: Mapping[str, Any], job: str, *, clock: Callable[[], float] = time.time,
        loop_runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict[str, Any]:
    """Run one background job under the project lease; a concurrent caller gets `busy`."""
    if job not in JOBS:
        raise ContractError("background_job_invalid", f"background job is one of {', '.join(JOBS)}")
    runtime_root = Path(binding["runtimeRoot"])
    directory = folder(runtime_root)
    ensure_directory(directory, find_project_anchor(directory))
    started = now_text(clock)
    try:
        with file_lock(directory / ".lease", blocking=False):
            record = read_record(runtime_root)
            if job in ("heal", "sweep"):
                outcome = loops_job(job, binding, record, clock, loop_runner)
            elif job == "reports":
                outcome = reports_job(binding, record, clock)
            else:
                outcome = reservations_job(binding, record, clock)
            summary = {"lastRunAt": started, "finishedAt": now_text(clock), "pid": os.getpid(),
                       "outcome": {key: (len(value) if isinstance(value, list) else value)
                                   for key, value in outcome.items() if key not in ("loops",)}}
            record["schemaVersion"] = SCHEMA_VERSION
            record["jobs"][job] = summary
            atomic_write_json(directory / "state.json", record)
    except ContractError as error:
        if error.code != "lock_busy":
            raise
        return {"kind": "background", "schemaVersion": SCHEMA_VERSION, "job": job, "status": "busy", "startedAt": started}
    # Only the job's own outcome changed here; what a job changes besides it (loop states, ledger rows) leaves its own
    # marks. The outcome goes to the project snapshot's companion file (performance H), not a whole project rewrite.
    screen_changes.mark(runtime_root, screen_changes.BACKGROUND)
    return {"kind": "background", "schemaVersion": SCHEMA_VERSION, "job": job, "status": "done", "startedAt": started,
            "finishedAt": summary["finishedAt"], **outcome}


def snapshot(runtime_root: Path) -> dict[str, Any] | None:
    """The project snapshot's optional `background`: the last outcome of each job that ran."""
    jobs = read_record(runtime_root).get("jobs") or {}
    return {name: jobs[name] for name in JOBS if isinstance(jobs.get(name), dict)} or None
