"""Team rooms: one per owner session with the helpers it dispatched, the project room and the direct rooms.

An owner (Main) session and the helpers it dispatched share the session room named after the owner. The project room
holds the owners working now and carries project-wide coordination in fixed forms: work claims, whose overlaps the
runtime reports at once; change notices, given in full to the owners whose claims they touch; and a status board read
from the records. Two owners talk one to one (사용자님 2026-12-20, message 435c57af: owners talk to each other
directly): their direct messages and the Human's `@S003` mentions are kept in their pair's direct room
`dm-<hash of the two agent ids>`, which either side reads (`owners.directs`). Room traffic is data from other
sessions: it grants no approval or authority.

The earlier owners' rooms (`owners-<primary>`, with owner numbers and hidden owners) were removed
(사용자님 2026-12-20, message 98f90619). An old owners' room keeps its entries: the Human still reads it with
`messages.py room --room owners-<primary>`, and nobody posts there any more.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from owners import OWNERS_PREFIX, primary_of  # noqa: F401  Re-exported names.
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, atomic_write_json, ensure_directory, find_project_anchor, reject_symlink, safe_read_json
from system.containment import now

PROJECT = "project"
ROOM_LIMIT = 30
# The room list shows the start of each room's newest entry.
ROOM_PREVIEW_CHARS = 160
# Project room entries in fixed forms; posts and direct messages are free text.
CLAIM, RELEASE, CHANGE, CONFLICT = "claim", "release", "change", "conflict"
DELIVERY_LABEL = {CLAIM: "work claim", CHANGE: "change notice", CONFLICT: "claim conflict"}
# A direct room: the start of the SHA-256 of the pair's two agent ids, sorted, so either side names the same room.
DIRECT = re.compile(r"dm-[0-9a-f]{24}")


def runtime_of(agents_root: Path) -> Path:
    return Path(agents_root).parent


def kind(room: str) -> str:
    if room == PROJECT:
        return "project"
    return "owners" if room.startswith(OWNERS_PREFIX) else "direct" if DIRECT.fullmatch(room or "") else "session"


def direct_room(first: str, second: str) -> str:
    """The direct room of two sessions, the same in either order and whatever role either has later."""
    return "dm-" + hashlib.sha256("\n".join(sorted((first, second))).encode("utf-8")).hexdigest()[:24]


def is_owner_session(agents_root: Path, agent_id: str | None) -> bool:
    """Whether an agent is an owner (Main) session: the lead of its own room."""
    return bool(agent_id) and team_of(agents_root, agent_id) == agent_id


def separate_owners(agents_root: Path, first: str | None, second: str | None) -> bool:
    """Whether two agents are different owner sessions, who talk one to one in their direct room."""
    return first != second and is_owner_session(agents_root, first) and is_owner_session(agents_root, second)


def participants(runtime_root: Path, room: str) -> list[str]:
    """The two sessions of a direct room, read from its newest entry: every entry is one's message to the other."""
    paths = entry_paths(directory(runtime_root, room)) if directory(runtime_root, room).is_dir() else []
    last = next((value for value in map(_entry, reversed(paths)) if value is not None), None) or {}
    # A Human mention names the owner whose chat it was written in as `chat`.
    return sorted(name for name in {(last.get("from") or {}).get("agentId") or last.get("chat"), last.get("to")}
                  if isinstance(name, str) and name)


def _active(state: dict[str, Any] | None) -> bool:
    return bool(state) and state.get("status") not in messages.TERMINAL


def _agents(agents_root: Path):
    """Each recorded agent directory with its latest run state."""
    if not Path(agents_root).is_dir():
        return
    for directory in Path(agents_root).iterdir():
        if AGENT_ID.fullmatch(directory.name) and not directory.is_symlink() and directory.is_dir():
            yield directory.name, messages.latest_state(directory) or {}


def _role(agents_root: Path, agent_id: str, state: dict[str, Any] | None = None) -> str | None:
    state = state if state is not None else messages.latest_state(agents_root / agent_id) or {}
    return state.get("role") or messages.session_record(agents_root / agent_id).get("role")


