"""Which loops `heal` and `sweep` touch, and how often (refactoring unit P12, K8).

The extension host chose these targets itself (`agent-client.ts` `driverlessCandidate`, `healDue`, `sweepStaleLoops`)
and kept its own copy of `DRIVER_ONLY_ERRORS`. The plugin now owns the choice; the host's timer only says when to call
`background.py heal` or `background.py sweep`. Each loop's final judgement stays with `loop.py heal|sweep`
(`tasks.loop.driver`), which rechecks it under the loop lock.

- heal: a loop that may advance while only its driver can be missing (`driverless`), or a stopped loop whose
  child run may have ended on its own (`failures.settleable`), at most once per `HEAL_INTERVAL_SECONDS` per loop
  (the extension's `LOOP_HEAL_INTERVAL_MS`).
- sweep: an `active` loop with a current child and no unconfirmed dispatch (`sweepable`); the caller's timer runs it
  every `SWEEP_INTERVAL_SECONDS` (the extension's `STALE_LOOP_SWEEP_MS`, Human decision 2026-11-15).

Each loop command runs with that loop's own parent Main run and execution policy, never ones inherited from the
caller's environment, exactly as the extension's `controlLoopCommand` passed them.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json
from tasks.loop.failures import DRIVER_ONLY_ERRORS, settleable

__all__ = ["DRIVER_ONLY_ERRORS", "HEAL_INTERVAL_SECONDS", "SWEEP_INTERVAL_SECONDS", "driverless", "sweepable",
           "folders", "record_files", "loop_files", "loops", "heal_targets", "sweep_targets", "environment", "run_loop_command"]

HEAL_INTERVAL_SECONDS = 15
SWEEP_INTERVAL_SECONDS = 120
COMMAND_TIMEOUT_SECONDS = 300
PARENT_STATE_ENV = "AGENT_FACTORY_PARENT_STATE"
POLICY_ENV = "AGENT_FACTORY_EXECUTION_POLICY"
LOOP_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "loop.py"


def driverless(state: Mapping[str, Any]) -> bool:
    """A loop the plugin's `heal` may advance: active (its driver can be gone), or stopped only because its driver
    could not start or exhausted its retries of a transient read."""
    if state.get("status") == "active":
        return True
    error = state.get("controlPlaneError")
    return state.get("status") == "runtime-error" and isinstance(error, Mapping) and error.get("code") in DRIVER_ONLY_ERRORS


def sweepable(state: Mapping[str, Any]) -> bool:
    """An active loop whose current child may already have ended; an unconfirmed dispatch is left alone."""
    current = state.get("currentChild")
    return (state.get("status") == "active" and isinstance(current, Mapping) and bool(current)
            and not isinstance(state.get("pendingDispatch"), Mapping))


def folders(path: str | Path) -> list[str]:
    """The names of the real (not linked) folders in `path`, sorted; none when it cannot be listed."""
    try:
        with os.scandir(path) as entries:
            return sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))
    except OSError:
        return []


def record_files(agents_root: Path, kind: str) -> Iterator[tuple[str, str, str, os.stat_result]]:
    """Every regular `<agent>/<kind>/<id>/state.json` of the project in path order: (agent, ID, path text, its
    `lstat`).

    The records `sorted(glob("*/<kind>/*/state.json"))` finds and `safe_read_json` can read: a linked folder or file
    on the way is skipped here, where the reader would have refused it (performance N: one `scandir` per folder and
    one `lstat` per record instead of a glob that lists every record folder; paths stay text until a record is read)."""
    root = os.fspath(agents_root)
    for agent_id in folders(root):
        parent = os.path.join(root, agent_id, kind)
        for record_id in folders(parent):
            path = os.path.join(parent, record_id, "state.json")
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield agent_id, record_id, path, info


def loop_files(agents_root: Path) -> Iterator[tuple[str, str, str, os.stat_result]]:
    """The loop states `loops` reads: (work agent, loop ID, state path text, its `lstat`)."""
    for agent_id, loop_id, path, info in record_files(agents_root, "loops"):
        if AGENT_ID.fullmatch(agent_id) and AGENT_ID.fullmatch(loop_id):
            yield agent_id, loop_id, path, info


def loops(agents_root: Path) -> Iterator[tuple[str, str, Path, dict[str, Any]]]:
    """Every readable loop state of the project: (work agent, loop ID, state path, state)."""
    for agent_id, loop_id, text, _info in loop_files(agents_root):
        path = Path(text)
        try:
            state = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        if isinstance(state, dict):
            yield agent_id, loop_id, path, state


def heal_targets(agents_root: Path, last: Mapping[str, float], now: float) -> list[dict[str, Any]]:
    """The loops to heal now. `last` holds the time of each loop's previous heal (`<agent>/<loop>`)."""
    found = []
    for agent_id, loop_id, _path, state in loops(agents_root):
        key = f"{agent_id}/{loop_id}"
        if (driverless(state) or settleable(state)) and now - float(last.get(key, 0)) >= HEAL_INTERVAL_SECONDS:
            found.append({"key": key, "workAgentId": agent_id, "loopId": loop_id, "status": state.get("status"),
                          "state": state})
    return found


