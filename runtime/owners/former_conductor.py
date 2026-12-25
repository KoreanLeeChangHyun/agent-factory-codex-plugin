"""The removed conductor's records, read-only (사용자님 2026-12-20, message 98f90619: remove the conductor, keep its
records readable). Its stored names come from `contracts.former_conductor`.

The removed conductor wrote two project records in the runtime directory, and its owners' rooms:

- `conductor.json`, the project's one conductor chat: its chat and first session, when it was designated, whether it
  was on, and the chats it demoted (titled "지휘자 (정리됨)").
- `owners.json`, the owner set: per owners' room (`owners-<primary>`) the owner numbers (`A01` …), labels, closed
  owners, the held `#N` target and the sessions that moved between chats (`joined`, `detached`), plus the project's
  display limit. An owners' room without an entry there still has its earlier `rooms/<room>/numbers.json`.
- `rooms/owners-<primary>/`, the owners' room entries (`owners.rooms.read`, `messages.py room --room …`).

Nothing here writes, renames or deletes a record. The project snapshot keeps showing them under `formerConductor` and
`owners` (`screen.project`), and `messages.py owners` prints the owner set; both carry `readOnly: true`.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from contracts.former_conductor import CHAT_TITLE, DEMOTED_CHAT_TITLE, DESIGNATION_FILE
from owners import OWNERS_PREFIX, owners_room
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, safe_read_json

OWNERS_FILE = "owners.json"
# Earlier per-room number files, read while a room has no owner set entry.
NUMBERS_FILE = "numbers.json"
NUMBER = re.compile(r"^A\d{2,3}$")
# A chat's sessions that moved: `joined` from elsewhere, `detached` own `-c<N>` sessions (agent → when).
MEMBERSHIP = ("joined", "detached")


def _json(path: Path) -> dict[str, Any]:
    """A record file as an object; a missing, unreadable or malformed file is empty."""
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _agent(value: Any) -> str | None:
    return value if isinstance(value, str) and AGENT_ID.fullmatch(value) else None


# -- conductor.json ----------------------------------------------------------------------------------------------------

def read_designation(runtime_root: Path) -> dict[str, Any]:
    """The recorded designation: its chat and first session, whether it was on, and the demoted chats."""
    value = _json(Path(runtime_root) / DESIGNATION_FILE)
    record: dict[str, Any] = {"enabled": False, "chatId": None, "agentId": None, "designatedAt": None, "demoted": []}
    if isinstance(value.get("chatId"), str) and value["chatId"]:
        record.update(chatId=value["chatId"], enabled=value.get("enabled") is True, agentId=_agent(value.get("agentId")),
                      designatedAt=value.get("designatedAt"))
    record["demoted"] = [item for item in value.get("demoted") or []
                         if isinstance(item, dict) and isinstance(item.get("chatId"), str)]
    return record


def designation(runtime_root: Path, agents_root: Path) -> dict[str, Any] | None:
    """The project snapshot's `formerConductor`: the old designation, never on; None when no conductor was ever designated."""
    record = read_designation(runtime_root)
    if not record["chatId"] and not record["demoted"]:
        return None
    return {"readOnly": True, "enabled": False, "recordedEnabled": record["enabled"], "chatId": record["chatId"],
            "agentId": record["agentId"], "title": CHAT_TITLE, "designatedAt": record["designatedAt"],
            "started": bool(record["agentId"]) and messages.agent_exists(Path(agents_root), record["agentId"]),
            "demoted": [{**item, "title": DEMOTED_CHAT_TITLE} for item in record["demoted"]]}


# -- owners.json ---------------------------------------------------------------------------------------------------------

def _numbers(value: Any) -> dict[str, str]:
    return {key: agent for key, agent in (value if isinstance(value, dict) else {}).items()
            if isinstance(key, str) and NUMBER.fullmatch(key) and _agent(agent)}


def _strings(value: Any) -> dict[str, str]:
    return {key: item for key, item in (value if isinstance(value, dict) else {}).items()
            if _agent(key) and isinstance(item, str)}


def _room(room: Any) -> bool:
    return isinstance(room, str) and room.startswith(OWNERS_PREFIX) and bool(AGENT_ID.fullmatch(room))