def owner_sessions(agents_root: Path) -> list[dict[str, Any]]:
    """Every owner (Main) session of the project with its status, for addressing one (`@S003`)."""
    listed = []
    for agent_id, state in sorted(_agents(agents_root)):
        if _role(agents_root, agent_id, state) == "main":
            listed.append({"agentId": agent_id, "status": "running" if _active(state) else "idle",
                           "task": messages.task_title(state),
                           "lastActivity": state.get("acceptedAt") or state.get("updatedAt")})
    return listed


def working_owners(agents_root: Path, entries: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The owners working now: Main sessions that run, lead a running helper or hold an active claim."""
    states = dict(_agents(agents_root))
    leading = {state.get("parentAgentId") for state in states.values() if _active(state)}
    if entries is None:
        entries, _ = read(runtime_of(agents_root), PROJECT, None)
    claiming = {_owner(item) for item in active_claims(entries)}
    listed = []
    for agent_id in sorted(states):
        state = states[agent_id]
        if _role(agents_root, agent_id, state) != "main":
            continue
        if not (_active(state) or agent_id in leading or agent_id in claiming):
            continue
        listed.append({"agentId": agent_id, "active": _active(state),
                       "lastActivity": state.get("acceptedAt") or state.get("updatedAt")})
    return listed


def team_of(agents_root: Path, agent_id: str) -> str | None:
    """An agent's room: the session room of its owner (itself for an owner)."""
    state = messages.latest_state(agents_root / agent_id) or {}
    role = state.get("role") or messages.session_record(agents_root / agent_id).get("role")
    return agent_id if role == "main" else state.get("parentAgentId") or None


def lead(agents_root: Path, room: str) -> str | None:
    """Who leads a room: the owner session it is named after; the project, old owners' and direct rooms have none."""
    if kind(room) in ("project", "owners", "direct"):
        return None
    return room if messages.agent_exists(agents_root, room) else None


def members(agents_root: Path, room: str) -> list[str]:
    """The agents of a room. Raises room_unknown when no one belongs to it now; an old owners' room has no members
    (it is read-only)."""
    if kind(room) == "project":
        found = sorted(item["agentId"] for item in working_owners(agents_root))
        if not found:
            raise ContractError("room_unknown", "No owner is working now, so the project room has no members")
        return found
    if kind(room) == "owners":
        raise ContractError("room_read_only", f"`{room}` is an earlier owners' room; it is read-only")
    if kind(room) == "direct":
        found = participants(runtime_of(agents_root), room)
        if not found:
            raise ContractError("room_unknown", f"`{room}` holds no direct messages")
        return found
    if not messages.agent_exists(agents_root, room) or team_of(agents_root, room) != room:
        raise ContractError("room_unknown", f"`{room}` leads no team room")
    found = {room} | {name for name, state in _agents(agents_root) if state.get("parentAgentId") == room}
    return sorted(found)


def members_or_empty(agents_root: Path, room: str) -> list[str]:
    try:
        return members(agents_root, room)
    except ContractError:
        return []


def run_room(agents_root: Path, sender: dict[str, Any], requested: str | None) -> str:
    """The room a run uses: its own room, or as an owner the project room or one of its direct rooms."""
    agent_id = sender.get("agentId") or ""
    if requested == PROJECT:
        is_owner(agents_root, sender)
        return PROJECT
    if kind(requested or "") == "direct" and agent_id in members_or_empty(agents_root, requested):
        return requested
    room = team_of(agents_root, agent_id)
    if not room:
        raise ContractError("room_unknown", "This run belongs to no room")
    if requested not in (None, room):
        raise ContractError("room_denied", "A run uses only its own room, and an owner also the project room")
    return room


def is_owner(agents_root: Path, sender: dict[str, Any]) -> str:
    """The sender's own session when it is an owner (Main) run; the project room and claims are theirs."""
    agent_id = sender.get("agentId")
    if sender.get("role") != "main" or not agent_id:
        raise ContractError("owner_required", "Only an owner (Main) run uses the project room, claims and change notices")
    return agent_id


def peers(agents_root: Path, agent_id: str) -> dict[str, Any]:
    """The agent's room and its members with status; an owner also sees the other owners, whom it may message."""
    room = team_of(agents_root, agent_id)
    try:
        listed = members(agents_root, room) if room else []
    except ContractError:
        listed = []
    leader = lead(agents_root, room) if room else None
    if agent_id not in listed:
        listed.append(agent_id)
    result = {"agentId": agent_id, "lead": leader, "room": room, "roomKind": kind(room) if room else None,
              "members": [_member(agents_root, name, leader, agent_id) for name in listed if (agents_root / name).is_dir()]}
    if room == agent_id:
        result["owners"] = [item for item in owner_sessions(agents_root) if item["agentId"] != agent_id]
    return result


def _member(agents_root: Path, name: str, leader: str | None, caller: str) -> dict[str, Any]:
    state = messages.latest_state(agents_root / name) or {}
    details = messages.session_record(agents_root / name)
    return {"agentId": name, "role": details.get("role"), "provider": details.get("provider"), "model": details.get("model"),
            "workProfile": state.get("workProfile"), "lead": name == leader, "self": name == caller,
            "status": "running" if _active(state) else "idle", "lastRunId": state.get("runId"),
            "task": messages.task_title(state), "queuedMessages": messages.queued_count(runtime_of(agents_root), name)}


def profile(agents_root: Path, agent_id: str) -> dict[str, Any] | None:
    """Who an agent is, for showing a conversation: its role, work profile, provider and model."""
    if not AGENT_ID.fullmatch(agent_id or "") or not (agents_root / agent_id).is_dir():
        return None
    details, state = messages.session_record(agents_root / agent_id), messages.latest_state(agents_root / agent_id) or {}
    return {"role": details.get("role") or state.get("role"), "workProfile": state.get("workProfile"),
            "provider": details.get("provider") or state.get("provider"), "model": details.get("model") or state.get("model")}


# -- storage -------------------------------------------------------------------------------------

def directory(runtime_root: Path, room: str) -> Path:
    if not AGENT_ID.fullmatch(room or ""):
        raise ContractError("room_invalid", "A room is named project or by its owner's agent id")
    return Path(runtime_root) / "rooms" / room


def append(runtime_root: Path, room: str, entry: dict[str, Any]) -> None:
    folder = directory(runtime_root, room)
    ensure_directory(folder, find_project_anchor(folder))
    path = folder / f"{entry['id']}.json"
    if not path.exists():
        atomic_write_json(path, entry)


def _entry(path: Path) -> dict[str, Any] | None:
    """One room entry; an unreadable or malformed file is None so one bad file never hides the rest of the room."""
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("text"), str) and isinstance(value.get("from"), dict) else None


