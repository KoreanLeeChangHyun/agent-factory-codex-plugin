"""The `events` snapshot: a run's provider events normalized into display events (K9), append-only with `seq`.

The source is the run's own `events.jsonl`. A cursor beside the output (`.<runId>.cursor.json`) remembers how many
source bytes were read and the last `seq`; each sync reads only complete new lines. A replaced or truncated source
is read again from its start and its events continue the same `seq`, so a reader's cursor never goes back.

Normalized events carry facts, not wording: the extension words and localizes them (status lines, titles).

Unit E3 made this the live run display's only source (the extension no longer reads the run's log): an activity keeps
the item fields that display needs (command output, actions, tool arguments and result, reasoning summary), a context
event its session and turn, and three kinds were added: `goalContinuing`, `error` (a provider error or failed turn,
the failure message of a failed run) and `image` (a generated image, by the rules of `screen.images`, so the extension
shows it without opening the files the provider wrote). A run whose working directory is not the project names it in
the header (`workingDirectory`). The run worker appends a run's new events shortly after they are written
(`runs.heartbeat`), the snapshot writers on each publish, and `screen.py show --kind events` on request.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from contracts import screen as contract
from screen import images, store
from storage.errors import ContractError
from storage.files import atomic_write_json, ensure_directory, find_project_anchor, reject_symlink, safe_read_json

# Item fields kept on an activity event, by provider item field name → event field name.
ITEM_FIELDS = {"command": "command", "exit_code": "exitCode", "status": "status", "server": "server", "tool": "tool",
               "query": "query", "action": "action", "changes": "changes", "error": "error", "durationMs": "durationMs",
               "text": "text", "name": "name", "path": "path",
               # Unit E3: the rest of what the live display shows.
               "aggregatedOutput": "output", "aggregated_output": "output", "commandActions": "commandActions",
               "arguments": "arguments", "result": "result", "summary": "summary"}
# Command output kept on an activity; longer output is cut here and marked as cut by the extension (its limit is 32768).
OUTPUT_LIMIT = 65536


def _item_failed(item: dict[str, Any], completed: bool) -> bool:
    if not completed:
        return False
    exit_code = item.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return True
    if item.get("status") in {"failed", "declined"}:
        return True
    return item.get("type") in {"mcp_tool_call", "webSearch", "web_search"} and item.get("error") is not None


def _permission(kind: str, event: dict[str, Any]) -> list[dict[str, Any]]:
    """Approval and plan cards of the chat's permission mode (design-main-chat 26.4)."""
    if kind == "permission.requested":
        request = event.get("request")
        return [{"type": "permissionRequest", "request": request}] if isinstance(request, dict) else []
    if kind == "permission.resolved":
        return [{"type": "permissionResolved", **{key: event.get(key) for key in ("id", "decision", "source", "message")
                                                  if event.get(key) is not None}}]
    if kind == "permission.mode":
        return [{"type": "permissionMode", "mode": event.get("mode")}]
    return []


def normalize(event: Any, found_images=None) -> list[dict[str, Any]]:
    """Display events of one provider event line (without `seq`); unknown or empty events give none.

    `found_images(event)` gives the generated images an item event reports (`screen.images.from_event` bound to the
    run's directories); such an item becomes `image` events only.
    """
    if not isinstance(event, dict):
        return []
    kind = event.get("type")
    if kind == "goal.continuing":
        return [{"type": "goalContinuing"}]
    if kind == "error":
        message = event.get("message")
        return [{"type": "error", "message": message if isinstance(message, str) else None}]
    if kind == "turn.failed":
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        return [{"type": "error", "message": message if isinstance(message, str) else None}]
    if kind == "thread.started":
        return [{"type": "connected"}]
    if kind in {"turn.started", "turn.completed"}:
        return [{"type": "turn", "phase": kind.split(".")[1]}]
    if kind == "native.delta":
        if event.get("stream") in {"commentary", "final"} and isinstance(event.get("id"), str) \
                and isinstance(event.get("text"), str) and event["text"]:
            return [{"type": "delta", "stream": event["stream"], "id": event["id"], "text": event["text"]}]
        return []
    if kind == "native.commentary":
        text = event.get("text")
        return [{"type": "commentary", "text": text}] if isinstance(text, str) and text.strip() else []
    if kind == "goal.updated":
        return [{"type": "goal", "goal": event.get("goal")}]
    if kind == "goal.error":
        message = event.get("message")
        return [{"type": "goal", "goal": None, "error": message if isinstance(message, str) else None}]
    if kind == "interview.question":
        return [{"type": "interviewQuestion", "question": event.get("question")}]
    if isinstance(kind, str) and kind.startswith("permission."):
        return _permission(kind, event)
    if kind == "plan.progress":
        return [{"type": "plan", **{key: value for key, value in event.items() if key != "type"}}]
    if kind == "provider.context":
        return [{"type": "context", **{key: event.get(key) for key in
                                        ("usedTokens", "contextWindowTokens", "observedAt", "estimated", "source")},
                 **{target: event[source] for source, target in
                    (("session_id", "sessionId"), ("turn_id", "turnId"), ("providerVersion", "providerVersion"))
                    if event.get(source) is not None}}]
    if kind == "provider.rate_limits":
        return [{"type": "accountLimits", "limits": {key: value for key, value in event.items() if key != "type"}}]
    if kind == "provider.model":
        return [{"type": "model", "provider": event.get("provider"), "model": event.get("model")}]
    item = event.get("item")
    if kind not in {"item.started", "item.completed"} or not isinstance(item, dict):
        return []
    completed = kind == "item.completed"
    identifier = item.get("id")
    if not isinstance(identifier, str) or not identifier:
        return []
    shown = found_images(event) if found_images is not None else []
    if shown:
        return [{"type": "image", **image} for image in shown]
    activity = {"type": "activity", "id": identifier, "itemType": item.get("type"),
                "phase": "failed" if _item_failed(item, completed) else "completed" if completed else "started"}
    for source, target in ITEM_FIELDS.items():
        if item.get(source) is not None and target not in activity:
            activity[target] = item[source]
    if isinstance(activity.get("output"), str) and len(activity["output"]) > OUTPUT_LIMIT:
        activity["output"] = activity["output"][:OUTPUT_LIMIT]
    return [activity]


