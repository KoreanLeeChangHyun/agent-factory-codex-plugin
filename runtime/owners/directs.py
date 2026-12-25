"""One-to-one conversations between owner sessions (사용자님 2026-12-05, message 54b69f92; 2026-12-20, 435c57af).

Owners talk to each other directly. Their direct messages are the team messages `messages.py send` already records,
kept in the pair's direct room (`owners.rooms.direct_room`, `dm-<hash>`), which the two agent ids alone name. The
Human's `@S003` mention in an owner's composer (2026-12-20, messages 480306c6 and e613610a: a mention names an owner
and does only that; by session number since 2026-12-22) is `mention`: it is kept in the same direct room, so both
owners' conversations show it, and it waits on the named owner's queue ledger as that owner's next input. This module
lists a session's conversations, reads one of them and records a mention.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from owners import rooms
from owners.queue import sends as queue_sends
from storage import team_messages as messages
from storage.errors import ContractError
from storage.files import AGENT_ID, reject_symlink
from system.containment import now

# A mention's queue input; the rest of the id is the mention's message id, so a repeated call queues it once.
MENTION_DISPATCH_PREFIX = "dispatch-mention-"


def _agent(agents_root: Path, identity: dict[str, Any] | None, agent: str | None) -> str:
    """Whose conversations: a run's own, or outside a run the session the Human names."""
    own = (identity or {}).get("agentId")
    if identity is not None and agent not in (None, own):
        raise ContractError("room_denied", "A run reads only its own direct conversations")
    agent = own or agent
    if not agent:
        raise ContractError("team_agent_required", "Outside an agent run, name the session with --agent")
    if not messages.agent_exists(agents_root, agent):
        raise ContractError("message_recipient_unknown", f"No agent `{agent}` exists in this project")
    return agent


def conversations(runtime_root: Path, agent: str) -> list[dict[str, Any]]:
    """The session's direct conversations, the newest activity first."""
    base = Path(runtime_root) / "rooms"
    if not base.is_dir():
        return []
    reject_symlink(base)
    found = []
    for folder in sorted(base.iterdir()):
        if not rooms.DIRECT.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        pair = rooms.participants(runtime_root, folder.name)
        if agent not in pair or len(pair) != 2:
            continue
        newest, _ = rooms.read(runtime_root, folder.name, 1)
        last = newest[-1] if newest else {}
        found.append({"room": folder.name, "with": next(name for name in pair if name != agent),
                      "entries": len(rooms.entry_paths(folder)),
                      "lastAt": last.get("createdAt"), "lastFrom": (last.get("from") or {}).get("agentId") or (last.get("from") or {}).get("actor"),
                      "lastText": " ".join(str(last.get("text") or "").split())[:rooms.ROOM_PREVIEW_CHARS]})
    return sorted(found, key=lambda value: str(value.get("lastAt") or ""), reverse=True)


def list_of(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, agent: str | None) -> dict[str, Any]:
    """`messages.py dms`: the session's direct conversations with who each other session is."""
    agent = _agent(agents_root, identity, agent)
    listed = conversations(runtime_root, agent)
    profiles = {item["with"]: rooms.profile(agents_root, item["with"]) for item in listed}
    return {"agentId": agent, "conversations": listed, "profiles": {name: value for name, value in profiles.items() if value}}


def view_of(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, agent: str | None, other: str,
            limit: int) -> dict[str, Any]:
    """`messages.py dm`: the session's conversation with another session; empty while neither has written."""
    agent = _agent(agents_root, identity, agent)
    if not AGENT_ID.fullmatch(other or "") or other == agent:
        raise ContractError("message_recipient_unknown", "--with names another session of this project")
    if limit < 0:
        raise ContractError("room_limit_invalid", "--limit is 0 or more")
    room = rooms.direct_room(agent, other)
    if not rooms.directory(runtime_root, room).is_dir():
        profiles = {name: rooms.profile(agents_root, name) for name in (agent, other)}
        return {"room": room, "roomKind": "direct", "members": [], "entries": [], "with": other,
                "profiles": {name: value for name, value in profiles.items() if value}}
    return {**rooms.view(runtime_root, agents_root, identity, room, limit), "with": other}


def _owner(agents_root: Path, agent: str | None, flag: str) -> str:
    if not messages.agent_exists(agents_root, agent or ""):
        raise ContractError("message_recipient_unknown", f"{flag} names no session of this project")
    if not rooms.is_owner_session(agents_root, agent):
        raise ContractError("owner_required", f"{flag} names `{agent}`, which is a helper, not an owner session")
    return agent


def mention(runtime_root: Path, agents_root: Path, chat: str, to: str, text: str, *, mention_id: str | None = None,
            attachments: list[Any] | None = None, execution: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record the Human's `@S003` mention written in owner `chat`'s composer and queue it as owner `to`'s next input.

    The entry goes to the pair's direct room (both conversations read it with `dm`); the input waits on `to`'s queue
    ledger under `dispatch-mention-<id>` until `to`'s chat takes it (`chat_queue.py take --agent <to>`). The same
    `mention_id` records and queues it once."""
    chat, to = _owner(agents_root, chat, "--agent"), _owner(agents_root, to, "--to")
    if chat == to:
        raise ContractError("message_recipient_unknown", "A mention names another owner session")
    if not isinstance(text, str) or not text.strip():
        raise ContractError("message_missing", "A mention needs its text")
    entry_id = mention_id or messages.new_id("msg")
    if not messages.MESSAGE_ID.fullmatch(entry_id):
        raise ContractError("message_id_invalid", "--message-id must be a message id such as msg-20261220T010203000000Z-1a2b3c4d")
    room = rooms.direct_room(chat, to)
    entry = {"schemaVersion": messages.SCHEMA_VERSION, "kind": "room-mention", "id": entry_id, "room": room,
             "from": messages.sender_identity(None), "chat": chat, "to": to, "text": text, "createdAt": now()}
    rooms.append(runtime_root, room, entry)  # Kept once: a repeated id leaves the first entry.
    ledger = queue_sends.Ledger(Path(runtime_root) / queue_sends.FILE_NAME)
    try:
        queued = ledger.enqueue(to, {"dispatchId": MENTION_DISPATCH_PREFIX + entry_id, "text": text, "messageId": entry_id,
                                     "attachments": attachments or [], "execution": execution or {}})
    finally:
        ledger.close()
    return {"id": entry_id, "room": room, "roomKind": "direct", "from": chat, "to": to, "status": "queued",
            "queued": queued, "recipientStatus": messages.recipient_status(agents_root, to)}


def mention_as(runtime_root: Path, agents_root: Path, identity: dict[str, Any] | None, chat: str | None, to: str,
               text: str | None, path: Path | None, actor: str | None, mention_id: str | None = None,
               attachments: list[Any] | None = None, execution: dict[str, Any] | None = None) -> dict[str, Any]:
    """`messages.py mention`: only the Human mentions, from an owner's chat; an owner run writes with `send --to`."""
    if identity is not None:
        raise ContractError("team_actor_invalid", "An agent run sends to another owner with send --to; mention is the Human's")
    messages.act_as(identity, actor, "mention")
    if not chat:
        raise ContractError("team_agent_required", "Name the owner whose chat the mention was written in with --agent")
    return mention(runtime_root, agents_root, chat, to, messages.message_text(text, path), mention_id=mention_id,
                   attachments=attachments, execution=execution)
