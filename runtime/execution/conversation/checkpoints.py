"""File checkpoints of agent runs (contract WC-cli-feature-parity F14: wrap what the CLIs offer, build the rest).

Before every run, of every provider, Agent Factory stores the working tree of the run's Git repository, and of each
initialized submodule, and stores it again when the run ends. The snapshots live in a separate Git store in the
project's runtime storage (`<runtime>/checkpoints/<key>.git`, Human 2026-12-08 interview answer 5): the user's
repository is only read, so its history, branches, refs, index and object store never change. The store reads the
repository's `.gitignore` files and copies its `info/exclude`, so Git-ignored files are outside every checkpoint. It
reads the repository's objects through Git alternates and starts from a copy of its index, so content the repository
already holds is not stored twice (measured 2026-12-08 on this workspace: first snapshot 13.3 s and 476 MB without,
0.4 s and 4 MB with). An object the repository later prunes (an old staged file, rewritten history) can then be
missing from a checkpoint; a rewind checks every object it needs before it changes anything.

Restoring writes the checkpoint content back for the given paths (and removes files added since) after storing the
current state the same way, so a rewind can itself be undone. Runs recorded before this store existed kept their
snapshots under the repository's own `refs/agent-factory/checkpoints/`; those records have no `store` and are still
read from the repository. Claude runs of that time recorded only Claude Code's own checkpoint (`kind: native`).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from storage.files import atomic_write_json, file_lock, safe_read_json

CHECKPOINT_FILE = "checkpoint.json"
REF_PREFIX = "refs/agent-factory/checkpoints/"
STORE_DIRECTORY = "checkpoints"
# Checkpoints kept per agent and repository; older runs' refs are removed so Git can collect their objects.
KEEP_RUNS = 30
IDENTITY = {"GIT_AUTHOR_NAME": "Agent Factory", "GIT_AUTHOR_EMAIL": "agent-factory@localhost",
            "GIT_COMMITTER_NAME": "Agent Factory", "GIT_COMMITTER_EMAIL": "agent-factory@localhost"}
# A caller's Git location variables (a hook, a Git alias) must not redirect any checkpoint command.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_PREFIX")


def _environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if key not in GIT_LOCATION}
    return {**environment, **IDENTITY, **(extra or {})}


def _command(repository: Path, store: str | Path | None, arguments: tuple[str, ...]) -> list[str]:
    location = ["--git-dir", str(store), "--work-tree", str(repository)] if store else ["-C", str(repository)]
    return ["git", "-c", "advice.addEmbeddedRepo=false", *location, *arguments]


def _run(command: list[str], *, cwd: Path | None = None, environment: dict[str, str] | None = None,
         data: bytes | None = None) -> subprocess.CompletedProcess:
    """The one place a checkpoint starts Git; the command is always `git` with fixed arguments."""
    return subprocess.run(command, input=data, capture_output=True, cwd=str(cwd) if cwd else None,
                          env=_environment(environment), check=False)


def git(repository: Path, *arguments: str, environment: dict[str, str] | None = None, check: bool = True,
        store: str | Path | None = None) -> str:
    """Run Git on the repository, or on its runtime store with the repository as the work tree."""
    result = _run(_command(repository, store, arguments), cwd=repository if store else None, environment=environment)
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(arguments[:2])} failed: {result.stderr.decode(errors='replace').strip()[-400:]}")
    return result.stdout.decode("utf-8", "surrogateescape")


def _bytes(repository: Path, store: str | Path | None, *arguments: str) -> bytes:
    result = _run(_command(repository, store, arguments), cwd=repository if store else None)
    if result.returncode:
        raise RuntimeError(f"git {arguments[0]} failed: {result.stderr.decode(errors='replace').strip()[-400:]}")
    return result.stdout


def repositories(directory: Path) -> list[Path]:
    """The Git repository holding a directory and its initialized submodules, outermost first."""
    try:
        top = Path(git(directory, "rev-parse", "--show-toplevel").strip())
    except (RuntimeError, OSError):
        return []
    found = [top]
    try:
        status = git(top, "submodule", "status", "--recursive")
    except RuntimeError:
        return found
    for line in status.splitlines():
        parts = line[1:].split() if line and not line.startswith("-") else []
        if len(parts) >= 2 and (top / parts[1] / ".git").exists():
            found.append(top / parts[1])
    return found


def runtime_root(state: dict[str, Any]) -> Path | None:
    """The project's runtime storage of a run (`<runtime>/agents/<agent>/runs/<run>/state.json`)."""
    path = Path(str(state.get("statePath") or ""))
    return path.parents[4] if len(path.parents) > 4 and path.parents[3].name == "agents" else None


def _git_path(repository: Path, name: str) -> Path:
    path = Path(git(repository, "rev-parse", "--git-path", name).strip())
    return path if path.is_absolute() else repository / path


