"""Run and session projections the extension reads instead of the run records (refactoring unit 30, lane 2).

`agent-client.ts` opened an agent's `session.json` and its runs' state, request, result and record files itself. The
plugin now prints what it read from them (`screen.py runs`, `screen.py find-runs`); the extension opens none of them.

`screen.py runs` answers, for what it is asked:
- `runs[]` (`--run AGENT/RUN`): the run's fields (`run`, the `RUN_FIELDS` below) or `found: false`. With `--card`, a
  run's card evidence (`card`: the receipt and verification bound to the exact run and request, its error message and
  its report's beginning, as `projectTaskRun` and the summary line read them); with `--request` and `--result` the
  request and report texts; with `--files` the record files the run has (`files`: name and path) and with `--loop` the
  task loop a run's task belongs to (`loop`, the fields the request view shows).
- `latest{}` (`--latest AGENT`): the agent's newest run that has a status, among its newest 100 runs, in the same shape.
- `sessions{}` (`--session AGENT`): the agent's session fields, with `compactedContext` when its last compaction belongs
  to the current provider session.
- `loops[]` (`--loop-state WORKER/LOOP`): a task loop's state file path (the task record list opens it).
- `revisions{}`: each named agent's snapshot revision, read after the pending change marks were published and before
  the records. The answer about an agent stays current while its snapshot keeps that revision and no change mark of
  it waits (every session and run state write leaves one, `storage.screen_changes`).

`screen.py find-runs` finds the runs whose requests carry a message reference (`--message`, the queue's older
identities) or continue an owner run as its engine report (`--report-parent`), among the Main sessions of one chat
(`--main`: the primary and its `-cN` sessions) or of the project.

Reading is read-only apart from publishing the pending marks, as `screen.py refresh` does.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from screen import agent as agent_snapshot, publish, store
from screen.tasks import MANAGED_ID, read_record, result_lead, task_run
from storage.errors import ContractError
from storage import paths as runtime_paths
from storage.files import AGENT_ID, reject_symlink

# Run state fields the extension reads, copied as they are; `executionOptions` and `dispatchTuple` are narrowed below.
RUN_FIELDS = tuple(dict.fromkeys(agent_snapshot.RUN_FIELDS + (
    "verifiedWorkRunId", "conversationId", "contextUsage", "sessionId", "workingDirectory", "resultPath",
    "requestHash", "receiptRequestHash", "executionPolicy", "humanApprovalPolicy", "taskWorkspace")))
SESSION_FIELDS = tuple(dict.fromkeys(agent_snapshot.SESSION_FIELDS + ("agentId", "updatedAt", "sessionId")))
# The record files of a run a task's record list opens, in the order it lists them.
RECORD_FILES = ("request.md", "state.json", "events.jsonl", "result.md", "receipt.json")
LATEST_WINDOW = 100
REQUEST_LIMIT = 8 * 1024 * 1024
REPORT_MARKER = "[Engine workflow result — not a new Human request]"


def _record(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _pair(value: str) -> tuple[str, str]:
    agent_id, _, item = value.partition("/")
    if not AGENT_ID.fullmatch(agent_id) or not MANAGED_ID.match(item):
        raise ContractError("invalid_arguments", f"expected AGENT/ID: {value}")
    return agent_id, item


def run_fields(state: dict[str, Any]) -> dict[str, Any]:
    """The run fields the extension reads (`RUN_FIELDS`), the model settings and the dispatch's task binding."""
    fields = {key: state[key] for key in RUN_FIELDS if key in state}
    options = _record(state.get("executionOptions"))
    if options is not None:
        fields["executionOptions"] = {key: options[key] for key in ("model", "reasoningEffort") if key in options}
    dispatch = _record(state.get("dispatchTuple"))
    if dispatch is not None and "taskBinding" in dispatch:
        fields["dispatchTuple"] = {"taskBinding": dispatch["taskBinding"]}
    return fields


def run_state(location: store.Location, agent_id: str, run_id: str) -> dict[str, Any] | None:
    """The run's readable state. The extension checks the agent and run it names where it relies on them."""
    return read_record(location.agents_root / agent_id / "runs" / run_id / "state.json")


def _names(state: dict[str, Any], agent_id: str, run_id: str) -> bool:
    return state.get("agentId") == agent_id and state.get("runId") == run_id


