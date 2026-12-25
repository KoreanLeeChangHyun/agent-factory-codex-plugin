"""The calls the plugin's entry points make to keep the screen snapshots current.

- `publish_changes(project_root)`: rewrite the snapshots marked by state writes since the last publish (CLI
  commands, the run worker and the loop driver call it after their state transitions). The task list (`tasks`,
  unit 30) is rewritten after a loop state change and after a run change of an agent it follows.
- `publish_path(path)`: the same, for a caller that knows a runtime file rather than the project root.
- `refresh(project_root, agents=None, force=False)`: rewrite the snapshots that are missing or stale
  (`screen.py refresh`); with `agents` only those agents' snapshots besides the project and catalog.
  A background job's outcome (mark `background`) goes to the project snapshot's companion file
  `project-background.json` (performance H). It exists once a job ran; until then a reader uses the project
  snapshot's `background`.
- `history_page(...)`: write one history page (`screen.py history`).
- `run_events(path)`: append a running run's new events to its `events` snapshot (the run worker, unit E3).

A display failure never undoes or blocks the work that changed the state: `publish_quietly` reports it on stderr.

Every CLI command calls `publish_quietly` when it ends, mostly with no marks: the snapshot writers (`agent`, `project`,
`tasks`, `catalog`, `history`) are imported only when there is something to write (performance O).
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Iterable

from contracts import screen as contract
from screen import store
from storage import paths as runtime_paths
from storage import screen_changes
from storage.errors import ContractError
from storage.files import AGENT_ID


def _written(document: dict[str, Any], path: Path, location: store.Location, **extra: Any) -> dict[str, Any]:
    return {"kind": document["kind"], "path": path.relative_to(location.screen_root).as_posix(),
            "revision": document["revision"], **({"unchanged": True} if document.get("unchanged") is True else {}),
            **extra}


def publish(project_root, *, agents: Iterable[str] = (), include_project: bool = False,
            include_catalog: bool = False, include_tasks: bool = False,
            include_background: bool = False) -> list[dict[str, Any]]:
    from screen import agent, catalog, history, project, tasks
    location = store.locate(project_root)
    written = []
    for agent_id in sorted(set(agents)):
        if AGENT_ID.fullmatch(agent_id) and (location.agents_root / agent_id).is_dir():
            document = agent.publish(location, agent_id)
            written.append(_written(document, location.path("agent", agent_id), location, agentId=agent_id))
            # Unit E4: conversation pages a screen viewed follow the new history basis (no-op when none were viewed).
            basis = document.get("historyBasis")
            if isinstance(basis, str):
                for page in history.republish_viewed(location, agent_id, basis):
                    written.append(_written(page, history.page_path(location, page, page["request"]["conversation"],
                                                                    page["request"]["before"], page["request"]["limit"]),
                                            location, agentId=agent_id))
    if include_project:
        written.append(_written(project.publish(location), location.path("project"), location))
    if include_catalog:
        written.append(_written(catalog.publish(location), location.path("catalog"), location))
    if include_tasks:
        written.append(_written(tasks.publish(location), location.path("tasks"), location))
    if include_background:
        written.append(_written(project.publish_background(location), project.background_path(location), location))
    return written


def publish_changes(project_root) -> list[dict[str, Any]]:
    location = store.locate(project_root)
    marks = screen_changes.take(location.runtime_root)
    if not marks:
        return []
    from screen import tasks
    agents = [name.split(".", 1)[1] for name in marks if name.startswith("agent.")]
    include_tasks = screen_changes.TASKS in marks or (bool(agents) and tasks.follows(location, agents))
    return publish(project_root, agents=agents, include_project=screen_changes.PROJECT in marks, include_tasks=include_tasks,
                   include_background=screen_changes.BACKGROUND in marks)


def publish_path(path) -> list[dict[str, Any]]:
    """Publish the marks of the project whose runtime directory holds `path` (the process must have bound it)."""
    return publish_changes(runtime_paths.project_for(Path(path)))


def publish_quietly(project_root=None, *, path=None) -> list[dict[str, Any]]:
    """`publish_changes` for an entry point: no registered project means nothing to publish; failures go to stderr."""
    try:
        if path is not None:
            project_root = runtime_paths.project_for(Path(path))
        if project_root is None:
            return []
        store.locate(project_root)
    except (ContractError, OSError, ValueError, KeyError, TypeError, StopIteration):
        return []
    try:
        return publish_changes(project_root)
    except (ContractError, OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        try:
            print(f"Screen snapshot publish failed: {error}", file=sys.stderr)
        except OSError:
            pass
    return []


def run_events(path) -> Callable[[], dict[str, Any]] | None:
    """A function appending one run's new provider events to its `events` snapshot, for the run worker that writes
    them (unit E3: the live display reads only the snapshot); None when the run's project is not registered.
    `path` is the run's state file."""
    from screen import events
    state = Path(path)
    try:
        location = store.locate(runtime_paths.project_for(state))
    except (ContractError, OSError, ValueError, KeyError, TypeError, StopIteration):
        return None
    agent_id, run_id = state.parent.parent.parent.name, state.parent.name
    return lambda: events.sync(location, agent_id, run_id)


