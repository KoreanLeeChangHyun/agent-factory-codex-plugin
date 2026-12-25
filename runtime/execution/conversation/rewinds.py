"""Rewinding the files of one agent's runs, and undoing such a rewind (Human 2026-12-08 interview answer 5).

A question's checkpoint is the snapshot stored before its run (`checkpoints.py`). Rewinding to it restores only the
paths that run or a later run of the same agent changed; the user's own edits and other sessions' files stay. A path
whose current content is not what the agent's last run left there was changed again by someone else afterwards: it
is reported as a conflict and kept as it is. Every applied rewind stores the current state first and leaves a record
(`<agent>/rewinds/<id>.json`) so the rewind can be undone; undoing puts back each restored path that nothing changed
since, and the conversation when no question was sent after the rewind.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from execution.conversation import checkpoints
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write_json, safe_read_json
from system.containment import now

REWINDS = "rewinds"
# Session fields a conversation rewind changes; their earlier values are what an undo puts back.
SESSION_FIELDS = ("sessionId", "conversationId", "conversationStartedAt", "forkFrom", "backend", "goal", "goalObservedAt", "goalError")


def _later(agent_directory: Path, to_run: str) -> list[dict[str, Any]]:
    return [record for directory in sorted((agent_directory / "runs").iterdir())
            if directory.is_dir() and directory.name >= to_run for record in [checkpoints.read(directory)] if record]


def plan(agent_directory: Path, to_run: str, checkpoint: dict[str, Any]) -> dict[str, Any]:
    """The paths a snapshot rewind restores, per repository, and the ones kept because they changed again since."""
    if checkpoint.get("error") or not checkpoint.get("repositories"):
        raise ContractError("rewind_checkpoint_missing", checkpoint.get("error") or "The run's folder is not in a Git repository")
    later = _later(agent_directory, to_run)
    repositories = []
    for repository in checkpoint["repositories"]:
        root, store = Path(repository["path"]), repository.get("store")
        rows = checkpoints.changed_paths(root, repository["commit"], store)
        changed: set[str] = set()
        # The end state the agent's latest run left for each path it changed.
        last: dict[str, dict[str, Any]] = {}
        for record in later:
            for item in record.get("repositories", []) if record.get("kind") == "snapshot" else []:
                if item.get("path") != repository["path"]:
                    continue
                paths = checkpoints.touched(item)
                if paths is None:
                    paths = {row["path"] for row in checkpoints.changed_paths(root, item["commit"], item.get("store"))}
                changed |= paths
                last.update({path: item for path in paths})
        restore, conflicts = [], []
        for row in rows:
            if row["path"] not in changed:
                continue
            item = last.get(row["path"])
            if item and item.get("after") and checkpoints.entry(root, item["after"], row["path"], item.get("store")) \
                    != checkpoints.current(root, row["path"], item.get("store")):
                conflicts.append(row)
            else:
                restore.append(row)
        repositories.append({"path": str(root), "store": store, "target": repository["commit"], "rows": restore, "conflicts": conflicts})
    return {"mode": "snapshot", "repositories": repositories}


def relative(path: Path, project_root: Path) -> str:
    return str(path.relative_to(project_root)) if path.is_absolute() and path.is_relative_to(project_root) else str(path)


def listing(file_plan: dict[str, Any], project_root: Path) -> dict[str, Any]:
    """The plan as the files and conflicts the Human confirms."""
    def rows(key):
        return [{"path": relative(Path(item["path"]) / row["path"], project_root), "change": row["status"][0]}
                for item in file_plan["repositories"] for row in item[key]]
    return {"mode": "snapshot", "files": rows("rows"), "conflicts": rows("conflicts")}


def apply(file_plan: dict[str, Any], agent: str, run: str, runtime_root: Path) -> list[dict[str, Any]]:
    """Restore the planned paths after storing the current state; returns what an undo needs."""
    for item in file_plan["repositories"]:
        gone = checkpoints.missing(Path(item["path"]), item["target"],
                                   [row["path"] for row in item["rows"] if not row["status"].startswith("A")], item.get("store"))
        if gone:
            raise ContractError("rewind_checkpoint_missing", "Part of this checkpoint is no longer in the repository's Git objects: "
                                + ", ".join(gone[:5]))
    applied = []
    for item in file_plan["repositories"]:
        if not item["rows"]:
            continue
        root = Path(item["path"])
        store = Path(item["store"]) if item.get("store") else checkpoints.store_for(runtime_root, root)
        stamp = now().replace(":", "").replace(".", "")
        ref = f"{checkpoints.REF_PREFIX}{agent}/{run}/rewound-{stamp}"
        safety = checkpoints.snapshot(root, ref, f"Agent Factory state before rewinding {agent} {run}", store)
        checkpoints.restore(root, item["target"], item["rows"], item.get("store"))
        applied.append({"path": str(root), "store": str(store), "ref": ref, "safety": safety, "target": item["target"],
                        "targetStore": item.get("store"), "rows": item["rows"]})
    return applied


def new_id() -> str:
    return f"rewind-{now().replace(':', '').replace('.', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"


def save(agent_directory: Path, record: dict[str, Any]) -> None:
    atomic_write_json(agent_directory / REWINDS / f"{record['id']}.json", record)


def load(agent_directory: Path, rewind_id: str) -> dict[str, Any]:
    if not isinstance(rewind_id, str) or not rewind_id.startswith("rewind-") or not AGENT_ID.fullmatch(rewind_id):
        raise ContractError("rewind_target_invalid", "Invalid rewind ID")
    path = agent_directory / REWINDS / f"{rewind_id}.json"
    if not path.is_file():
        raise ContractError("rewind_target_invalid", "The rewind does not exist")
    return safe_read_json(path)


def undo_files(record: dict[str, Any], project_root: Path, write: bool) -> dict[str, Any]:
    """Put back each restored path whose content is still what the rewind wrote; others are conflicts."""
    files, conflicts = [], []
    for item in (record.get("files") or {}).get("repositories", []):
        root = Path(item["path"])
        back = []
        for row in item["rows"]:
            # The rewind removed an added file (A), wrote the earlier content back (M) or brought a deleted one back
            # (D); the undo adds, writes or removes it again, so the same letter describes the undo.
            change = row["status"][0]
            expected = None if change == "A" else checkpoints.entry(root, item["target"], row["path"], item.get("targetStore"))
            listed = {"path": relative(root / row["path"], project_root), "change": change}
            if checkpoints.current(root, row["path"], item["store"]) != expected:
                conflicts.append(listed)
                continue
            files.append(listed)
            back.append({"path": row["path"], "status": "A" if change == "D" else "M"})
        if write and back:
            checkpoints.restore(root, item["safety"], back, item["store"])
    return {"files": files, "conflicts": conflicts}


def conversation_undo(record: dict[str, Any], agent_directory: Path, session: dict[str, Any]) -> dict[str, Any]:
    """Whether the conversation the rewind replaced can be continued again."""
    conversation = record.get("conversation")
    if not conversation:
        return {"restorable": False, "reason": "not_rewound"}
    if session.get("conversationId") != conversation["conversationId"]:
        return {"restorable": False, "reason": "conversation_changed"}
    if any(safe_read_json(path).get("conversationId") == conversation["conversationId"]
           for path in (agent_directory / "runs").glob("*/state.json")):
        return {"restorable": False, "reason": "sent_since"}
    return {"restorable": True, "conversationId": conversation["previous"].get("conversationId"),
            "undoneRuns": conversation.get("undoneRuns", [])}


def restore_session(value: dict[str, Any], previous: dict[str, Any]) -> None:
    for key in SESSION_FIELDS:
        if key in previous:
            value[key] = previous[key]
        else:
            value.pop(key, None)