def entry_paths(folder: Path) -> list[Path]:
    return [path for path in sorted(folder.glob("msg-*.json")) if messages.MESSAGE_ID.fullmatch(path.stem) and not path.is_symlink()]


def folders(runtime_root: Path, room: str) -> list[Path]:
    """Where a room's entries are kept."""
    folder = directory(runtime_root, room)
    if not folder.is_dir():
        return []
    reject_symlink(folder)
    return [folder]


def read(runtime_root: Path, room: str, limit: int | None = ROOM_LIMIT) -> tuple[list[dict[str, Any]], int]:
    """The newest readable entries, oldest first, and how many of the selected files could not be read."""
    # Entry ids begin with their UTC time, so file names order entries from several folders by time.
    paths = sorted((path for folder in folders(runtime_root, room) for path in entry_paths(folder)), key=lambda path: path.name)
    values = [_entry(path) for path in (paths[-limit:] if limit else paths)]
    return [value for value in values if value is not None], sum(value is None for value in values)


def listing(runtime_root: Path) -> list[dict[str, Any]]:
    """Every room with entries: the project room first, then the newest activity first."""
    base = Path(runtime_root) / "rooms"
    if not base.is_dir():
        return []
    reject_symlink(base)
    rooms = []
    for folder in sorted(base.iterdir()):
        if not AGENT_ID.fullmatch(folder.name) or not folder.is_dir() or folder.is_symlink():
            continue
        paths = entry_paths(folder)
        if not paths:
            continue
        # The preview comes from the newest entry that can be read.
        last = next((value for value in map(_entry, reversed(paths)) if value is not None), None) or {}
        sender = last.get("from") or {}
        rooms.append({"room": folder.name, "kind": kind(folder.name), "entries": len(paths), "lastAt": last.get("createdAt"),
                      "lastFrom": sender.get("agentId") or sender.get("actor"), "lastKind": last.get("kind"),
                      "lastText": " ".join(str(last.get("text") or "").split())[:ROOM_PREVIEW_CHARS]})
    rooms.sort(key=lambda value: str(value.get("lastAt") or ""), reverse=True)
    return sorted(rooms, key=lambda value: {"project": 0, "owners": 1}.get(value["kind"], 2))