def card(location: store.Location, state: dict[str, Any]) -> dict[str, Any]:
    """A run's card evidence: what `projectTaskRun` binds of its receipt, its error and its report's beginning. The
    state must name its own agent and run (`runCardEvidence`): another run's receipt or report is never attached."""
    agent_id, run_id = state["agentId"], state["runId"]
    found: dict[str, Any] = {}
    receipt = read_record(location.agents_root / agent_id / "runs" / run_id / "receipt.json")
    projected = task_run(state, receipt)
    expected = state["receiptRequestHash"] if state.get("receiptRequestHash") is not None else state.get("requestHash")
    if projected.get("receipt") and isinstance(expected, str) and expected:
        found["receipt"] = projected["receipt"]
    if projected.get("verification"):
        found["verification"] = projected["verification"]
    error = _record(state.get("error")) or {}
    if isinstance(error.get("message"), str):
        found["error"] = error["message"]
    if isinstance(state.get("resultPath"), str):
        result = result_text(location, state)
        found["result"] = ({"availability": "recorded", "lead": result_lead(result["text"])[0]}
                           if result["availability"] == "recorded" else {"availability": result["availability"]})
    return found


def _text_file(path: Path, limit: int | None = None) -> dict[str, Any]:
    try:
        # No link anywhere on the way (`checkManagedComponents`): a linked run folder is not this run's.
        runtime_paths.inspect(path, missing=True)
        reject_symlink(path)
        if not path.is_file():
            return {"availability": "missing"}
        if limit is not None and path.stat().st_size > limit:
            return {"availability": "error", "error": "document_too_large"}
        return {"availability": "recorded", "text": path.read_bytes().decode("utf-8", errors="replace")}
    except FileNotFoundError:
        return {"availability": "missing"}
    except (ContractError, OSError, ValueError):
        return {"availability": "error", "error": "document_unreadable"}


def result_text(location: store.Location, state: dict[str, Any]) -> dict[str, Any]:
    """The run's report when its recorded result path is its own `result.md` (`readManagedResult`)."""
    path = state.get("resultPath")
    expected = location.agents_root / state["agentId"] / "runs" / state["runId"] / "result.md"
    if not isinstance(path, str):
        return {"availability": "missing"}
    if os.path.abspath(path) != str(expected):
        return {"availability": "error", "error": "result_path_outside_scope"}
    return _text_file(expected)


def files(location: store.Location, agent_id: str, run_id: str) -> list[dict[str, str]]:
    directory = location.agents_root / agent_id / "runs" / run_id
    found = []
    for name in RECORD_FILES:
        try:
            # No link anywhere on the way (`checkManagedComponents`): a linked folder's files are never this run's.
            if runtime_paths.inspect(directory / name, missing=True) is None:
                continue
        except ValueError as error:
            raise ContractError("run_record_invalid", f"run record path is unsafe: {agent_id}/{run_id}/{name}") from error
        found.append({"name": name, "path": str(directory / name)})
    return found


def _loops(location: store.Location, agent_id: str | None = None) -> Iterable[tuple[str, str, dict[str, Any]]]:
    pattern = f"{agent_id}/loops/*/state.json" if agent_id else "*/loops/*/state.json"
    for path in sorted(location.agents_root.glob(pattern)):
        loop = read_record(path)
        if loop is not None:
            yield path.parents[2].name, path.parent.name, loop


def _parent_agent(loop: dict[str, Any]) -> str | None:
    parts = loop.get("parentStatePath").split(os.sep) if isinstance(loop.get("parentStatePath"), str) else []
    return parts[-4] if len(parts) >= 4 and parts[-3] == "runs" else None


def request_loop(location: store.Location, state: dict[str, Any]) -> dict[str, Any] | None:
    """The task loop the run's task binding names: the run's own agent's first, else a loop of the same Main."""
    binding = _record(state.get("taskBinding")) or _record((_record(state.get("dispatchTuple")) or {}).get("taskBinding")) or {}
    workflow_id, task_id = binding.get("workflowId"), binding.get("taskId")

    def matches(loop: dict[str, Any]) -> bool:
        workflow = _record(loop.get("workflow")) or {}
        tasks = workflow.get("tasks") if isinstance(workflow.get("tasks"), list) else []
        return workflow.get("id") == workflow_id and any((_record(task) or {}).get("id") == task_id for task in tasks)

    agent_id = state["agentId"]
    found = next(((worker, loop_id, loop) for worker, loop_id, loop in _loops(location, agent_id) if matches(loop)), None)
    if found is None and isinstance(workflow_id, str) and workflow_id and isinstance(task_id, str) and task_id:
        parent = state.get("parentAgentId")
        found = next(((worker, loop_id, loop) for worker, loop_id, loop in _loops(location)
                      if worker != agent_id and matches(loop) and (not parent or _parent_agent(loop) == parent)), None)
    if found is None:
        return None
    worker, loop_id, loop = found
    return {"workAgentId": worker, "loopId": loop_id,
            **{key: loop[key] for key in ("dispatchHistory", "userRevisions", "steering") if isinstance(loop.get(key), list)}}


