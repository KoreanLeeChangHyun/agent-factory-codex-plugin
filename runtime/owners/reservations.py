"""Owner reservations: an owner session reserves one later start of itself (Human 2026-11-10, messages bb9c0aa1 and
9621b2e8). They are kept in the room folder `owners-<primary>` (`owners.owners_room`), as earlier ones are.

A reservation is one-time; repeating schedules are a different feature. Every owner has a hard maximum of pending
reservations, and a reservation lies between one minute and one day ahead. `start_due` (unit P12, K19; run by
`background.py reservations`) puts a due reservation's start on the queue ledger for its owner and records it fired;
the ledger holds it while the owner works. One more than a day overdue (the chat was closed) is recorded skipped. The
user sees every reservation in the chat and may cancel any of them. Each reservation has an importance that sets how
closely the chat watches its time: high every 5 seconds, normal every 10, low every 30 (Human 2026-11-10, message
3c7c9976). A reserved start grants no authority: the owner
acts only within work the user already asked of it.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from owners import owners_room
from owners import rooms
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import atomic_write_json, ensure_directory, find_project_anchor, safe_read_json
from system.containment import now

FOLDER = "reservations"
MAX_PENDING = 3
MIN_AHEAD = timedelta(minutes=1)
MAX_AHEAD = timedelta(hours=24)
# A run's outbox is relayed within seconds; the window allows for that delay.
RELAY_GRACE = timedelta(minutes=5)
NOTE_LIMIT = 500
# How often the chat checks a pending reservation's time, by its importance.
IMPORTANCE = {"high": 5, "normal": 10, "low": 30}
DEFAULT_IMPORTANCE = "normal"
PENDING, FIRED, SKIPPED, CANCELLED = "pending", "fired", "skipped", "cancelled"
FINISHED = (FIRED, SKIPPED)
# A reservation further past its time than this is let go: the chat was closed (extension RESERVATION_LATE_LIMIT_MS).
LATE_LIMIT = timedelta(hours=24)
# How often a caller checks without a pending reservation (extension RESERVATION_IDLE_CHECK_MS).
IDLE_CHECK_SECONDS = 30
# The first line of a reservation's start message; the chat shows the owner's answer, never this text.
MARKER = "[Owner reservation — not a new Human request]"
DISPATCH_PREFIX = "dispatch-reservation-"


def _time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as error:
        raise ContractError("reservation_time_invalid", f"`{value}` is not an ISO 8601 time") from error
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def _text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def due_time(minutes: int | None, at: str | None, current: datetime | None = None) -> str:
    """The reserved time from `--in MINUTES` or `--at TIME`, inside the allowed window."""
    current = current or datetime.now(timezone.utc)
    if (minutes is None) == (at is None):
        raise ContractError("reservation_time_required", "Give --in MINUTES or --at TIME")
    due = current + timedelta(minutes=minutes) if minutes is not None else _time(at)
    if due - current < MIN_AHEAD - timedelta(seconds=1) or due - current > MAX_AHEAD:
        raise ContractError("reservation_time_invalid", "A reservation lies between 1 minute and 24 hours ahead")
    return _text(due)


def _owner_room(agents_root: Path, owner: str) -> str:
    """The reservation room of an owner (Main) session; a helper cannot reserve."""
    if not rooms.is_owner_session(agents_root, owner):
        raise ContractError("reservation_denied", "Only an owner (Main) session reserves its own start")
    return owners_room(owner)


def folder(runtime_root: Path, room: str) -> Path:
    if rooms.kind(room) != "owners":
        raise ContractError("room_invalid", "Reservations belong to an owner's reservation room, owners-<agent id>")
    return rooms.directory(runtime_root, room) / FOLDER


def listing(runtime_root: Path, room: str, owner: str | None = None, everything: bool = False) -> list[dict[str, Any]]:
    """The room's reservations, soonest first: pending ones, or every one with everything."""
    path = folder(runtime_root, room)
    if not path.is_dir():
        return []
    found = []
    for item in sorted(path.glob("msg-*.json")):
        if item.is_symlink():
            continue
        try:
            value = safe_read_json(item)
        except (ContractError, OSError, ValueError):
            continue
        if not isinstance(value, dict) or not isinstance(value.get("dueAt"), str):
            continue
        if (owner and value.get("owner") != owner) or (not everything and value.get("status") != PENDING):
            continue
        found.append(value)
    return sorted(found, key=lambda value: value["dueAt"])


