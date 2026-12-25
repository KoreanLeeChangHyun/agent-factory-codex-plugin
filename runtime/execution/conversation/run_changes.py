"""Files one run changed and their content before and after it, read from the run's checkpoints (design-main-chat 29.3).

Every provider's run is stored before it starts and again when it ends (`checkpoints.py`), so the chat can list what an
answer changed, with lines added and removed, and open a read-only diff of the run's before and after for any provider.
While the run is still going its "after" is the current working tree. Only the checkpoint store is read; the user's
repository is never written.
"""
from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Any

from execution.conversation import change_review, checkpoints
from storage.files import file_lock

MAX_FILES = 500
MAX_CONTENT_BYTES = 5 * 1024 * 1024
UNAVAILABLE = {
    "missing": "This run has no file checkpoint: it started before checkpoints were stored or outside a Git repository.",
    "native": "This run's files were kept only by the provider's own checkpoint, which cannot be read as a diff.",
    "failed": "The file checkpoint of this run could not be stored: {error}",
}


def _record(run_directory: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The run's usable snapshot record, or None with the reason a diff is unavailable."""
    record = checkpoints.read(run_directory)
    if not record:
        return None, UNAVAILABLE["missing"]
    if record.get("kind") == "native":
        return None, UNAVAILABLE["native"]
    if record.get("error") and not record.get("repositories"):
        return None, UNAVAILABLE["failed"].format(error=str(record["error"])[:300])
    if not record.get("repositories"):
        return None, UNAVAILABLE["missing"]
    return record, None


def _code(reason: str | None) -> str:
    """The reason's key, so a chat can say it in its own language."""
    return next((key for key, text in UNAVAILABLE.items() if reason == text), "failed")


def _label(repository: dict[str, Any], primary: Path, path: str) -> str:
    """The path as the chat names it: relative to the run's first repository (a submodule's files under its folder)."""
    location = Path(repository["path"])
    if location == primary:
        return path
    try:
        return str((location / path).relative_to(primary))
    except ValueError:
        return str(location / path)


def _numstat(repository: dict[str, Any]) -> list[dict[str, Any]]:
    location, store, before = Path(repository["path"]), repository.get("store"), repository["commit"]
    after = repository.get("after")
    if after:
        target = after
    elif store:
        with file_lock(Path(store) / "checkpoint.lock"):
            target = checkpoints._current_tree(location, Path(store))  # noqa: SLF001 - the same store, read only
    else:
        target = checkpoints._legacy_tree(location)  # noqa: SLF001 - records before the store
    statuses = checkpoints.git(location, "diff", "--no-renames", "--ignore-submodules=all", "--name-status", "-z",
                               before, target, store=store).split("\0")
    status = {statuses[index + 1]: statuses[index] for index in range(0, len(statuses) - 1, 2) if statuses[index]}
    rows = []
    fields = checkpoints.git(location, "diff", "--no-renames", "--ignore-submodules=all", "--numstat", "-z",
                             before, target, store=store).split("\0")
    for field in fields:
        parts = field.split("\t", 2)
        if len(parts) != 3 or not parts[2]:
            continue
        added, removed, path = parts
        row: dict[str, Any] = {"path": path, "status": (status.get(path) or "M")[:1]}
        if added == "-" and removed == "-":
            row["binary"] = True
        else:
            row["additions"], row["deletions"] = int(added), int(removed)
        rows.append(row)
    return rows


def changes(run_directory: Path) -> dict[str, Any]:
    """`{available, reason?, code?, files: [{path, status, additions?, deletions?, binary?}]}` of one run."""
    record, reason = _record(run_directory)
    if record is None:
        return {"available": False, "reason": reason, "code": _code(reason), "files": []}
    primary = Path(record["repositories"][0]["path"])
    files = []
    try:
        for repository in record["repositories"]:
            for row in _numstat(repository):
                files.append({**row, "path": _label(repository, primary, row["path"])})
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {"available": False, "reason": UNAVAILABLE["failed"].format(error=str(error)[:300]), "code": "failed",
                "files": []}
    # The Human's accept and revert decisions (change_review.py), so the list shows what was kept or taken back.
    reviewed = change_review.summary(run_directory)
    for row in files:
        if row["path"] in reviewed:
            row["review"] = reviewed[row["path"]]
    return {"available": True, "completed": bool(record.get("completed")), "files": files[:MAX_FILES],
            "truncated": len(files) > MAX_FILES}


def _locate(record: dict[str, Any], path: str) -> tuple[dict[str, Any], str]:
    """The repository holding a chat path and the path inside it (the innermost repository wins)."""
    primary = Path(record["repositories"][0]["path"])
    target = (primary / path).resolve()
    best = None
    for repository in record["repositories"]:
        location = Path(repository["path"]).resolve()
        try:
            inner = target.relative_to(location)
        except ValueError:
            continue
        if best is None or len(location.parts) > len(Path(best[0]["path"]).resolve().parts):
            best = (repository, inner.as_posix())
    if best is None or not best[1] or best[1].startswith(".."):
        raise ValueError("path is outside the run's repositories")
    return best


def content(run_directory: Path, path: str, side: str) -> dict[str, Any]:
    """One file before or after the run: `{exists, binary, content?, encoding?}`; never reads outside its repositories."""
    record, reason = _record(run_directory)
    if record is None:
        return {"available": False, "reason": reason}
    repository, inner = _locate(record, path)
    location, store = Path(repository["path"]), repository.get("store")
    commit = repository["commit"] if side == "before" else repository.get("after")
    if commit:
        if checkpoints.entry(location, commit, inner, store=store) is None:
            return {"available": True, "exists": False, "binary": False, "content": ""}
        data = checkpoints._bytes(location, store, "cat-file", "blob", f"{commit}:{inner}")  # noqa: SLF001
    else:
        target = location / inner
        if not target.is_file():
            return {"available": True, "exists": False, "binary": False, "content": ""}
        data = target.read_bytes()[:MAX_CONTENT_BYTES + 1]
    if len(data) > MAX_CONTENT_BYTES:
        return {"available": False, "reason": f"The file is larger than {MAX_CONTENT_BYTES // (1024 * 1024)} MB."}
    try:
        return {"available": True, "exists": True, "binary": False, "content": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"available": True, "exists": True, "binary": True, "encoding": "base64",
                "content": base64.b64encode(data).decode("ascii")}


def review(run_directory: Path, path: str, *, decision: str | None, hunk: int | None, now: str) -> dict[str, Any]:
    """One file's hunks (`--hunks`), or the Human's accept or revert of the file or one hunk (`--review`)."""
    record, reason = _record(run_directory)
    if record is None:
        return {"available": False, "reason": reason, "code": _code(reason)}
    repository, inner = _locate(record, path)
    if decision is None:
        reviewed = change_review.summary(run_directory).get(path, {})
        found = change_review.file_hunks(record, repository, inner)
        for item in found["hunks"]:
            if str(item["index"]) in reviewed.get("hunks", {}):
                item["decision"] = reviewed["hunks"][str(item["index"])]
        return {"available": True, **found, **({"decision": reviewed["decision"]} if reviewed.get("decision") else {})}
    return {"available": True, **change_review.review(run_directory, record, repository, path, inner, decision, hunk, now)}


def command(runtime, args) -> dict[str, Any]:
    """`exec.py changes`: a run's changed files, one file's content with `--path` and `--side`, its hunks with
    `--hunks`, or the Human's `--review accept|revert` of the file or of one `--hunk`."""
    root = runtime.resolve_project_root(args.project_root)
    runtime.validate_id(args.agent, runtime.AGENT_ID, "agent_id")
    runtime.validate_id(args.run_id, runtime.AGENT_ID, "run_id")
    directory = runtime.run_directory(root, args.agent, args.run_id)
    if not directory.is_dir():
        raise runtime.ContractError("run_missing", "no such run of this agent")
    base = {"kind": "run-changes", "agentId": args.agent, "runId": args.run_id}
    hunks, decision, hunk = getattr(args, "hunks", False), getattr(args, "review", None), getattr(args, "hunk", None)
    if hunks or decision or hunk is not None:
        return {**base, **review_command(runtime, args, directory, hunks, decision, hunk)}
    if args.path is None and args.side is None:
        return {**base, **changes(directory)}
    if not args.path or not args.side:
        raise runtime.ContractError("changes_arguments_invalid", "--path and --side go together")
    if "\0" in args.path or Path(args.path).is_absolute():
        raise runtime.ContractError("changes_path_invalid", "--path must be relative to the run's repository")
    try:
        return {**base, "path": args.path, "side": args.side, **content(directory, args.path, args.side)}
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {**base, "path": args.path, "side": args.side, "available": False, "reason": str(error)[:300]}


def review_command(runtime, args, directory: Path, hunks: bool, decision: str | None, hunk: int | None) -> dict[str, Any]:
    if not args.path or args.side or (hunks and decision) or (hunk is not None and not decision):
        raise runtime.ContractError("changes_arguments_invalid", "--hunks or --review [--hunk N] go with --path alone")
    if "\0" in args.path or Path(args.path).is_absolute():
        raise runtime.ContractError("changes_path_invalid", "--path must be relative to the run's repository")
    if decision and os.environ.get(runtime.execution_policy.PARENT_STATE_ENV):
        # Keeping or taking back a run's change is the Human's decision, made in the chat.
        raise runtime.ContractError("change_review_invalid", "A change review must originate at the Human-facing host")
    try:
        return {"path": args.path, **review(directory, args.path, decision=decision, hunk=hunk, now=runtime.now())}
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {"path": args.path, "available": False, "reason": str(error)[:300]}