def refresh(project_root, *, agents: Iterable[str] | None = None, force: bool = False) -> dict[str, Any]:
    from screen import tasks
    location = store.locate(project_root)
    published = publish_changes(project_root)
    fresh_paths = {item["path"] for item in published}
    if agents is None:
        chosen = sorted(path.name for path in location.agents_root.iterdir()
                        if AGENT_ID.fullmatch(path.name) and path.is_dir() and not path.is_symlink())
    else:
        chosen = sorted(set(agents))
        for agent_id in chosen:
            if not AGENT_ID.fullmatch(agent_id) or not (location.agents_root / agent_id).is_dir():
                raise ContractError("agent_not_found", f"agent was not found: {agent_id}")
    # Staleness needs only each snapshot's header, kept per file identity (`store.SnapshotHeaders`): the 10 MB task
    # list is not parsed again while it is unchanged.
    headers = store.SnapshotHeaders(location)
    due_agents = [agent_id for agent_id in chosen
                  if contract.relative_path("agent", agent_id) not in fresh_paths
                  and (force or store.stale(headers.read(location.path("agent", agent_id))))]
    include_project = "project.json" not in fresh_paths and (force or store.stale(headers.read(location.path("project"))))
    include_catalog = force or store.stale(headers.read(location.path("catalog")))
    include_tasks = "tasks.json" not in fresh_paths and (force or tasks.stale(location, headers=headers))
    headers.save()
    written = publish(project_root, agents=due_agents, include_project=include_project,
                      include_catalog=include_catalog, include_tasks=include_tasks)
    return {"schemaVersion": 1, "kind": "screen-refresh", "screenRoot": str(location.screen_root),
            "written": published + written, "checkedAgents": len(chosen)}


# Stands for `history.DEFAULT_LIMIT` in `history_page`, whose module is imported only when a page is written.
_DEFAULT_LIMIT = object()


def history_page(project_root, agent_id: str, *, before: str | None = None, limit: int | None = _DEFAULT_LIMIT,
                 conversation: str | None = None) -> dict[str, Any]:
    from screen import history
    if limit is _DEFAULT_LIMIT:
        limit = history.DEFAULT_LIMIT
    location = store.locate(project_root)
    if conversation is not None:
        # The extension reads conversation pages under the agent snapshot's history basis without asking (unit E4), so
        # the agent snapshot is brought up to date first: pending change marks, or a basis it does not show yet.
        publish_changes(project_root)
    document = history.publish(location, agent_id, before=before, limit=limit, conversation=conversation)
    path = history.page_path(location, document, conversation, before, limit)
    shown = store.read(location.path("agent", agent_id))
    if conversation is not None and (store.stale(shown) or (shown or {}).get("historyBasis") != document.get("basis")):
        publish(project_root, agents=[agent_id])  # Missing, stale, or a state changed since: show the page's basis.
    return {"schemaVersion": 1, "kind": "screen-history", "path": str(path), "revision": document["revision"],
            **({"basis": document["basis"]} if "basis" in document else {}),
            "entries": len(document["entries"]), "page": document["page"]}


def show(project_root, kind: str, *, agent_id: str | None = None, run_id: str | None = None, after: int = 0) -> dict[str, Any]:
    from screen import events
    location = store.locate(project_root)
    if kind == "events":
        location.path(kind, agent_id, run_id)  # Validates both ids.
        if (location.agents_root / str(agent_id) / "runs" / str(run_id) / "state.json").is_file():
            events.sync(location, agent_id, run_id)  # A run no screen follows gets its events snapshot on request.
        found = events.read(location, agent_id or "", run_id or "", after)
        return {"schemaVersion": 1, "kind": "screen-events", **found}
    path = location.path(kind, agent_id, run_id)
    document = store.read(path)
    if document is None:
        raise ContractError("screen_snapshot_missing", f"no {kind} snapshot; run screen.py refresh")
    return {"schemaVersion": 1, "kind": "screen-snapshot", "path": str(path),
            "compatibility": contract.compatibility(document), "stale": store.stale(document), "snapshot": document}
