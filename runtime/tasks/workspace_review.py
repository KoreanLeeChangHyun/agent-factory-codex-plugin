"""A helper's isolated worktree that waits for the Human's merge or discard (design-main-chat 29.7).

With Work isolation on, a helper of a chat working directly (an owner, `taskMode: direct`) runs in its own task Work
Unit (`workspaces.py`): a Git worktree on a runtime-made branch `agent-factory/task-...`. Unlike the orchestrated route,
which integrates by itself, the helper's work then waits, as in the Codex app's worktree mode (apply or discard), Cursor's
worktree agents (Apply) and Claude Code's worktrees (keep or remove the worktree and its branch):

- A helper that changed nothing has its worktree and branch removed at once, like Claude Code's subagent worktrees.
  Files Git ignores count as its work: they wait for the Human too, since no commit would keep them.
- Merge commits the worktree's changes on its branch, merges the target branch's newer commits into it, and moves the
  target forward to that merge (the same ordinary two-parent merge the automatic integration makes). A conflict leaves
  the merge in the worktree with the conflicting files listed and stops; the Human resolves them there (or asks the
  helper) and merges again, or discards. Target files with uncommitted changes the merge would touch stop it too.
- Discard removes the worktree and deletes its runtime-made branch, keeping the branch's last commit in the record.

Only branches this runtime made for the task are ever deleted; the user's branches and commits are never rewritten.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from execution import worktrees
from storage.errors import ContractError
from tasks import workspaces

BRANCH_PREFIX = "agent-factory/task-"


def human_review(runtime, root: Path, isolation: bool, task_count: int) -> bool:
    """Isolated helpers of a direct (owner) chat wait for the Human; a task list keeps the automatic integration."""
    if not isolation or task_count != 1:
        return False
    parent = runtime.managed_parent_identity(root)
    if not parent:
        return False
    options = runtime.safe_read_json(runtime.state_file(root, parent["agentId"], parent["runId"])).get("executionOptions") or {}
    return options.get("taskMode") == "direct"


def _changed(unit: dict[str, Any]) -> bool:
    return bool(workspaces.paths_changed(unit) or workspaces.committed_paths(unit) or worktrees.merge_pending(unit["path"])
                or any(not worktrees.operational_path(entry[3:].rstrip("/")) for entry in workspaces.unpreserved_files(unit["path"])))


def _remove(unit: dict[str, Any]) -> None:
    """Remove a unit's worktree and its runtime-made branch; the branch's tip is recorded first."""
    if not unit["branch"].startswith(BRANCH_PREFIX):
        raise ContractError("task_workspace_binding", "Only a branch the runtime made for the task is removed")
    root = unit["repositoryRoot"]
    tip = worktrees.git(root, "rev-parse", "--verify", "--quiet", "refs/heads/" + unit["branch"], check=False).stdout.decode().strip()
    if tip:
        unit["discardedTip"] = tip
    if Path(unit["path"]).exists():
        worktrees.git(root, "worktree", "remove", "--force", "--", unit["path"])
    worktrees.git(root, "worktree", "prune", check=False)
    if tip:
        worktrees.git(root, "branch", "-D", "--", unit["branch"])


def hold(runtime, state: dict[str, Any], value: dict[str, Any], save) -> str:
    """End the helper's Work into the Human's review: `pending`, or `empty` when it changed nothing (then removed)."""
    if workspaces.checkout_owners(runtime, state, Path(value["path"])):
        value["review"] = {"status": "pending", "since": runtime.now()}
        save()
        return "pending"
    if any(unit["phase"] != "merged" and Path(unit["path"]).exists() and _changed(unit) for unit in value["repositories"]):
        value["review"] = {"status": "pending", "since": runtime.now()}
        save()
        return "pending"
    for unit in value["repositories"]:
        if unit["phase"] != "merged":
            _remove(unit)
            unit.update(phase="discarded", cleaned=True)
    value.update(phase="discarded", review={"status": "empty", "decidedAt": runtime.now()})
    save()
    return "empty"


def _require_reviewable(runtime, state: dict[str, Any], value: dict[str, Any]) -> None:
    review = value.get("review") or {}
    if review.get("status") not in ("pending", "conflict", "failed"):
        raise ContractError("workspace_review_unavailable", "This helper's worktree is not waiting for a merge or discard")
    owners = workspaces.checkout_owners(runtime, state, Path(value["path"]))
    if owners:
        error = ContractError("task_workspace_busy", "A run is still working in the helper's worktree; try again when it ends")
        error.owners = owners
        raise error


def discard(runtime, state: dict[str, Any], value: dict[str, Any], save) -> dict[str, Any]:
    _require_reviewable(runtime, state, value)
    for unit in value["repositories"]:
        if unit["phase"] in ("merged", "discarded"):
            continue
        workspaces.validate_unit(unit)
        common = worktrees.git(unit["repositoryRoot"], "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode().strip()
        with runtime.file_lock(Path(common) / ".agent-factory-integration.lock", blocking=False):
            _remove(unit)
        unit.update(phase="discarded", cleaned=True, discardedAt=runtime.now())
        save()
    value.update(phase="discarded", review={**value["review"], "status": "discarded", "decidedAt": runtime.now()})
    save()
    return {"status": "discarded"}


def merge(runtime, state: dict[str, Any], value: dict[str, Any], save) -> dict[str, Any]:
    _require_reviewable(runtime, state, value)
    review = value["review"]
    review.pop("conflictFiles", None)
    review.pop("error", None)
    for unit in value["repositories"]:
        if unit["phase"] in ("merged", "discarded"):
            continue
        workspaces.validate_unit(unit)
        common = worktrees.git(unit["repositoryRoot"], "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode().strip()
        try:
            with runtime.file_lock(Path(common) / ".agent-factory-integration.lock", blocking=False):
                outcome = _merge_unit(runtime, state, value, unit, save)
        except ContractError as error:
            review.update(status="failed", error={"code": error.code, "message": error.message[:1000],
                                                  **({"files": error.files} if getattr(error, "files", None) else {})})
            save()
            return {"status": "failed", "code": error.code, "message": error.message}
        if outcome["status"] == "conflict":
            review.update(status="conflict", conflictFiles=outcome["files"], conflictRepository=unit["repositoryRoot"])
            save()
            return outcome
    value["phase"] = "merged"
    review.update(status="merged", decidedAt=runtime.now())
    save()
    # Cleanup follows the automatic integration's rules: unpreserved or ignored files keep the worktree.
    workspaces.cleanup(runtime, state, value, save)
    return {"status": "merged"}


def _merge_unit(runtime, state: dict[str, Any], value: dict[str, Any], unit: dict[str, Any], save) -> dict[str, Any]:
    path = unit["path"]
    target = workspaces.target_checkout(unit, create=True)
    if worktrees.merge_pending(target):
        raise ContractError("task_target_dirty", "The target checkout has a merge in progress: " + str(target))
    workspaces.require_checkout_idle(runtime, state, target, "task_target_busy", target=True)
    if worktrees.merge_pending(path):
        unresolved = worktrees.git(path, "diff", "--name-only", "--diff-filter=U", "-z").stdout
        if unresolved:
            return {"status": "conflict", "files": [os.fsdecode(name) for name in unresolved.split(b"\0") if name]}
        # The Human resolved the conflict in the worktree; their resolution is the merge commit.
        worktrees.git(path, "add", "-A", "--", ".")
        worktrees.git(path, "commit", "--no-edit")
    names = workspaces.paths_changed(unit)
    if names:
        worktrees.git(path, "add", "-A", "--", *names)
        worktrees.git(path, "commit", "-m", workspaces.task_message("Task", "작업", value))
    unit["resultCommit"] = worktrees.git(path, "rev-parse", "HEAD").stdout.decode().strip()
    target_tip = worktrees.git(target, "rev-parse", "HEAD").stdout.decode().strip()
    unit.update(phase="integrating", targetBefore=target_tip)
    save()
    merged = worktrees.git(path, "merge", "-m", workspaces.target_merge_message(unit, value), "--no-ff", "--no-autostash",
                           "--no-overwrite-ignore", "--", "refs/heads/" + unit["targetBranch"], check=False)
    if merged.returncode:
        if not worktrees.merge_pending(path):
            unit.update(phase="failed", error=merged.stderr.decode("utf-8", "replace"))
            save()
            raise ContractError("task_merge_failed", unit["error"])
        files = worktrees.git(path, "diff", "--name-only", "--diff-filter=U", "-z").stdout
        conflicts = [os.fsdecode(name) for name in files.split(b"\0") if name]
        unit.update(phase="conflict", conflictFiles=conflicts)
        save()
        return {"status": "conflict", "files": conflicts}
    merged_tip = worktrees.git(path, "rev-parse", "HEAD").stdout.decode().strip()
    if worktrees.git(target, "merge-base", "--is-ancestor", merged_tip, "HEAD", check=False).returncode == 0:
        unit.update(phase="merged", noChanges=True, mergeCommit=None, targetResultCommit=target_tip, integratedAt=runtime.now())
        save()
        return {"status": "merged"}
    tree = worktrees.git(path, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    candidate = worktrees.git(path, "commit-tree", tree, "-p", target_tip, "-p", merged_tip,
                              data=(workspaces.task_message("Merge task", "작업", value, " 병합") + "\n").encode()).stdout.decode().strip()
    unit.update(candidateCommit=candidate, noChanges=False)
    save()
    overlap = workspaces.target_overlap(target, target_tip, candidate)
    if overlap:
        workspaces.refuse_target_overlap(unit, target, overlap, save)
    updated = worktrees.git(target, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--", candidate, check=False)
    if updated.returncode:
        unit["error"] = updated.stderr.decode("utf-8", "replace")
        save()
        raise ContractError("task_target_dirty", "The target checkout refused the update: " + unit["error"].strip())
    unit.pop("targetOverlap", None)
    unit.update(phase="merged", mergeCommit=candidate, targetResultCommit=candidate, integratedAt=runtime.now())
    save()
    return {"status": "merged"}