# -- delivery ------------------------------------------------------------------------------------

def delivery_text(entry: dict[str, Any]) -> str:
    """What a member's copy says: the text, with the claim's or change's owner and paths."""
    form = entry.get("kind")
    if form not in DELIVERY_LABEL:
        return entry["text"]
    head = DELIVERY_LABEL[form].capitalize()
    if (entry.get("from") or {}).get("agentId"):
        head += f" from owner `{entry['from']['agentId']}`"
    paths = f"\nPaths: {', '.join(entry['paths'])}" if entry.get("paths") else ""
    return f"{head}:\n{entry['text']}{paths}"


def deliver(runtime_root: Path, agents_root: Path, room: str, entry: dict[str, Any], recipients, mentioned=()) -> dict[str, Any]:
    """Give each recipient a copy of a room entry: the full text for those it concerns, a summary for the rest."""
    delivered, skipped = [], []
    text = delivery_text(entry)
    sender = (entry.get("from") or {}).get("agentId")
    for member in sorted(set(recipients)):
        if member == sender:
            continue
        copy = {**messages.record(entry["from"], member, text, None), "room": room, "roomKind": kind(room),
                "roomPost": entry["id"], "entryKind": entry.get("kind"), "mentioned": member in mentioned}
        try:
            result = messages.queue(runtime_root, agents_root, copy)
        except ContractError as error:
            skipped.append({"agentId": member, "code": error.code})
            continue
        delivered.append(member)
        if copy["mentioned"] and not result.get("duplicate") and messages.idle(agents_root, member):
            messages.notify_lead(runtime_root, agents_root, member, [copy], "it was named in a room after it finished.")
    return {"delivered": delivered, "skipped": skipped}


def post(runtime_root: Path, agents_root: Path, sender: dict[str, Any], room: str, text: str,
         post_id: str | None = None) -> dict[str, Any]:
    """Record a free post and give every other member a copy; members it mentions get the full text."""
    if kind(room) == "direct":
        raise ContractError("room_denied", "A direct room holds one-to-one messages only; use send --to")
    everyone = members(agents_root, room)
    if sender.get("agentId") and sender["agentId"] not in everyone:
        raise ContractError("room_denied", f"`{sender['agentId']}` is not a member of the `{room}` room")
    mentions = mentioned(text, everyone)
    entry = {"schemaVersion": messages.SCHEMA_VERSION, "kind": "room-post", "id": post_id or messages.new_id("msg"),
             "room": room, "from": sender, "text": text, "mentions": mentions, "createdAt": now()}
    append(runtime_root, room, entry)
    return {"id": entry["id"], "room": room, "mentions": mentions,
            **deliver(runtime_root, agents_root, room, entry, everyone, mentions)}


