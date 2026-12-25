"""Accepting or reverting one run's change to a file, or to one hunk of it (design-main-chat 29.6).

Like the review of Claude Code's VS Code diff, the Codex app's review pane (revert a file or a single hunk) and Cursor's
Keep/Undo, the Human reviews what one run changed and keeps it or takes it back. Both sides come from the run's
checkpoints (`checkpoints.py`), so it works the same for every provider.

- Accept records the decision only; the files stay as they are.
- Revert takes back only what this run changed. When the file still holds the run's end state, the run's "before" (or
  the file without that hunk) is written back. When something changed the file after the run, the run's change is
  removed with a three-way merge (`git merge-file`: current, the run's after as base, the wanted result); if that
  overlaps the later change nothing is written and the merged text with its conflict markers is returned instead.
- Every decision is appended to the run's `change-review.json`, so the record shows what was accepted or reverted, when,
  and with which result. Branches, refs, the index and history of the repository are never touched.
"""
from __future__ import annotations

import difflib
import os
import tempfile
from pathlib import Path
from typing import Any

from execution.conversation import checkpoints
from storage.files import atomic_write_json, file_lock, safe_read_json

REVIEW_FILE = "change-review.json"
DECISIONS = ("accept", "revert")
# Lines of context that join two changes into one hunk, as Git's default diff does.
CONTEXT = 3
MAX_RECORDS = 2000
# A conflict shows at most this much of the current and merged text.
MAX_SHOWN_BYTES = 5 * 1024 * 1024


def recorded(run_directory: Path) -> list[dict[str, Any]]:
    path = run_directory / REVIEW_FILE
    value = safe_read_json(path) if path.is_file() else None
    return [item for item in (value or {}).get("decisions", []) if isinstance(item, dict)]


def summary(run_directory: Path) -> dict[str, dict[str, Any]]:
    """Each reviewed path's latest whole-file decision and its hunks' decisions, for the changed-file list."""
    files: dict[str, dict[str, Any]] = {}
    for item in recorded(run_directory):
        if item.get("status") == "conflict" or not isinstance(item.get("path"), str):
            continue
        entry = files.setdefault(item["path"], {})
        decision = "accepted" if item.get("decision") == "accept" else "reverted"
        if isinstance(item.get("hunk"), int):
            entry.setdefault("hunks", {})[str(item["hunk"])] = decision
        else:
            entry.update(decision=decision, decidedAt=item.get("at"))
            entry.pop("hunks", None)
    return files


def _lines(data: bytes | None) -> list[str]:
    return data.decode("utf-8").splitlines(keepends=True) if data else []


def _text(data: bytes | None) -> bool:
    if data is None:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"\0" not in data


def hunks(before: bytes | None, after: bytes | None) -> list[dict[str, Any]]:
    """The run's change as hunks: 0-based line ranges in the before and after text."""
    old, new = _lines(before), _lines(after)
    result = []
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for index, group in enumerate(matcher.get_grouped_opcodes(CONTEXT)):
        changes = [op for op in group if op[0] != "equal"]
        if not changes:
            continue
        result.append({"index": index, "beforeStart": changes[0][1], "beforeLines": changes[-1][2] - changes[0][1],
                       "afterStart": changes[0][3], "afterLines": changes[-1][4] - changes[0][3]})
    return result


def _without_hunk(before: bytes | None, after: bytes | None, hunk: dict[str, Any]) -> bytes:
    old, new = _lines(before), _lines(after)
    start, end = hunk["afterStart"], hunk["afterStart"] + hunk["afterLines"]
    restored = old[hunk["beforeStart"]:hunk["beforeStart"] + hunk["beforeLines"]]
    return "".join(new[:start] + restored + new[end:]).encode("utf-8")


def _blob(location: Path, store: Any, commit: str | None, inner: str) -> tuple[bytes | None, str | None]:
    """A file's bytes and mode in a checkpoint, or (None, None) when the checkpoint has no such file."""
    if not commit or checkpoints.entry(location, commit, inner, store=store) is None:
        return None, None
    mode = checkpoints.git(location, "ls-tree", commit, "--", inner, store=store).split(" ", 1)[0]
    return checkpoints._bytes(location, store, "cat-file", "blob", f"{commit}:{inner}"), mode  # noqa: SLF001


def _current(target: Path) -> bytes | None:
    if target.is_symlink():
        return os.readlink(target).encode("utf-8", "surrogateescape")
    return target.read_bytes() if target.is_file() else None