def store_for(root: Path, repository: Path) -> Path:
    """The runtime Git store holding one repository's checkpoints; created on first use."""
    store = root / STORE_DIRECTORY / (hashlib.sha256(str(repository).encode("utf-8")).hexdigest()[:24] + ".git")
    if (store / "HEAD").is_file():
        return store
    store.parent.mkdir(parents=True, exist_ok=True)
    result = _run(["git", "init", "-q", "--bare", str(store)])
    if result.returncode:
        raise RuntimeError(f"git init failed: {result.stderr.decode(errors='replace').strip()[-400:]}")
    (store / "description").write_text(f"Agent Factory checkpoints of {repository}\n", encoding="utf-8")
    # Read-only use of the repository's objects and a copy of its index (its stat cache and object IDs).
    objects = _git_path(repository, "objects")
    if objects.is_dir():
        (store / "objects" / "info" / "alternates").write_text(f"{objects}\n", encoding="utf-8")
        index = _git_path(repository, "index")
        if index.is_file():
            shutil.copyfile(index, store / "index")
            if _run(_command(repository, store, ("ls-files", "--stage")), cwd=repository).returncode:
                (store / "index").unlink()  # An index this Git cannot read alone (a split index) is not kept.
    return store


def missing(repository: Path, commit: str, paths: list[str], store: str | Path | None = None) -> list[str]:
    """Paths whose content in a checkpoint is no longer readable (pruned from the repository's objects)."""
    return [path for path in paths if _run(_command(repository, store, ("cat-file", "-e", f"{commit}:{path}")),
                                          cwd=repository if store else None).returncode]


def _sync_excludes(repository: Path, store: Path) -> None:
    """The repository's own exclude rules apply to its checkpoints too."""
    source = _git_path(repository, "info/exclude")
    target = store / "info" / "exclude"
    target.parent.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes() if source.is_file() else b""
    if not target.is_file() or target.read_bytes() != data:
        target.write_bytes(data)


def _current_tree(repository: Path, store: Path) -> str:
    """The work tree as a tree object of the store; its index keeps the stat cache between snapshots."""
    _sync_excludes(repository, store)
    git(repository, "add", "-A", "--", ".", store=store)
    return git(repository, "write-tree", store=store).strip()


def snapshot(repository: Path, ref: str, message: str, store: Path) -> str:
    """Commit the repository's current working tree under `ref` in its runtime store."""
    with file_lock(store / "checkpoint.lock"):
        tree = _current_tree(repository, store)
        commit = git(repository, "commit-tree", tree, "-m", message, store=store).strip()
        git(repository, "update-ref", ref, commit, store=store)
    return commit


def prune(repository: Path, agent: str, store: Path) -> None:
    """Keep the checkpoints of the agent's latest KEEP_RUNS runs in this store."""
    refs = git(repository, "for-each-ref", "--format=%(refname)", f"{REF_PREFIX}{agent}/", store=store).split()
    runs = sorted({ref[len(f"{REF_PREFIX}{agent}/"):].split("/", 1)[0] for ref in refs})
    old = set(runs[:-KEEP_RUNS])
    for ref in refs:
        if ref[len(f"{REF_PREFIX}{agent}/"):].split("/", 1)[0] in old:
            git(repository, "update-ref", "-d", ref, store=store)
    if old:
        git(repository, "gc", "--auto", "--quiet", store=store, check=False)


def capture(state: dict[str, Any], session: dict[str, Any]) -> dict[str, Any] | None:
    """Store the files a run may change, once per run, before its first attempt; never blocks the run."""
    working = session.get("workingDirectory") or session.get("projectRoot")
    if not state.get("statePath") or not working:
        return None
    run_directory = Path(state["statePath"]).parent
    path = run_directory / CHECKPOINT_FILE
    if path.exists() or not run_directory.is_dir():
        return None
    agent, run = state.get("agentId"), state.get("runId")
    record: dict[str, Any] = {"schemaVersion": 2, "kind": "snapshot", "repositories": []}
    try:
        root = runtime_root(state)
        if root is None:
            raise ValueError("The run is not in a project's runtime storage")
        for repository in repositories(Path(working)):
            store = store_for(root, repository)
            ref = f"{REF_PREFIX}{agent}/{run}/before"
            record["repositories"].append({"path": str(repository), "store": str(store), "ref": ref,
                                           "commit": snapshot(repository, ref, f"Agent Factory checkpoint before {agent} {run}", store)})
            prune(repository, str(agent), store)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
        record["error"] = str(error)[:500]
    try:
        atomic_write_json(path, record)
    except OSError:
        return None
    return record