def share_direct(runtime_root: Path, agents_root: Path, message: dict[str, Any]) -> None:
    """Keep a direct message in a room. Between two owners it belongs to their direct room; otherwise to the
    recipient's room, whose lead receives a summary copy."""
    if message.get("room") or message.get("from") == messages.RUNTIME_SENDER:
        return
    sender = (message.get("from") or {}).get("agentId")
    room = direct_room(sender, message["to"]) if separate_owners(agents_root, sender, message["to"]) \
        else team_of(agents_root, message["to"])
    if not room:
        return
    named = [] if kind(room) == "direct" else [name for name in mentioned(message["text"], members_or_empty(agents_root, room))
                                                if name != message["to"]]
    append(runtime_root, room, {"schemaVersion": messages.SCHEMA_VERSION, "kind": "room-direct", "id": message["id"],
                                "room": room, "from": message["from"], "to": message["to"], "text": message["text"],
                                "replyTo": message.get("replyTo"), "createdAt": message.get("createdAt"),
                                **({"mentions": named} if named else {})})
    leader = lead(agents_root, room)
    if kind(room) != "session" or not leader or leader in (sender, message["to"]):
        return
    copy = {**messages.record(message["from"], leader, message["text"], message.get("replyTo")), "room": room, "cc": True,
            "ccTo": message["to"]}
    try:
        messages.queue(runtime_root, agents_root, copy)
    except ContractError:
        pass  # The full text stays in the room; a full lead queue only loses the summary copy.


def after_queue(runtime_root: Path, agents_root: Path, message: dict[str, Any], result: dict[str, Any]) -> None:
    """A message that reaches an idle agent is reported to that agent's lead; direct messages are kept in a room."""
    if result.get("duplicate"):
        return
    if messages.idle(agents_root, message["to"]):
        messages.notify_lead(runtime_root, agents_root, message["to"], [message],
                             "it had already finished its work when the message arrived.")
    share_direct(runtime_root, agents_root, message)


def mentioned(text: str, listed) -> list[str]:
    """The members a text names by agent id (`@agent-id`)."""
    listed = set(listed)
    return sorted(name for name in messages.MENTION.findall(text) if name in listed)


# -- project room: claims, change notices and the status board -----------------------------------

def paths_of(values) -> list[str]:
    """Project-relative file or directory paths, normalized; absolute paths and `..` are refused."""
    result = []
    for raw in values or []:
        value = raw.strip().replace("\\", "/") if isinstance(raw, str) else ""
        while value.startswith("./"):
            value = value[2:]
        value = value.rstrip("/")
        parts = value.split("/")
        if (not value or len(value) > 500 or "\0" in value or value.startswith("/") or re.match(r"[A-Za-z]:", value)
                or any(part in ("", ".", "..") for part in parts)):
            raise ContractError("claim_path_invalid", f"{raw!r}: name a file or directory relative to the project root")
        result.append(value)
    if not result:
        raise ContractError("claim_path_required", "Name at least one file or directory path")
    return sorted(set(result))


def overlaps(first: str, second: str) -> bool:
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def _owner(item: dict[str, Any]) -> str | None:
    """The owner session that made a claim."""
    return (item.get("from") or {}).get("agentId")