def sweep_targets(agents_root: Path) -> list[dict[str, Any]]:
    return [{"key": f"{agent_id}/{loop_id}", "workAgentId": agent_id, "loopId": loop_id, "status": state.get("status"),
             "state": state}
            for agent_id, loop_id, _path, state in loops(agents_root) if sweepable(state)]


def parent_state(agents_root: Path, state: Mapping[str, Any]) -> tuple[Path, dict[str, Any]] | None:
    """The loop's parent Main run state, when its recorded path lies exactly inside this project's records."""
    recorded = state.get("parentStatePath")
    if not isinstance(recorded, str) or not recorded:
        return None
    path = Path(recorded)
    parts = path.parts
    if len(parts) < 4 or parts[-1] != "state.json" or parts[-3] != "runs":
        return None
    agent_id, run_id = parts[-4], parts[-2]
    if not AGENT_ID.fullmatch(agent_id) or not AGENT_ID.fullmatch(run_id):
        return None
    if path != Path(agents_root) / agent_id / "runs" / run_id / "state.json" or path.is_symlink():
        return None
    try:
        parent = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return None
    return (path, parent) if isinstance(parent, dict) else None


def environment(agents_root: Path, state: Mapping[str, Any], base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The loop command's environment: the caller's, minus any inherited parent, plus this loop's own parent run and
    policy (the parent run's policy first, else the loop's captured one)."""
    values = {key: value for key, value in (os.environ if base is None else base).items()
              if key not in (PARENT_STATE_ENV, POLICY_ENV)}
    found = parent_state(agents_root, state)
    if found:
        values[PARENT_STATE_ENV] = str(found[0])
        if found[1].get("executionPolicy"):
            values[POLICY_ENV] = json.dumps(found[1]["executionPolicy"])
    policy = (state.get("execution") or {}).get("executionPolicy") if isinstance(state.get("execution"), Mapping) else None
    if POLICY_ENV not in values and policy:
        values[POLICY_ENV] = json.dumps(policy)
    return values


def run_loop_command(command: str, binding: Mapping[str, Any], target: Mapping[str, Any], agents_root: Path,
                     *, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> dict[str, Any]:
    """Run `loop.py heal|sweep` for one loop and return its JSON document, or an error document."""
    if command not in ("heal", "sweep"):
        raise ValueError("loop maintenance runs heal or sweep")
    argv = [sys.executable, str(LOOP_SCRIPT), command, "--project-root", str(binding["projectRoot"]),
            "--runtime-home", str(binding["home"]), "--project-id", str(binding["projectId"]),
            "--work-agent", str(target["workAgentId"]), "--loop-id", str(target["loopId"])]
    try:
        completed = runner(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS,
                           env=environment(agents_root, target["state"]), cwd=str(binding["projectRoot"]))
    except (OSError, subprocess.SubprocessError) as error:
        return {"kind": "error", "error": {"code": "loop_command_failed", "message": str(error)}}
    try:
        document = json.loads(completed.stdout or "")
    except ValueError:
        document = None
    if completed.returncode != 0 or not isinstance(document, dict) or document.get("kind") == "error":
        error = (document or {}).get("error") if isinstance(document, dict) else None
        return {"kind": "error", "error": error if isinstance(error, dict) else
                {"code": "loop_command_failed", "message": (completed.stderr or "").strip()[-500:] or
                 f"exit code {completed.returncode}"}}
    return document
