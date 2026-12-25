"""The outbox relay of a live run: apply each item a run wrote into its own outbox once.

Messages, room posts, claims, reservations, memory entries and inbox-read marks an agent wrote into its own run
directory become project records here. The run worker calls `relay` through its runs host
(`execution.context.team.Relay`), because these commands belong to the coordination layer (package `owners`) (unit P5; before, P6 left this
in `execution/team_context.py`).
"""
from __future__ import annotations

import contextlib
import time
from pathlib import Path
from typing import Any

from owners import reservations, rooms
from storage import shared_memory, team_messages
from storage.errors import ContractError
from storage.files import atomic_write_json, file_lock, safe_read_json
from system.containment import now

# A file tool may still be writing an item; an unreadable item this recent waits for the next relay.
SETTLE_SECONDS = 10.0


def relay(runtime_root: Path, agents_root: Path, identity: dict[str, Any], *, final: bool = False) -> list[dict[str, Any]]:
    """Apply each outbox item once; the run directory, not the item, decides who sent it."""
    run_directory = Path(identity["runDirectory"])
    outcomes = []
    if not team_messages.outbox_items(run_directory):
        return outcomes
    sender = team_messages.sender_identity(identity)
    with file_lock(run_directory / ".outbox.lock"):
        for path in team_messages.outbox_items(run_directory):
            outcome = {"item": path.name, "relayedAt": now()}
            try:
                try:
                    value = safe_read_json(path)
                except (ContractError, OSError, ValueError):
                    if not final and _recent(path):
                        continue
                    raise
                kind = value.get("outbox")
                # Items written by the CLI carry an id; items an agent wrote with a file tool (a run
                # without shell commands) receive one here.
                if kind == "message":
                    text = value.get("text") if isinstance(value.get("text"), str) else None
                    message = team_messages.record(sender, value.get("to"), team_messages.message_text(text, None),
                                                   value.get("replyTo"))
                    _keep_identity(message, value, team_messages.MESSAGE_ID)
                    queued = team_messages.queue(runtime_root, agents_root, message)
                    rooms.after_queue(runtime_root, agents_root, message, queued)
                    outcome.update(kind="message", to=message["to"], **queued)
                elif kind == "post":
                    text = value.get("text") if isinstance(value.get("text"), str) else None
                    room = rooms.run_room(agents_root, sender, value.get("room"))
                    posted = rooms.post(runtime_root, agents_root, sender, room, team_messages.message_text(text, None), _item_id(value))
                    outcome.update(kind="post", status="posted", **posted)
                elif kind in ("claim", "change"):
                    text = team_messages.message_text(value.get("text") if isinstance(value.get("text"), str) else None, None)
                    apply = rooms.claim if kind == "claim" else rooms.change
                    applied = apply(runtime_root, agents_root, sender, value.get("paths"), text, _item_id(value))
                    outcome.update(kind=kind, status="recorded", **applied)
                elif kind == "release":
                    ids = [item for item in value.get("claimIds") or [] if isinstance(item, str)]
                    released = rooms.release(runtime_root, agents_root, sender, ids, value.get("all") is True)
                    outcome.update(kind="release", status="recorded", **released)
                elif kind == "reserve":
                    added = reservations.add(runtime_root, agents_root, sender, str(value.get("dueAt") or ""),
                                             str(value.get("note") or ""), _item_id(value),
                                             str(value.get("importance") or reservations.DEFAULT_IMPORTANCE))
                    outcome.update(kind="reserve", status="recorded", reservationId=added["reservation"]["id"],
                                   dueAt=added["reservation"]["dueAt"])
                elif kind == "unreserve":
                    cancelled = reservations.cancel(runtime_root, agents_root, None, str(value.get("reservationId") or ""), sender)
                    outcome.update(kind="unreserve", status="recorded", reservationId=cancelled["reservation"]["id"],
                                   changed=cancelled["changed"])
                elif kind == "memory":
                    entry = shared_memory.entry(sender, value.get("type"), value.get("title"), value.get("text"),
                                                value.get("source"), value.get("supersedes"))
                    _keep_identity(entry, value, shared_memory.MEMORY_ID)
                    stored = shared_memory.store(runtime_root, entry)
                    outcome.update(kind="memory", id=stored["id"], status=stored["status"])
                elif kind == "seen":
                    ids = [item for item in value.get("messageIds", []) if isinstance(item, str)]
                    via = value.get("via") if value.get("via") in ("pull", "hook", "steer") else "pull"
                    marked = team_messages.mark_delivered(runtime_root, identity["agentId"], ids, identity["runId"], None, via)
                    outcome.update(kind="seen", messageIds=marked)
                else:
                    raise ContractError("outbox_item_invalid", "Unknown outbox item")
                outcome["status"] = outcome.get("status") or "relayed"
            except (ContractError, OSError, ValueError, TypeError) as error:
                outcome.update(status="rejected", code=getattr(error, "code", "outbox_item_invalid"), message=str(error))
            # Keep the item with its outcome so the sender and later audits can see what happened.
            with contextlib.suppress(ContractError, OSError, ValueError):
                original = safe_read_json(path)
                atomic_write_json(run_directory / team_messages.OUTBOX / team_messages.DONE / path.name,
                                  {**original, "relay": outcome})
            path.unlink(missing_ok=True)
            outcomes.append(outcome)
    return outcomes


def _item_id(value: dict[str, Any]) -> str | None:
    return value["id"] if isinstance(value.get("id"), str) and team_messages.MESSAGE_ID.fullmatch(value["id"]) else None


def _recent(path: Path) -> bool:
    with contextlib.suppress(OSError):
        return time.time() - path.stat().st_mtime < SETTLE_SECONDS
    return False


def _keep_identity(record: dict[str, Any], item: dict[str, Any], pattern) -> None:
    if isinstance(item.get("id"), str) and pattern.fullmatch(item["id"]):
        record["id"] = item["id"]
        if isinstance(item.get("createdAt"), str):
            record["createdAt"] = item["createdAt"]
            if "modified" in record:
                record["modified"] = item["createdAt"]