def active_claims(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Claims not released, oldest first."""
    released = {claim for item in entries if item.get("kind") == RELEASE for claim in item.get("claimIds") or []}
    return [item for item in entries if item.get("kind") == CLAIM and item["id"] not in released and _owner(item)]


def _overlapping(entries, owner: str, paths: list[str]) -> list[dict[str, Any]]:
    return [item for item in active_claims(entries) if _owner(item) != owner
            and any(overlaps(mine, theirs) for mine in paths for theirs in item.get("paths") or [])]


def claim(runtime_root: Path, agents_root: Path, sender: dict[str, Any], paths, intent: str,
          claim_id: str | None = None) -> dict[str, Any]:
    """Record an owner's work claim; an overlap with another owner's claim is reported to both at once."""
    owner = is_owner(agents_root, sender)
    paths = paths_of(paths)
    entries, _ = read(runtime_root, PROJECT, None)
    others = _overlapping(entries, owner, paths)
    entry = {"schemaVersion": messages.SCHEMA_VERSION, "kind": CLAIM, "id": claim_id or messages.new_id("msg"), "room": PROJECT,
             "from": sender, "paths": paths, "text": intent, "createdAt": now()}
    append(runtime_root, PROJECT, entry)
    listed = members(agents_root, PROJECT)
    result = {"id": entry["id"], "room": PROJECT, "paths": paths, **deliver(runtime_root, agents_root, PROJECT, entry, listed)}
    if others:
        result["conflict"] = _conflict(runtime_root, agents_root, entry, others)
    return result


def conflicts_preview(runtime_root: Path, agents_root: Path, sender: dict[str, Any], paths) -> list[dict[str, Any]]:
    """Other owners' active claims a new claim would overlap, read without writing anything."""
    owner = is_owner(agents_root, sender)
    entries, _ = read(runtime_root, PROJECT, None)
    return [{"claimId": item["id"], "paths": item["paths"], "by": _owner(item), "createdAt": item.get("createdAt")}
            for item in _overlapping(entries, owner, paths_of(paths))]


def _conflict(runtime_root, agents_root, entry, others) -> dict[str, Any]:
    lines = [f"Work claims overlap. Owner `{entry['from'].get('agentId')}` claimed {', '.join(entry['paths'])} ({entry['id']})."]
    lines.extend(f"- Owner `{_owner(item)}` holds {', '.join(item['paths'])} since {item.get('createdAt')} ({item['id']})."
                 for item in others)
    lines.append("Agree in the project room who goes first or how to divide the files before editing them.")
    named = {entry["from"].get("agentId"), *(_owner(item) for item in others)} - {None}
    conflict = {"schemaVersion": messages.SCHEMA_VERSION, "kind": CONFLICT, "id": messages.new_id("msg"), "room": PROJECT,
                "from": messages.RUNTIME_SENDER, "sessions": sorted(named),
                "claimIds": [entry["id"], *[item["id"] for item in others]],
                "paths": entry["paths"], "text": "\n".join(lines), "createdAt": now()}
    append(runtime_root, PROJECT, conflict)
    listed = members(agents_root, PROJECT)
    return {"id": conflict["id"], **deliver(runtime_root, agents_root, PROJECT, conflict, listed, named)}


def release(runtime_root: Path, agents_root: Path, sender: dict[str, Any], claim_ids=None, everything: bool = False) -> dict[str, Any]:
    """Release claims: an owner releases its own claims; the user may release any claim by id."""
    entries, _ = read(runtime_root, PROJECT, None)
    active = active_claims(entries)
    if sender.get("actor") == "human":
        if everything or not claim_ids:
            raise ContractError("claim_release_invalid", "The user releases claims by id")
        chosen = [item for item in active if item["id"] in set(claim_ids)]
    else:
        owner = is_owner(agents_root, sender)
        own = [item for item in active if _owner(item) == owner]
        if everything:
            chosen = own
        else:
            if not claim_ids:
                raise ContractError("claim_release_invalid", "Give claim ids or --all")
            foreign = set(claim_ids) - {item["id"] for item in own}
            if foreign & {item["id"] for item in active}:
                raise ContractError("claim_release_denied", "An owner releases only its own claims")
            chosen = [item for item in own if item["id"] in set(claim_ids)]
    if not chosen:
        return {"released": [], "room": PROJECT}
    entry = {"schemaVersion": messages.SCHEMA_VERSION, "kind": RELEASE, "id": messages.new_id("msg"), "room": PROJECT,
             "from": sender, "claimIds": [item["id"] for item in chosen],
             "paths": sorted({path for item in chosen for path in item.get("paths") or []}),
             "text": f"Released {len(chosen)} claim(s).", "createdAt": now()}
    append(runtime_root, PROJECT, entry)
    return {"id": entry["id"], "room": PROJECT, "released": entry["claimIds"]}


def change(runtime_root: Path, agents_root: Path, sender: dict[str, Any], paths, text: str,
           change_id: str | None = None) -> dict[str, Any]:
    """Record a finished change other owners may depend on; owners whose claims it touches get it in full."""
    owner = is_owner(agents_root, sender)
    paths = paths_of(paths)
    entries, _ = read(runtime_root, PROJECT, None)
    touched = {_owner(item) for item in _overlapping(entries, owner, paths)} - {None}
    listed = members(agents_root, PROJECT)
    mentions = {name for name in messages.MENTION.findall(text) if name in listed}
    entry = {"schemaVersion": messages.SCHEMA_VERSION, "kind": CHANGE, "id": change_id or messages.new_id("msg"), "room": PROJECT,
             "from": sender, "paths": paths, "text": text, "mentions": sorted(mentions | touched), "createdAt": now()}
    append(runtime_root, PROJECT, entry)
    return {"id": entry["id"], "room": PROJECT, "affected": sorted(touched),
            **deliver(runtime_root, agents_root, PROJECT, entry, listed, entry["mentions"])}


def status(runtime_root: Path, agents_root: Path) -> list[dict[str, Any]]:
    """The status board, read from the records: per working owner, whether it or its helpers work, and its claims."""
    entries, _ = read(runtime_root, PROJECT, None)
    claims = active_claims(entries)
    board = []
    for item in working_owners(agents_root, entries):
        try:
            team = [name for name in members(agents_root, item["agentId"]) if name != item["agentId"]]
        except ContractError:
            team = []
        working = [name for name in team if _active(messages.latest_state(agents_root / name))]
        board.append({"owner": item["agentId"], "active": item["active"], "lastActivity": item["lastActivity"],
                      "helpers": len(team), "working": working,
                      "claims": [{"id": claim["id"], "paths": claim["paths"], "text": claim["text"], "createdAt": claim.get("createdAt")}
                                 for claim in claims if _owner(claim) == item["agentId"]]})
    return board


def board_lines(board: list[dict[str, Any]]) -> list[str]:
    """The status board as short lines for an owner's turn."""
    lines = []
    for item in board:
        state = "working" if item["active"] else "idle"
        claims = "; ".join(", ".join(claim["paths"]) for claim in item["claims"]) or "none"
        lines.append(f"- owner `{item['owner']}` {state}, {len(item['working'])}/{item['helpers']} helpers working, "
                     f"claims: {claims}")
    return lines


# -- what the messages.py commands may do and what they show (unit P6, 2026-12-03) --------------------
# A run writes only its own outbox, which the run worker relays (`owners/outbox.relay`); the Human acts
# directly. Each function checks who may act, then either writes the outbox item or applies the action.

# Room entry fields shown to readers; claims, change notices and runtime notices carry their forms' fields.
ENTRY_FIELDS = ("id", "kind", "from", "chat", "to", "text", "mentions", "replyTo", "createdAt", "paths", "claimIds",
                "sessions")


def room_for(agents_root: Path, identity: dict[str, Any] | None, requested: str | None) -> str:
    """The room a call uses: a run its own room, or as an owner the project room; the Human names one."""
    if identity is None:
        if not requested:
            raise ContractError("room_required", "Outside an agent run, name the room with --room")
        return requested
    return run_room(agents_root, messages.sender_identity(identity), requested)


def peers_of(agents_root: Path, identity: dict[str, Any] | None, agent: str | None) -> dict[str, Any]:
    agent = agent or (identity or {}).get("agentId")
    if not agent:
        raise ContractError("team_agent_required", "Outside an agent run, name the agent with --agent")
    if not messages.agent_exists(agents_root, agent):
        raise ContractError("message_recipient_unknown", f"No agent `{agent}` exists in this project")
    return peers(agents_root, agent)


def rooms_of(runtime_root: Path, identity: dict[str, Any] | None) -> dict[str, Any]:
    if identity is not None:
        raise ContractError("room_denied", "A run reads only its own rooms; use room")
    return {"rooms": listing(runtime_root)}


def view(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, requested: str | None,
         limit: int) -> dict[str, Any]:
    """A room as its reader sees it: members, newest entries with the fields readers get, and who each speaker is."""
    room = room_for(agents_root, identity, requested)
    try:
        listed = members(agents_root, room)
    except ContractError:
        # A removed lead session leaves its recorded conversation; the Human can still read it, no one can post.
        if identity is not None or not directory(runtime_root, room).is_dir():
            raise
        listed = []
    if limit < 0:
        raise ContractError("room_limit_invalid", "--limit is 0 or more")
    values, unreadable = read(runtime_root, room, limit or None)
    entries = [{key: value.get(key) for key in ENTRY_FIELDS if key in value} for value in values]
    # Everyone who speaks or is addressed, including agents a later lead has since taken over.
    named = {*listed, *(entry.get("to") for entry in entries),
             *((entry.get("from") or {}).get("agentId") for entry in entries),
             *(session for entry in entries for session in entry.get("sessions") or [])}
    profiles = {agent: profile(agents_root, agent) for agent in sorted(name for name in named if name)}
    result = {"room": room, "roomKind": kind(room), "members": listed, "entries": entries,
              "profiles": {agent: value for agent, value in profiles.items() if value},
              **({"unreadable": unreadable} if unreadable else {})}
    if room == PROJECT:
        result["status"] = status(runtime_root, agents_root)
    return result


def post_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, requested: str | None,
            text: str | None, path: Path | None, actor: str | None) -> dict[str, Any]:
    room = room_for(agents_root, identity, requested)
    members(agents_root, room)
    text = messages.message_text(text, path)
    messages.act_as(identity, actor, "post")
    if identity is None:
        return {**post(runtime_root, agents_root, messages.sender_identity(None), room, text), "status": "posted"}
    value = messages.outbox_post(identity, room, text)
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return {"id": value["id"], "room": room, "status": "outbox",
            "delivery": "The runtime posts it within seconds; working members receive it between tool calls."}


