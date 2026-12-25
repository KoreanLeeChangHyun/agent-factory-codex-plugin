"""Helpers (보조자) of an owner session and their numbers (refactoring unit P12, K7).

The extension found a Main's children by reading its shell commands (`child-agent-references.ts`) and numbered them
in its own memory (`modules/chat/helper-numbers.ts`). The plugin answers both from the run and loop records:

- children: the runs whose state names the owner as `parentAgentId`, latest run per child agent.
- numbers: helpers are named by their number among their owner's helpers (보조자 1, 보조자 2). They are counted in the
  order of their first dispatch, so a number is never reused, and every screen that reads the same loops shows the same
  name. Within one dispatch the Work helper comes before its verifier. An unrecorded time sorts after every recorded
  one; ties break by role and then helper ID in plain code-unit order.
"""
from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write, reject_symlink, safe_read_json
from tasks.loop import maintenance

# The `background.py helpers` document's version: the background documents' `owners.reports.SCHEMA_VERSION`, kept
# here so the read does not load the jobs' modules.
SCHEMA_VERSION = 1
CHILD_FIELDS = ("agentId", "runId", "status", "role", "taskMode", "workProfile", "parentAgentId", "parentRunId",
                "acceptedAt", "finishedAt", "updatedAt")


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _first(left: tuple[str | None, int], right: tuple[str | None, int]) -> bool:
    """Whether `left` (time, rank) comes before `right`."""
    if left[0] != right[0]:
        return right[0] is None if left[0] is None or right[0] is None else left[0] < right[0]
    return left[1] < right[1]