def _merge(current: bytes, base: bytes, wanted: bytes) -> tuple[bool, bytes]:
    """Apply base → wanted onto current; (clean, text with conflict markers when not clean)."""
    with tempfile.TemporaryDirectory(prefix="agent-factory-review-") as directory:
        names = []
        for name, data in (("current", current), ("run-after", base), ("reverted", wanted)):
            path = Path(directory) / name
            path.write_bytes(data)
            names.append(str(path))
        result = checkpoints._run(["git", "merge-file", "-p", "-L", "current", "-L", "run-after", "-L", "reverted", *names])  # noqa: SLF001
    if result.returncode < 0 or result.returncode > 127:
        raise RuntimeError("git merge-file failed: " + result.stderr.decode(errors="replace")[-300:])
    return result.returncode == 0, result.stdout


def _write(target: Path, data: bytes | None, mode: str | None) -> None:
    if data is None:
        if target.is_file() or target.is_symlink():
            target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()
    if mode == "120000":
        os.symlink(data.decode("utf-8", "surrogateescape"), target)
        return
    target.write_bytes(data)
    if mode in ("100755", "100644"):
        target.chmod(0o755 if mode == "100755" else 0o644)


def file_hunks(record: dict[str, Any], repository: dict[str, Any], inner: str) -> dict[str, Any]:
    location, store = Path(repository["path"]), repository.get("store")
    before, _ = _blob(location, store, repository["commit"], inner)
    after, _ = _blob(location, store, repository.get("after"), inner)
    if not (_text(before) and _text(after)):
        return {"binary": True, "hunks": []}
    return {"binary": False, "hunks": hunks(before, after), "completed": bool(record.get("completed"))}


def review(run_directory: Path, record: dict[str, Any], repository: dict[str, Any], path: str, inner: str,
           decision: str, hunk: int | None, now: str) -> dict[str, Any]:
    """Accept or revert the run's change to one file or hunk; returns `{status, conflict?, ...}` and records it."""
    if decision not in DECISIONS:
        raise ValueError("decision must be accept or revert")
    if not record.get("completed") or not repository.get("after"):
        raise ValueError("The run has not ended yet; review its changes after it ends")
    location, store = Path(repository["path"]), repository.get("store")
    before, before_mode = _blob(location, store, repository["commit"], inner)
    after, after_mode = _blob(location, store, repository["after"], inner)
    if before == after and before_mode == after_mode:
        raise ValueError("This run did not change the file")
    entry: dict[str, Any] = {"path": path, "decision": decision, "at": now}
    selected = None
    if hunk is not None:
        if not (_text(before) and _text(after)):
            raise ValueError("A binary file is reviewed as a whole")
        selected = next((item for item in hunks(before, after) if item["index"] == hunk), None)
        if selected is None:
            raise ValueError("The run's change to this file has no such hunk")
        entry["hunk"] = hunk
    with file_lock(run_directory / ".change-review.lock"):
        if decision == "accept":
            entry["status"] = "accepted"
        else:
            entry.update(_revert(location / inner, before, before_mode, after, after_mode, selected))
        _append(run_directory, entry)
    return entry


def _revert(target: Path, before: bytes | None, before_mode: str | None, after: bytes | None, after_mode: str | None,
            hunk: dict[str, Any] | None) -> dict[str, Any]:
    wanted, mode = (before, before_mode) if hunk is None else (_without_hunk(before, after, hunk), after_mode)
    if hunk is not None and before is None and not wanted:
        wanted, mode = None, None  # Taking back the only hunk of a file the run added removes the file.
    current = _current(target)
    if current == wanted:
        if mode in ("100755", "100644") and target.is_file() and not target.is_symlink() \
                and bool(target.stat().st_mode & 0o111) != (mode == "100755"):
            target.chmod(0o755 if mode == "100755" else 0o644)  # The run changed only the file's mode.
            return {"status": "reverted"}
        return {"status": "unchanged"}
    if current == after:
        _write(target, wanted, mode)
        return {"status": "reverted"}
    # Something changed the file after the run: take back only the run's part, or stop on an overlap.
    if None in (current, after) or not (_text(current) and _text(after) and _text(wanted)):
        return {"status": "conflict", "reason": "changed-after-run", "current": None if current is None else _shown(current)}
    clean, merged = _merge(current, after, wanted or b"")
    if not clean:
        return {"status": "conflict", "reason": "overlap", "current": _shown(current), "merged": _shown(merged)}
    _write(target, merged, mode if mode else None)
    return {"status": "reverted", "merged": True}


def _shown(data: bytes) -> str:
    return data[:MAX_SHOWN_BYTES].decode("utf-8", "replace")


def _append(run_directory: Path, entry: dict[str, Any]) -> None:
    path = run_directory / REVIEW_FILE
    value = safe_read_json(path) if path.is_file() else None
    decisions = [item for item in (value or {}).get("decisions", []) if isinstance(item, dict)]
    # The conflict's texts are shown once and not kept in the record.
    decisions.append({key: item for key, item in entry.items() if key not in ("current", "merged")})
    atomic_write_json(path, {"schemaVersion": 1, "kind": "change-review", "decisions": decisions[-MAX_RECORDS:]})