def latest_state(location: store.Location, agent_id: str) -> tuple[str, dict[str, Any]] | None:
    """The newest run folder with a status among the agent's newest runs, and its state (`latestRunInfo` without a run)."""
    runs = location.agents_root / agent_id / "runs"
    try:
        names = sorted((item.name for item in runs.iterdir() if item.is_dir() and not item.is_symlink()
                        and MANAGED_ID.match(item.name)), reverse=True)
    except FileNotFoundError:
        return None
    for name in names[:LATEST_WINDOW]:
        state = run_state(location, agent_id, name)
        if state and isinstance(state.get("status"), str) and state["status"]:
            return name, state
    return None


def session(location: store.Location, agent_id: str) -> dict[str, Any] | None:
    value = read_record(location.agents_root / agent_id / "session.json")
    if value is None:
        return None
    fields = {key: value[key] for key in SESSION_FIELDS if key in value}
    tree = _record(value.get("worktree"))
    if tree is not None:
        fields["worktree"] = {key: tree[key] for key in ("phase", "path") if key in tree}
    compaction = _record(value.get("lastCompaction"))
    after = _record((compaction or {}).get("after")) or {}
    if compaction and compaction.get("sessionId") == value.get("sessionId") and isinstance(compaction.get("compactedAt"), str):
        fields["compactedContext"] = {"compactedAt": compaction["compactedAt"],
                                      **{key: after[key] for key in ("usedTokens", "contextWindowTokens") if key in after}}
    return fields


def revisions(location: store.Location, agents: Iterable[str]) -> dict[str, int | None]:
    """Each agent's snapshot revision now (an agent without a snapshot gets one first)."""
    found: dict[str, int | None] = {}
    for agent_id in sorted(set(agents)):
        revision = store.revision_of(store.read(location.path("agent", agent_id)))
        if not revision and (location.agents_root / agent_id).is_dir():
            revision = store.revision_of(agent_snapshot.publish(location, agent_id))
        found[agent_id] = revision or None
    return found


def _entry(location: store.Location, agent_id: str, run_id: str, state: dict[str, Any] | None, *, with_card: bool,
           request: bool, result: bool, with_files: bool, loop: bool) -> dict[str, Any]:
    """One run: its state's fields (`found`) and what was asked. The request, report and record files are the run
    folder's own, read whether or not its state is readable; the card and task loop need a state naming this run."""
    directory = location.agents_root / agent_id / "runs" / run_id
    # `resultFile`: where the run writes its own report, which its live display does not show as an activity.
    entry: dict[str, Any] = {"found": state is not None, "resultFile": str(directory / "result.md")}
    if state is not None:
        entry["run"] = run_fields(state)
        if with_card and _names(state, agent_id, run_id):
            entry["card"] = card(location, state)
        if loop:
            entry["loop"] = request_loop(location, {**state, "agentId": agent_id}) if _names(state, agent_id, run_id) else None
    if request:
        entry["request"] = _text_file(directory / "request.md")
    if result:
        entry["result"] = {**_text_file(directory / "result.md"), "path": str(directory / "result.md")}
    if with_files:
        entry["files"] = files(location, agent_id, run_id)
    return entry