def numbers(calls: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """owner agent ID → helper agent ID → 1-based number, from calls `{owner, helper, at?, rank?}`."""
    first: dict[str, dict[str, tuple[str | None, int]]] = {}
    for call in calls:
        owner, helper = _text(call.get("owner")), _text(call.get("helper"))
        if not owner or not helper or owner == helper:
            continue
        helpers = first.setdefault(owner, {})
        candidate = (_text(call.get("at")), int(call.get("rank") or 0))
        known = helpers.get(helper)
        if known is None or _first(candidate, known):
            helpers[helper] = candidate

    def order(item: tuple[str, tuple[str | None, int]]):
        (helper, (at, rank)) = item
        return (at is None, at or "", rank, helper)

    return {owner: {helper: index + 1 for index, (helper, _) in enumerate(sorted(helpers.items(), key=order))}
            for owner, helpers in first.items()}


def loop_calls(owner: str | None, at: str | None, loop: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The helper calls one loop records: its Work and Verification agents and each task's."""
    if not owner:
        return []
    helpers: dict[str, int] = {}

    def add(value: Any, rank: int) -> None:
        helper = _text(value)
        if helper:
            helpers[helper] = min(helpers.get(helper, rank), rank)

    add(loop.get("workAgentId"), 0)
    add(loop.get("verificationAgentId"), 1)
    workflow = loop.get("workflow") if isinstance(loop.get("workflow"), Mapping) else {}
    for task in workflow.get("tasks") or []:
        if isinstance(task, Mapping):
            add(task.get("workAgentId"), 0)
            add(task.get("verificationAgentId"), 1)
    return [{"owner": owner, "helper": helper, "rank": rank, **({"at": at} if at else {})}
            for helper, rank in helpers.items()]


def owner_of(loop: Mapping[str, Any]) -> str | None:
    """The owner session that started a loop: the agent of its parent Main run."""
    parent = loop.get("parentStatePath")
    if isinstance(parent, str) and parent:
        parts = Path(parent).parts
        if len(parts) >= 4 and parts[-3] == "runs" and AGENT_ID.fullmatch(parts[-4]):
            return parts[-4]
    return _text(loop.get("parentAgentId"))


def _loop_facts(loop: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The helper calls of one loop record, dated by its dispatch (else its creation)."""
    return loop_calls(owner_of(loop), _text(loop.get("dispatchedAt")) or _text(loop.get("createdAt")), loop)


def loop_numbers(loops: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Helper numbers of every owner, from loop records already read."""
    return numbers(call for loop in loops for call in _loop_facts(loop))


# ------------------------------------------------------------------------------------------------------ record index
# `background.py helpers` is called for every chat; it read every loop and run state of the project on each call
# (performance N, 2026-12-08). The facts it takes from each record (a loop's helper calls, a run's child row) are kept
# in `<runtimeRoot>/.helpers-index.json` with the identity of the file they were read from, and only records whose
# file changed are read again. The index is a hint, never state:
# - an entry is used only while its file has the same `lstat` identity (type, device, inode, size, modification and
#   change times) and was last changed well before it was read (`RACY_NS`), so a change in the same file-time tick
#   as the read cannot leave an unchanged identity behind;
# - the whole index is dropped when the records the reader applies to every read change (migration and relocation),
#   and it is not used when a link lies between the filesystem root and the agents folder (every read would fail);
# - a missing, unreadable or foreign index is rebuilt, and one that cannot be written is derived again next call.

INDEX_FILE = ".helpers-index.json"
INDEX_VERSION = 1
# A file changed less than this before its facts were read is read again next time (file times are coarser than the
# clock that dates the read).
RACY_NS = 2_000_000_000
_RECORDS = ("migration.json", "migration-pending.json", "relocation.json")


def _stamp(info: os.stat_result) -> list[int]:
    return [stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _stamp_of(path: str | Path) -> list[int] | None:
    try:
        return _stamp(os.lstat(path))
    except (FileNotFoundError, NotADirectoryError):
        return None


class RecordIndex:
    """The facts taken from each loop and run record, keyed by `<kind>/<agent>/<id>`, for one call."""

    def __init__(self, agents_root: Path):
        self.agents_root = Path(agents_root)
        self.path: Path | None = None
        self.at = time.time_ns()
        self.known: dict[str, Any] = {}
        self.kept: dict[str, Any] = {}
        self.kinds: set[str] = set()
        runtime = self.agents_root.parent
        try:
            runtime_paths.inspect(self.agents_root)
            self.context = json.dumps({"agentsRoot": str(self.agents_root),
                                       "records": {name: _stamp_of(runtime / name) for name in _RECORDS}},
                                      sort_keys=True)
        except (OSError, ValueError):
            return
        self.path = runtime / INDEX_FILE
        try:
            reject_symlink(self.path)
            stored = json.loads(self.path.read_bytes().decode("utf-8"))
        except (ContractError, OSError, ValueError):
            stored = None
        if (isinstance(stored, dict) and stored.get("schemaVersion") == INDEX_VERSION
                and stored.get("context") == self.context and isinstance(stored.get("entries"), dict)):
            self.known = stored["entries"]

    def facts(self, kind: str, agent_id: str, record_id: str, path: str, info: os.stat_result,
              derive: Callable[[dict[str, Any]], Any]) -> Any:
        """`derive(state)` of the record, from the index while its file is unchanged. A record that cannot be read
        raises as `safe_read_json` does and is never kept."""
        self.kinds.add(kind)
        key, stamp = f"{kind}/{agent_id}/{record_id}", _stamp(info)
        cached = self.known.get(key)
        if self.path is not None and isinstance(cached, list) and len(cached) == 2 and cached[0] == stamp:
            self.kept[key] = cached
            return cached[1]
        value = derive(safe_read_json(Path(path)))
        if self.path is not None and max(stamp[4], stamp[5]) < self.at - RACY_NS and _stamp_of(path) == stamp:
            self.kept[key] = [stamp, value]
        return value

    def save(self) -> None:
        """Write the index when it changed. Entries of a kind this call did not read stay as they were."""
        if self.path is None:
            return
        entries = {key: value for key, value in self.known.items() if key.split("/", 1)[0] not in self.kinds}
        entries.update(self.kept)
        if entries == self.known:
            return
        try:
            atomic_write(self.path, json.dumps({"schemaVersion": INDEX_VERSION, "context": self.context,
                                                "entries": entries}, ensure_ascii=False,
                                               separators=(",", ":")).encode("utf-8"), durable=False)
        except (ContractError, OSError, ValueError):
            pass  # The read itself succeeded; the next call derives the facts again.


def _child_facts(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The child row of a run state that names a parent (a valid owner is always a nonempty text)."""
    parent = state.get("parentAgentId")
    return {field: state.get(field) for field in CHILD_FIELDS} if isinstance(parent, str) and parent else None


def _read_each(index: RecordIndex, kind: str, files, derive) -> Iterable[tuple[str, Any]]:
    for agent_id, record_id, path, info in files:
        try:
            yield agent_id, index.facts(kind, agent_id, record_id, path, info, derive)
        except (ContractError, OSError, ValueError):
            continue


def project_numbers(agents_root: Path, index: RecordIndex | None = None) -> dict[str, dict[str, int]]:
    """Helper numbers of every owner in the project, from every loop record."""
    own = index is None
    index = RecordIndex(agents_root) if own else index
    calls = [call for _agent, found in _read_each(index, "loop", maintenance.loop_files(agents_root), _loop_facts)
             for call in found]
    if own:
        index.save()
    return numbers(calls)


def children(agents_root: Path, owner: str, helper_numbers: Mapping[str, Mapping[str, int]] | None = None,
             index: RecordIndex | None = None) -> list[dict[str, Any]]:
    """The owner's children from the run records: the latest run of each agent whose run names the owner as parent.

    Run IDs sort by their start time, so the last matching run of an agent in path order is its latest."""
    if not AGENT_ID.fullmatch(owner or ""):
        raise ContractError("invalid_agent_id", "agent id is invalid")
    own = index is None
    index = RecordIndex(agents_root) if own else index
    files = (found for found in maintenance.record_files(agents_root, "runs") if found[0] != owner)
    latest: dict[str, dict[str, Any]] = {}
    for agent_id, row in _read_each(index, "run", files, _child_facts):
        if row is not None and row.get("parentAgentId") == owner:
            latest[agent_id] = {**row, "agentId": agent_id}
    if helper_numbers is None:
        helper_numbers = project_numbers(agents_root, index)
    if own:
        index.save()
    found = helper_numbers.get(owner, {})
    return [{**row, "number": found.get(agent_id)} for agent_id, row in sorted(latest.items())]


def view(agents_root: Path, owner: str | None = None) -> dict[str, Any]:
    """`background.py helpers`: every owner's helper numbers, and with an owner its children."""
    index = RecordIndex(agents_root)
    result: dict[str, Any] = {"numbers": project_numbers(agents_root, index)}
    if owner:
        result["owner"] = owner
        result["children"] = children(agents_root, owner, result["numbers"], index)
    index.save()
    return result