def check(runtime_root: Path, agents_root: Path, owner: str, due: str, note: str,
          importance: str = DEFAULT_IMPORTANCE) -> str:
    """Validate a reservation before it is written; returns the owners' room."""
    room = _owner_room(agents_root, owner)
    if importance not in IMPORTANCE:
        raise ContractError("reservation_importance_invalid", "Importance is high, normal or low")
    if not isinstance(note, str) or not note.strip() or len(note) > NOTE_LIMIT:
        raise ContractError("reservation_note_invalid", f"Say in 1 to {NOTE_LIMIT} characters what the start is for")
    current = datetime.now(timezone.utc)
    when = _time(due)
    if when < current - RELAY_GRACE or when - current > MAX_AHEAD + RELAY_GRACE:
        raise ContractError("reservation_time_invalid", "A reservation lies between 1 minute and 24 hours ahead")
    if len(listing(runtime_root, room, owner)) >= MAX_PENDING:
        raise ContractError("reservation_limit", f"An owner holds at most {MAX_PENDING} pending reservations; cancel one first")
    return room


def add(runtime_root: Path, agents_root: Path, sender: dict[str, Any], due: str, note: str,
        reservation_id: str | None = None, importance: str = DEFAULT_IMPORTANCE) -> dict[str, Any]:
    """Record a reservation of the sender's own later start."""
    owner = sender.get("agentId") or ""
    if reservation_id:
        for value in listing(runtime_root, owners_room(owner), owner, everything=True) if owner else []:
            if value.get("id") == reservation_id:
                return {"reservation": value, "duplicate": True}
    room = check(runtime_root, agents_root, owner, due, note, importance)
    value = {"schemaVersion": messages.SCHEMA_VERSION, "id": reservation_id or messages.new_id("msg"), "room": room,
             "owner": owner, "dueAt": _text(_time(due)), "note": note.strip(), "importance": importance,
             "checkSeconds": IMPORTANCE[importance], "status": PENDING, "createdAt": now()}
    path = folder(runtime_root, room)
    ensure_directory(path, find_project_anchor(path))
    atomic_write_json(path / f"{value['id']}.json", value)
    return {"reservation": value, "duplicate": False}


def _find(runtime_root: Path, room: str, reservation_id: str) -> tuple[Path, dict[str, Any]]:
    if not messages.MESSAGE_ID.fullmatch(reservation_id or ""):
        raise ContractError("reservation_unknown", f"No reservation `{reservation_id}`")
    path = folder(runtime_root, room) / f"{reservation_id}.json"
    if not path.is_file() or path.is_symlink():
        raise ContractError("reservation_unknown", f"No reservation `{reservation_id}`")
    return path, safe_read_json(path)


def _close(runtime_root: Path, room: str, reservation_id: str, status: str, owner: str | None = None,
           by: str = "human") -> dict[str, Any]:
    path, value = _find(runtime_root, room, reservation_id)
    if owner and value.get("owner") != owner:
        raise ContractError("reservation_denied", "An owner cancels only its own reservations")
    if value.get("status") != PENDING:
        return {"reservation": value, "changed": False}
    value = {**value, "status": status, "closedAt": now(), "closedBy": by}
    atomic_write_json(path, value)
    return {"reservation": value, "changed": True}