def send_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, to: str, text: str | None,
            path: Path | None, reply_to: str | None, actor: str | None) -> dict[str, Any]:
    text = messages.message_text(text, path)
    messages.act_as(identity, actor, "send")
    if identity is None:
        message = messages.record(messages.sender_identity(None), to, text, reply_to)
        result = messages.queue(runtime_root, agents_root, message)
        after_queue(runtime_root, agents_root, message, result)
    else:
        sender = messages.sender_identity(identity)
        duplicate = messages.check_send(runtime_root, agents_root, sender, to, text)
        if duplicate is not None:
            result = {"id": duplicate, "status": "queued", "duplicate": True}
        else:
            value = messages.outbox_message(identity, to, text, reply_to)
            messages.write_outbox(Path(identity["runDirectory"]), value)
            result = {"id": value["id"], "status": "outbox", "duplicate": False,
                      "delivery": ("The runtime relays it within seconds. A working recipient receives it between "
                                   "tool calls; otherwise at its next turn or inbox check.")}
    return {**result, "to": to, "recipientStatus": messages.recipient_status(agents_root, to)}


def _owner_run(agents_root: Path, identity: dict[str, Any] | None) -> dict[str, Any]:
    if identity is None:
        raise ContractError("owner_required", "Only an owner's run claims files or announces changes")
    sender = messages.sender_identity(identity)
    is_owner(agents_root, sender)
    return sender