def runs(project_root, *, runs_asked: Iterable[str] = (), latest: Iterable[str] = (), sessions: Iterable[str] = (),
         loop_states: Iterable[str] = (), with_card: bool = False, request: bool = False, result: bool = False,
         with_files: bool = False, loop: bool = False) -> dict[str, Any]:
    location = store.locate(project_root)
    pairs = [_pair(value) for value in runs_asked]
    loops = [_pair(value) for value in loop_states]
    latest, sessions = list(latest), list(sessions)
    for agent_id in [*latest, *sessions]:
        if not AGENT_ID.fullmatch(agent_id):
            raise ContractError("invalid_arguments", f"agent id is invalid: {agent_id}")
    publish.publish_changes(project_root)
    named = revisions(location, [agent_id for agent_id, _run in pairs] + latest + sessions)
    options = {"with_card": with_card, "request": request, "result": result, "with_files": with_files, "loop": loop}
    found_runs = [{"agentId": agent_id, "runId": run_id, **_entry(location, agent_id, run_id, run_state(location, agent_id, run_id),
                                                                  **options)}
                  for agent_id, run_id in pairs]
    latest_runs = {}
    for agent_id in latest:
        newest = latest_state(location, agent_id)
        latest_runs[agent_id] = {"runId": newest[0], **_entry(location, agent_id, *newest, **options)} if newest else {"found": False}
    found_sessions = {}
    for agent_id in sessions:
        value = session(location, agent_id)
        found_sessions[agent_id] = {"found": True, "session": value} if value is not None else {"found": False}
    found_loops = []
    for worker, loop_id in loops:
        path = location.agents_root / worker / "loops" / loop_id / "state.json"
        found_loops.append({"workAgentId": worker, "loopId": loop_id, "found": path.is_file(), "statePath": str(path)})
    return {"schemaVersion": 1, "kind": "screen-runs", "revisions": named, "runs": found_runs, "latest": latest_runs,
            "sessions": found_sessions, "loops": found_loops}


def _run_names(location: store.Location, agent_id: str) -> list[str]:
    runs = location.agents_root / agent_id / "runs"
    try:
        return [name for name in store.run_folders(runs) if MANAGED_ID.match(name)]
    except FileNotFoundError:
        return []


# The message references an index keeps per request: the only form a queue reference takes (`message:<id>`).
_REFERENCE = re.compile(r"\[Message reference: ([A-Za-z0-9][A-Za-z0-9_-]*); receivedAt:")
_REFERENCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
REQUEST_INDEX = ".request-index.json"


def _request_facts(directory: Path, agent_id: str, run_id: str) -> dict[str, Any]:
    """What a search needs from one run: whether its record is readable and names it (`ok`), the message references its
    request carries (`refs`) and the run an engine report in it continues (`parent`)."""
    request = _text_file(directory / "request.md", REQUEST_LIMIT)
    state = read_record(directory / "state.json")
    text = request.get("text") or ""
    parent = None
    marker, _, rest = text.partition("\n")
    if marker == REPORT_MARKER:
        try:
            value = json.loads(rest.split("\n", 1)[0]).get("parentRunId")
        except (ValueError, AttributeError):
            value = None
        parent = value if isinstance(value, str) else None
    return {"ok": state is not None and state.get("agentId") == agent_id and state.get("runId") == run_id
            and request.get("text") is not None,
            "refs": sorted(set(_REFERENCE.findall(text))), "parent": parent}


class _Requests:
    """The request facts of the searched runs, from the index while a run's request and state are unchanged."""

    def __init__(self, location: store.Location, agents: list[str]):
        self.location, self.agents, self.visited = location, set(agents), set()
        self.index = store.RecordIndex(location, REQUEST_INDEX) if store.index_chain_safe(location) else None
        if self.index is not None and not self.index.usable:
            self.index = None
        self.linked: dict[str, bool] = {}

    def _linked(self, agent_id: str) -> bool:
        """A linked agent or runs folder: its files are read as they are (`_text_file` refuses the link)."""
        if agent_id not in self.linked:
            folder = self.location.agents_root / agent_id
            self.linked[agent_id] = os.path.islink(folder) or os.path.islink(folder / "runs")
        return self.linked[agent_id]

    def facts(self, agent_id: str, run_id: str) -> dict[str, Any]:
        directory = self.location.agents_root / agent_id / "runs" / run_id
        key = f"{agent_id}/{run_id}"
        self.visited.add(key)
        if self.index is None or self._linked(agent_id):
            return _request_facts(directory, agent_id, run_id)
        try:
            stamps = [store.file_stamp(directory / "request.md"), store.file_stamp(directory / "state.json")]
        except OSError:
            return _request_facts(directory, agent_id, run_id)
        known = self.index.entry(key)
        if known is not None and known.get("stamps") == stamps and isinstance(known.get("facts"), dict):
            self.index.kept[key] = known
            return known["facts"]
        at = time.time_ns()
        facts = _request_facts(directory, agent_id, run_id)
        self.index.keep(key, {"at": at, "stamps": stamps, "facts": facts}, stamps)
        return facts

    def save(self, listed: dict[str, list[str]]) -> None:
        """Keep the entries of the agents not searched and of the searched agents' runs that still exist."""
        if self.index is None:
            return
        kept = self.index.kept
        for key, entry in self.index.known.items():
            agent_id, _, run_id = key.partition("/")
            if key in kept:
                continue
            if agent_id not in self.agents or (run_id in listed.get(agent_id, ()) and key not in self.visited):
                kept[key] = entry
        self.index.save()