def cancel(runtime_root: Path, agents_root: Path, room: str | None, reservation_id: str,
           sender: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cancel a pending reservation: an owner its own, the user any."""
    if sender and sender.get("agentId"):
        owner = sender["agentId"]
        return _close(runtime_root, _owner_room(agents_root, owner), reservation_id, CANCELLED, owner, by=owner)
    if not room:
        raise ContractError("room_required", "Name the owners' room with --room")
    return _close(runtime_root, room, reservation_id, CANCELLED)


def finish(runtime_root: Path, room: str, reservation_id: str, status: str, by: str = "chat") -> dict[str, Any]:
    """The chat records that it started the owner (fired) or let a long-overdue reservation go (skipped)."""
    if status not in FINISHED:
        raise ContractError("reservation_status_invalid", "A reservation ends fired or skipped")
    return _close(runtime_root, room, reservation_id, status, by=by)


# -- starting due reservations (unit P12, K19) ------------------------------------------------------------------

def start_message(reservation: Mapping[str, Any]) -> str:
    """The owner's start message (the extension's ownerReservationMessage, unchanged text)."""
    index = json.dumps({"id": reservation.get("id"), "dueAt": reservation.get("dueAt"),
                        "note": str(reservation.get("note") or "")[:NOTE_LIMIT]}, ensure_ascii=False, separators=(",", ":"))
    return (f"{MARKER}\n{index}\nYou reserved this start of yourself earlier (note above). Do what the note says, only "
            "within work the user already asked of you, report the outcome to the user briefly, and stop. Reserve "
            "again only if that work still needs a later check.")


def check_seconds(pending: list[Mapping[str, Any]]) -> int:
    """How soon to check again: as closely as the most important pending reservation asks, else every 30 seconds."""
    seconds = [IMPORTANCE.get(str(item.get("importance") or DEFAULT_IMPORTANCE), IMPORTANCE[DEFAULT_IMPORTANCE])
               for item in pending]
    return min(seconds) if seconds else IDLE_CHECK_SECONDS


def owners_rooms(runtime_root: Path) -> list[str]:
    base = Path(runtime_root) / "rooms"
    if not base.is_dir():
        return []
    return sorted(entry.name for entry in base.iterdir()
                  if entry.is_dir() and not entry.is_symlink() and (entry / FOLDER).is_dir() and rooms.kind(entry.name) == "owners")


def start_due(runtime_root: Path, enqueue: Callable[[str, Mapping[str, Any]], Mapping[str, Any]],
              current: datetime | None = None) -> dict[str, Any]:
    """Put each due reservation's start on its owner's queue and record it fired; let one more than a day overdue go.

    The ledger accepts one input per dispatch ID, and a closed reservation is no longer pending, so a repeated or
    interrupted call starts each reservation once."""
    current = current or datetime.now(timezone.utc)
    fired, skipped, pending = [], [], []
    for room in owners_rooms(runtime_root):
        for value in listing(runtime_root, room):
            try:
                due = _time(value["dueAt"])
            except ContractError:
                continue
            if due > current:
                pending.append(value)
                continue
            if current - due > LATE_LIMIT:
                skipped.append(finish(runtime_root, room, value["id"], SKIPPED, by="background")["reservation"])
                continue
            owner = value.get("owner") or ""
            dispatch_id = DISPATCH_PREFIX + value["id"]
            enqueue(owner, {"dispatchId": dispatch_id, "text": start_message(value), "execution": {"taskMode": "direct"}})
            closed = finish(runtime_root, room, value["id"], FIRED, by="background")["reservation"]
            fired.append({**closed, "dispatchId": dispatch_id})
    return {"fired": fired, "skipped": skipped, "pending": pending, "nextCheckSeconds": check_seconds(pending)}


# -- what the messages.py reservation commands may do (unit P6, 2026-12-03) ------------------------------

def reserve_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, minutes: int | None,
               at: str | None, note: str, importance: str) -> dict[str, Any]:
    """An owner run reserves its own later start through its outbox; the runtime records it."""
    if identity is None:
        raise ContractError("reservation_denied", "Only an owner run reserves its own start")
    sender = messages.sender_identity(identity)
    due = due_time(minutes, at)
    check(runtime_root, agents_root, sender.get("agentId") or "", due, note, importance)
    value = messages.outbox_project("reserve", dueAt=due, note=note, importance=importance)
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return {"id": value["id"], "dueAt": due, "importance": importance, "status": "outbox",
            "delivery": "The runtime records it within seconds; the chat starts you once at that time."}


def listing_of(runtime_root: Path, identity: dict[str, Any] | None, room: str | None, everything: bool) -> dict[str, Any]:
    if identity is not None:
        room = owners_room(identity["agentId"])
    elif not room:
        raise ContractError("room_required", "Outside an agent run, name the owner's reservation room with --room")
    return {"room": room, "reservations": listing(runtime_root, room, everything=everything), "maxPending": MAX_PENDING}


def cancel_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, room: str | None,
              reservation_id: str, actor: str | None) -> dict[str, Any]:
    """An owner cancels its own reservation through its outbox; the Human cancels any directly."""
    messages.act_as(identity, actor, "cancel", "act")
    if identity is None:
        return cancel(runtime_root, agents_root, room, reservation_id)
    value = messages.outbox_project("unreserve", reservationId=reservation_id)
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return {"id": value["id"], "reservationId": reservation_id, "status": "outbox"}


def finish_as(runtime_root: Path, identity: dict[str, Any] | None, room: str, reservation_id: str, status: str,
              actor: str | None) -> dict[str, Any]:
    if identity is not None or actor != "human":
        raise ContractError("team_actor_required", "Only the Human's chat records a started reservation")
    return finish(runtime_root, room, reservation_id, status)