def claim_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, paths, intent: str) -> dict[str, Any]:
    sender = _owner_run(agents_root, identity)
    paths = paths_of(paths)
    value = messages.outbox_project("claim", paths=paths, text=messages.message_text(intent, None))
    overlapping = conflicts_preview(runtime_root, agents_root, sender, paths)
    result = {"id": value["id"], "paths": paths, "status": "outbox", "overlaps": overlapping,
              "delivery": ("The runtime records it within seconds. "
                           + ("It overlaps the claims listed; both owners are told and must agree before "
                              "editing those files." if overlapping else "No other owner claims these paths now."))}
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return result


def change_as(agents_root: Path, identity: dict[str, Any] | None, paths, text: str | None,
              path: Path | None) -> dict[str, Any]:
    _owner_run(agents_root, identity)
    paths = paths_of(paths)
    value = messages.outbox_project("change", paths=paths, text=messages.message_text(text, path))
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return {"id": value["id"], "paths": paths, "status": "outbox",
            "delivery": "Owners whose claims these paths touch receive it in full within seconds."}


def release_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, claim_ids, everything: bool,
               actor: str | None) -> dict[str, Any]:
    messages.act_as(identity, actor, "release")
    if identity is None:
        return release(runtime_root, agents_root, messages.sender_identity(None), claim_ids, everything)
    is_owner(agents_root, messages.sender_identity(identity))
    value = messages.outbox_project("release", claimIds=claim_ids or [], all=bool(everything))
    messages.write_outbox(Path(identity["runDirectory"]), value)
    return {"id": value["id"], "status": "outbox"}


def status_of(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None) -> dict[str, Any]:
    if identity is not None:
        is_owner(agents_root, messages.sender_identity(identity))
    return {"status": status(runtime_root, agents_root)}