def find_runs(project_root, *, agents: Iterable[str] = (), messages: Iterable[str] = (),
              report_parents: Iterable[str] = ()) -> dict[str, Any]:
    """The runs of these Main sessions, searched in the order given (the client's session list), whose requests carry
    the message references (the first run wins) or are the engine reports continuing the given runs (the latest wins).
    A run searched for a message reference must have a readable state naming it and a request: an unreadable record is
    no proof that the message was never accepted (`messageAcceptances`).

    Each run's facts come from the request index (`screen/.request-index.json`, performance D1) while its request and
    state files are unchanged; a message reference of another form than the queue's IDs reads the requests again."""
    location = store.locate(project_root)
    agents, messages, wanted = list(agents), list(messages), set(report_parents)
    for agent_id in agents:
        if not AGENT_ID.fullmatch(agent_id):
            raise ContractError("invalid_arguments", f"agent id is invalid: {agent_id}")
    if not all(_REFERENCE_ID.match(message_id) for message_id in messages):
        return _find_runs_read(location, agents, messages, wanted)
    requests = _Requests(location, agents)
    found_messages: dict[str, dict[str, str]] = {}
    found_reports: dict[str, dict[str, str]] = {}
    listed: dict[str, list[str]] = {}
    # A report starts after the run it continues, and run IDs begin with their UTC start time: older runs are skipped.
    earliest = min(wanted) if wanted and all(_timed(run_id) for run_id in wanted) else None
    for agent_id in agents:
        listed[agent_id] = names = _run_names(location, agent_id)
        for run_id in names:
            searching_messages = [item for item in messages if item not in found_messages]
            searching_reports = wanted and (earliest is None or run_id > earliest)
            if not searching_messages and not searching_reports:
                continue
            facts = requests.facts(agent_id, run_id)
            if searching_messages and not facts["ok"]:
                requests.save(listed)
                raise ContractError("run_record_invalid", f"run record is unreadable or names another run: {agent_id}/{run_id}")
            refs = set(facts["refs"])
            for message_id in searching_messages:
                if message_id in refs:
                    found_messages[message_id] = {"agentId": agent_id, "runId": run_id}
            if searching_reports and facts["parent"] in wanted:
                found_reports[facts["parent"]] = {"agentId": agent_id, "runId": run_id}
    requests.save(listed)
    return {"schemaVersion": 1, "kind": "screen-found-runs", "messages": found_messages, "reports": found_reports}


def _find_runs_read(location: store.Location, agents: list[str], messages: list[str], wanted: set[str]) -> dict[str, Any]:
    """`find_runs` reading every searched request (a message reference the index does not keep)."""
    found_messages: dict[str, dict[str, str]] = {}
    found_reports: dict[str, dict[str, str]] = {}
    earliest = min(wanted) if wanted and all(_timed(run_id) for run_id in wanted) else None
    for agent_id in agents:
        for run_id in _run_names(location, agent_id):
            directory = location.agents_root / agent_id / "runs" / run_id
            searching_messages = [item for item in messages if item not in found_messages]
            searching_reports = wanted and (earliest is None or run_id > earliest)
            if not searching_messages and not searching_reports:
                continue
            request = _text_file(directory / "request.md", REQUEST_LIMIT)
            if searching_messages:
                state = read_record(directory / "state.json")
                if state is None or state.get("agentId") != agent_id or state.get("runId") != run_id or request.get("text") is None:
                    raise ContractError("run_record_invalid", f"run record is unreadable or names another run: {agent_id}/{run_id}")
            text = request.get("text") or ""
            for message_id in searching_messages:
                if f"[Message reference: {message_id}; receivedAt:" in text:
                    found_messages[message_id] = {"agentId": agent_id, "runId": run_id}
            if searching_reports:
                marker, _, rest = text.partition("\n")
                if marker != REPORT_MARKER:
                    continue
                try:
                    parent = json.loads(rest.split("\n", 1)[0]).get("parentRunId")
                except (ValueError, AttributeError):
                    continue
                if isinstance(parent, str) and parent in wanted:
                    found_reports[parent] = {"agentId": agent_id, "runId": run_id}
    return {"schemaVersion": 1, "kind": "screen-found-runs", "messages": found_messages, "reports": found_reports}


def _timed(run_id: str) -> bool:
    return run_id.startswith("run-") and len(run_id) > 13 and run_id[4:12].isdigit() and run_id[12] == "T" and run_id[13:14].isdigit()