def capture_after(state: dict[str, Any]) -> None:
    """Store the run's end state too, so a rewind restores only the paths runs changed; never raises."""
    if not state.get("statePath"):
        return
    path = Path(state["statePath"]).parent / CHECKPOINT_FILE
    try:
        record = safe_read_json(path) if path.is_file() else None
        if not record or record.get("kind") != "snapshot" or record.get("completed") or not record.get("repositories"):
            return
        for repository in record["repositories"]:
            if not repository.get("store"):
                return  # A record of the repository's own refs is completed by the version that started it.
            ref = repository["ref"].rsplit("/", 1)[0] + "/after"
            repository["after"] = snapshot(Path(repository["path"]), ref,
                                           f"Agent Factory checkpoint after {state.get('agentId')} {state.get('runId')}",
                                           Path(repository["store"]))
        record["completed"] = True
        atomic_write_json(path, record)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
        return


def touched(repository: dict[str, Any]) -> set[str] | None:
    """Paths one run changed in a repository, or None when its end state was not stored."""
    if not repository.get("after"):
        return None
    fields = git(Path(repository["path"]), "diff", "--no-renames", "--ignore-submodules=all", "--name-only", "-z",
                 repository["commit"], repository["after"], store=repository.get("store")).split("\0")
    return {path for path in fields if path}


def record_native(state: dict[str, Any], provider: str, user_message_id: str) -> None:
    """A provider-kept checkpoint, recorded only when the run has no usable snapshot (no Git repository)."""
    if not state.get("statePath"):
        return
    path = Path(state["statePath"]).parent / CHECKPOINT_FILE
    existing = safe_read_json(path) if path.is_file() else None
    if path.parent.is_dir() and (existing is None or not existing.get("repositories")):
        try:
            atomic_write_json(path, {"schemaVersion": 1, "kind": "native", "provider": provider, "userMessageId": user_message_id})
        except OSError:
            return


def read(run_directory: Path) -> dict[str, Any] | None:
    path = run_directory / CHECKPOINT_FILE
    return safe_read_json(path) if path.is_file() else None


def _legacy_tree(repository: Path) -> str:
    """The work tree of a repository whose old checkpoint is in its own object store (records before the store)."""
    with tempfile.TemporaryDirectory(prefix="agent-factory-checkpoint-") as directory:
        temporary = Path(directory) / "index"
        index = Path(git(repository, "rev-parse", "--git-path", "index").strip())
        index = index if index.is_absolute() else repository / index
        if index.is_file():
            shutil.copyfile(index, temporary)
        environment = {"GIT_INDEX_FILE": str(temporary)}
        git(repository, "add", "-A", "--", ".", environment=environment)
        return git(repository, "write-tree", environment=environment).strip()


def changed_paths(repository: Path, commit: str, store: str | Path | None = None) -> list[dict[str, str]]:
    """Paths whose current content differs from the checkpoint, as Git name-status rows."""
    if store:
        with file_lock(Path(store) / "checkpoint.lock"):
            current = _current_tree(repository, Path(store))
    else:
        current = _legacy_tree(repository)
    fields = git(repository, "diff", "--no-renames", "--ignore-submodules=all", "--name-status", "-z", commit, current,
                 store=store).split("\0")
    pairs = [fields[index:index + 2] for index in range(0, len(fields) - 1, 2)]
    return [{"status": status, "path": path} for status, path in pairs if status and path]


def entry(repository: Path, commit: str, path: str, store: str | Path | None = None) -> str | None:
    """The object ID of a path in a checkpoint, or None when the checkpoint has no such file."""
    fields = git(repository, "ls-tree", commit, "--", path, store=store).split()
    return fields[2] if len(fields) >= 3 else None


def current(repository: Path, path: str, store: str | Path | None = None) -> str | None:
    """The object ID the path's current content would have, or None when it does not exist; nothing is stored."""
    target = repository / path
    if target.is_symlink():
        data = os.readlink(target).encode("utf-8", "surrogateescape")
        return _run(["git", "hash-object", "--stdin"], data=data).stdout.decode().strip()
    if not target.is_file():
        return None
    return git(repository, "hash-object", "--", path, store=store).strip()


def restore(repository: Path, commit: str, rows: list[dict[str, str]], store: str | Path | None = None) -> None:
    """Write the checkpoint content back for the given paths; paths added since are removed."""
    for row in rows:
        target = repository / row["path"]
        if row["status"].startswith("A"):
            if target.is_file() or target.is_symlink():
                target.unlink()
            continue
        mode = git(repository, "ls-tree", commit, "--", row["path"], store=store).split(" ", 1)[0]
        data = _bytes(repository, store, "cat-file", "blob", f"{commit}:{row['path']}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or (mode == "120000" and target.exists()):
            target.unlink()
        if mode == "120000":
            os.symlink(data.decode("utf-8", "surrogateescape"), target)
            continue
        target.write_bytes(data)
        target.chmod(0o755 if mode == "100755" else 0o644)
