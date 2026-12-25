"""Work Unit rules for the existing task-owned Work Unit lifecycle.

The rules (refactoring unit P15, K32 and K33) are the plugin's one place for a Work Unit's branch name, its
check, the merge targets and preview, and the default-branch evidence. `exec.py worktree` reaches them through
the runs host (`runtime.work_units`), because execution may not import owners; the extension only shows them.

No automatic commit, integration or cleanup. Those effects require an explicit
operator action and exact delegation; failures preserve the state and workspace.
"""
import hashlib
import re
import unicodedata

from execution import worktrees
from storage.errors import ContractError

BRANCH_PROBLEMS = {
    "work_unit_branch": "Enter a valid Work Unit name and Git branch name",
    "work_unit_branch_exists": "That branch already exists in this repository; enter a different name",
}
# The branches the default-branch notice is about (the extension's rule, unchanged).
DEFAULT_BRANCHES = ("main", "master")
# Reflog entries that confirm a finished merge or push; resets and fetches never count.
COMPLETED_OPERATION = re.compile(r"\t(?:merge .*:|update by push(?:\s|$))")


def unit_branch(name):
    """The branch a Work Unit name gets: the NFC name's letters, digits, `_` and `-`, other runs as one `-`."""
    slug = re.sub(r"[^\w-]+", "-", unicodedata.normalize("NFC", name.strip()))
    return slug.strip("-") or "work"


def branch_problem(root, branch):
    """The code of what keeps `branch` from becoming a new Work Unit branch in `root`, or None."""
    if not branch or worktrees.git(root, "check-ref-format", "refs/heads/" + branch, check=False).returncode:
        return "work_unit_branch"
    if worktrees.git(root, "show-ref", "--verify", "--quiet", "refs/heads/" + branch, check=False).returncode == 0:
        return "work_unit_branch_exists"
    return None


def check_branch(root, name, branch):
    problem = "work_unit_branch" if not (name or "").strip() else branch_problem(root, branch)
    if problem:
        raise ContractError(problem, BRANCH_PROBLEMS[problem])


def branch_choice(root, name, branch=None):
    """What creating a Work Unit named `name` in `root` would use, and whether it can (read-only)."""
    name = (name or "").strip()
    branch = branch or (unit_branch(name) if name else "")
    problem = "work_unit_branch" if not name else branch_problem(root, branch)
    return {"schemaVersion": 1, "kind": "work-unit-branch", "repository": str(root), "name": name, "branch": branch,
            "valid": problem is None, **({"error": {"code": problem, "message": BRANCH_PROBLEMS[problem]}} if problem else {})}


def merge_targets(branches, branch, target=None):
    """The branches a Work Unit may merge into: every other branch, the recorded target first."""
    return sorted((item for item in branches if item != branch), key=lambda item: item != target)


def check_target(root, branch, target):
    if target == branch or worktrees.git(root, "show-ref", "--verify", "--quiet", "refs/heads/" + target, check=False).returncode:
        raise ContractError("work_unit_target", "Select an existing target branch other than the Work Unit branch")


def merge_preview(session, target=None):
    """The merge targets and the change summary a merge of the conversation's Work Unit into `target` brings."""
    value = session.get("worktree") or {}
    if not value.get("workUnit") or value.get("cleaned"):
        raise ContractError("work_unit_merge_missing", "This conversation has no Work Unit to merge")
    root = worktrees.repository_root(session)
    branches = worktrees.git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout.decode().splitlines()
    target = target or value["targetBranch"]
    check_target(root, value["branch"], target)
    diff = worktrees.git(root, "diff", "--stat", f"refs/heads/{target}...refs/heads/{value['branch']}", "--").stdout.decode("utf-8", "replace").strip()
    return {"schemaVersion": 1, "kind": "work-unit-merge-preview", "agentId": session["agentId"], "repository": str(root),
            "branch": value["branch"], "target": target, "recordedTarget": value["targetBranch"],
            "targets": merge_targets(branches, value["branch"], value["targetBranch"]), "diffStat": diff, "empty": not diff}


def completed_operations(reflog):
    """The reflog lines of confirmed merges and pushes, sorted."""
    return sorted(line for line in reflog.split("\n") if COMPLETED_OPERATION.search(line))


def default_branch_evidence(root):
    """Evidence for the default-branch notice of one checkout (K33), or None without Git evidence.

    `key` names the repository (its common Git directory) and `operations` are the confirmed merges and pushes
    so far; a new operation since the notice was shown means the work there finished.
    """
    def text(*arguments):
        result = worktrees.git(root, *arguments, check=False)
        return result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else None
    common = text("rev-parse", "--path-format=absolute", "--git-common-dir")
    branch = text("symbolic-ref", "--short", "HEAD")
    reflog = text("reflog", "show", "--all", "--date=iso-strict", "--format=%gD%x09%gs%x09%H")
    if common is None or branch is None or reflog is None:
        return None
    return {"key": hashlib.sha256(common.encode()).hexdigest(), "branch": branch, "onDefaultBranch": branch in DEFAULT_BRANCHES,
            "operations": completed_operations(reflog)}
