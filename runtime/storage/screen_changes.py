"""Change marks for the screen snapshots (refactoring unit P8).

Lower layers may not call the screen package (it ranks above them), so a state write only leaves a mark: an empty
file `screen/.changes/<name>` in the project's runtime directory. The entry points (CLI commands, the run worker,
the loop driver) publish the marked snapshots through `screen.publish`, which takes a mark before it reads.

A mark is a hint, never state: a failure to write one is ignored, and a lost mark only delays a snapshot until the
next publish or `screen.py refresh`.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path

DIRECTORY = "screen"
CHANGES = ".changes"
PROJECT = "project"
TASKS = "tasks"  # Unit 30: the task list (`screen.tasks`); run changes of the agents it follows are found by publish.
# Performance H (2026-12-08): a background job's outcome (`owners.reports`), published in the project snapshot's small
# companion file `screen/project-background.json` instead of a rewrite of the whole project snapshot.
BACKGROUND = "background"


def agent_mark(agent_id: str) -> str:
    return f"agent.{agent_id}"


def classify(path: Path) -> tuple[Path, list[str]] | None:
    """The runtime root and the marks a written runtime file affects, or None when no snapshot shows it.

    - `agents/<agent>/session.json`: that agent
    - `agents/<agent>/runs/<run>/state.json`: that agent
    - `agents/<agent>/loops/<loop>/state.json`: the project (workflows), the task list and that Work agent
    """
    parts = path.parts
    if len(parts) >= 4 and parts[-1] == "session.json" and parts[-3] == "agents":
        return path.parents[2], [agent_mark(parts[-2])]
    if len(parts) >= 6 and parts[-1] == "state.json" and parts[-5] == "agents":
        if parts[-3] == "runs":
            return path.parents[4], [agent_mark(parts[-4])]
        if parts[-3] == "loops":
            return path.parents[4], [PROJECT, TASKS, agent_mark(parts[-4])]
    return None


def note(path: Path) -> None:
    """Mark the snapshots a just-written runtime file affects; never raises."""
    with contextlib.suppress(OSError, ValueError, TypeError, IndexError):
        found = classify(Path(path))
        if found:
            runtime_root, names = found
            for name in names:
                mark(runtime_root, name)


def mark(runtime_root: Path, name: str) -> None:
    if not name or "/" in name or name.startswith("."):
        raise ValueError("invalid screen change mark")
    folder = Path(runtime_root) / DIRECTORY / CHANGES
    if not folder.is_dir():
        if not (Path(runtime_root) / "agents").is_dir():
            return  # Not a project runtime directory.
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    os.close(os.open(folder / name, flags, 0o600))


def take(runtime_root: Path) -> list[str]:
    """Remove and return every mark. A write after this call leaves a new mark for the next publish."""
    folder = Path(runtime_root) / DIRECTORY / CHANGES
    try:
        names = sorted(entry.name for entry in os.scandir(folder) if entry.is_file(follow_symlinks=False))
    except (FileNotFoundError, NotADirectoryError):
        return []
    taken = []
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(folder / name)
            taken.append(name)
    return taken