def _cursor_path(output: Path) -> Path:
    return output.parent / f".{output.stem}.cursor.json"


def _read_cursor(path: Path) -> dict[str, Any]:
    value = store.read(path) or {}
    return {"sourceBytes": int(value.get("sourceBytes") or 0), "sourceIdentity": value.get("sourceIdentity"),
            "seq": int(value.get("seq") or 0)}


def _working_directory(location: store.Location, run_directory: Path) -> Path:
    """The directory the run worked in: its state's `workingDirectory`, else the project."""
    try:
        value = safe_read_json(run_directory / "state.json").get("workingDirectory")
    except (ContractError, OSError, ValueError):
        value = None
    return Path(value) if isinstance(value, str) and value else location.project_root


def sync(location: store.Location, agent_id: str, run_id: str) -> dict[str, Any]:
    """Append the run's new normalized events; returns the event cursor {path, seq}."""
    source = location.agents_root / agent_id / "runs" / run_id / "events.jsonl"
    output = location.path("events", agent_id, run_id)
    relative = output.relative_to(location.screen_root).as_posix()
    with store.locked(location, output):
        cursor_path = _cursor_path(output)
        cursor = _read_cursor(cursor_path)
        try:
            reject_symlink(source)
            info = source.stat()
        except (FileNotFoundError, ContractError):
            info = None
        if not output.exists():
            ensure_directory(output.parent, find_project_anchor(output.parent))
            header = {**store.header(location, "events", 0, fresh=False), "seq": 0, "agentId": agent_id, "runId": run_id}
            working = _working_directory(location, source.parent)
            if working != location.project_root:
                header["workingDirectory"] = str(working)
            _append(output, [header])
            cursor = {"sourceBytes": 0, "sourceIdentity": None, "seq": 0}
        if info is None:
            return {"path": relative, "seq": cursor["seq"]}
        identity = f"{info.st_dev}:{info.st_ino}"
        if identity != cursor["sourceIdentity"] or info.st_size < cursor["sourceBytes"]:
            cursor["sourceBytes"] = 0
        if info.st_size == cursor["sourceBytes"]:
            return {"path": relative, "seq": cursor["seq"]}
        with open(source, "rb") as stream:
            stream.seek(cursor["sourceBytes"])
            data = stream.read(info.st_size - cursor["sourceBytes"])
        end = data.rfind(b"\n") + 1
        lines = []
        root: list[Path] = []

        def found_images(event: dict[str, Any]) -> list[dict[str, Any]]:
            if not root:
                root.append(_working_directory(location, source.parent))
            return images.from_event(event, root[0], source.parent)

        for raw in data[:end].splitlines():
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            for normalized in normalize(event, found_images):
                cursor["seq"] += 1
                lines.append({"seq": cursor["seq"], **normalized})
        _append(output, lines)
        cursor.update(sourceBytes=cursor["sourceBytes"] + end, sourceIdentity=identity)
        atomic_write_json(cursor_path, cursor)
        return {"path": relative, "seq": cursor["seq"]}


def _append(path: Path, lines: list[dict[str, Any]]) -> None:
    if not lines:
        return
    reject_symlink(path)
    data = "".join(json.dumps(line, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for line in lines)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        os.write(descriptor, data.encode())
    finally:
        os.close(descriptor)


def read(location: store.Location, agent_id: str, run_id: str, after: int = 0) -> dict[str, Any]:
    """The header and the events after `after` (`screen.py show --kind events`)."""
    path = location.path("events", agent_id, run_id)
    try:
        reject_symlink(path)
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ContractError("screen_snapshot_missing", f"no events snapshot for {agent_id}/{run_id}") from None
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    header = rows[0] if rows and rows[0].get("seq") == 0 else None
    events = [row for row in rows[1:] if isinstance(row.get("seq"), int) and row["seq"] > after]
    return {"header": header, "events": events, "seq": rows[-1]["seq"] if rows else 0,
            "compatibility": contract.compatibility(header or {})}