def _legacy_numbers(runtime_root: Path) -> dict[str, dict[str, str]]:
    """The earlier `rooms/<owners room>/numbers.json` files, by room."""
    base = Path(runtime_root) / "rooms"
    found: dict[str, dict[str, str]] = {}
    if not base.is_dir() or base.is_symlink():
        return found
    for folder in sorted(base.glob(OWNERS_PREFIX + "*")):
        if not _room(folder.name) or folder.is_symlink():
            continue
        numbers = _numbers(_json(folder / NUMBERS_FILE).get("numbers"))
        if numbers:
            found[folder.name] = numbers
    return found


def _retired(runtime_root: Path, rooms: set[str]) -> set[str]:
    """The owners' rooms that were no conductor chat's any more when the conductor was removed: the demoted chats'
    rooms, every room but the designated chat's once it had started, and every room when the record names no chat.
    Without a designation record only the demoted chats' rooms are (there are none)."""
    if not (Path(runtime_root) / DESIGNATION_FILE).is_file():
        return set()
    designated = read_designation(runtime_root)
    current = designated["agentId"]
    retired = {owners_room(item["agentId"]) for item in designated["demoted"]
               if _agent(item.get("agentId")) and item["agentId"] != current}
    if current:
        retired |= {room for room in rooms if room != owners_room(current)}
    elif not designated["chatId"]:
        retired |= rooms
    return retired


def read_owners(runtime_root: Path) -> dict[str, Any]:
    """The recorded owner set: the display limit (or None) and per owners' room its chat's record."""
    value = _json(Path(runtime_root) / OWNERS_FILE)
    chats: dict[str, dict[str, Any]] = {}
    for room, chat in (value.get("chats") if isinstance(value.get("chats"), dict) else {}).items():
        if not _room(room) or not isinstance(chat, dict):
            continue
        chats[room] = {"numbers": _numbers(chat.get("numbers")), "labels": _strings(chat.get("labels")),
                       "closed": _strings(chat.get("closed"))}
        if _agent(chat.get("target")):
            chats[room]["target"] = chat["target"]
        for field in MEMBERSHIP:
            if _strings(chat.get(field)):
                chats[room][field] = _strings(chat.get(field))
    for room, numbers in _legacy_numbers(runtime_root).items():
        chats.setdefault(room, {"numbers": numbers, "labels": {}, "closed": {}})
    limit = value.get("limit")
    return {"limit": limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else None,
            "chats": dict(sorted(chats.items()))}


def _order(number: str | None) -> float:
    return int(number[1:]) if number and NUMBER.fullmatch(number) else float("inf")


def owners(runtime_root: Path, agents_root: Path) -> dict[str, Any] | None:
    """The project snapshot's `owners`: the recorded owner set per conductor chat; None when nothing was recorded.

    Each chat carries `retired` when it was no longer the project's conductor chat (the conductor's own screens left
    those chats out); nothing is hidden or counted any more."""
    record = read_owners(runtime_root)
    if not record["chats"] and record["limit"] is None:
        return None
    retired = _retired(runtime_root, set(record["chats"]))
    chats = []
    for room, chat in record["chats"].items():
        numbered = {agent: number for number, agent in chat["numbers"].items()}
        entries = []
        for agent in sorted({*numbered, *chat["labels"], *chat["closed"]}, key=lambda name: (_order(numbered.get(name)), name)):
            entry = {"agentId": agent, "number": numbered.get(agent), "closed": agent in chat["closed"],
                     "started": messages.agent_exists(Path(agents_root), agent)}
            if agent in chat["labels"]:
                entry["label"] = chat["labels"][agent]
            if agent in chat["closed"]:
                entry["closedAt"] = chat["closed"][agent]
            entries.append(entry)
        target = chat.get("target")
        number = next((key for key, value in chat["numbers"].items() if value == target), None) if target else None
        chats.append({"room": room, "primary": room[len(OWNERS_PREFIX):], "owners": entries, "retired": room in retired,
                      "target": {"agentId": target, "number": number} if number and target not in chat["closed"] else None,
                      **{field: sorted(chat[field]) for field in MEMBERSHIP if chat.get(field)}})
    return {"readOnly": True, "limit": {"count": record["limit"], "recorded": record["limit"] is not None}, "chats": chats}


def owners_of(runtime_root: Path, agents_root: Path) -> dict[str, Any]:
    """`messages.py owners`: the recorded owner set as the project snapshot shows it (read-only, for anyone)."""
    return {"owners": owners(runtime_root, agents_root)}
