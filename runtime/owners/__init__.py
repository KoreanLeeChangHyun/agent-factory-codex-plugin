"""Owner–helper coordination: rooms, direct messages, claims, reservations, the queue ledger and Work Units.

An owner (담당자) is a Main session; the helpers (보조자) it dispatches are performer runs. Two names stay because stored
records use them: an internal session `<primary>-c<N>` belongs to the chat's first session `<primary>` (`primary_of`),
and an owner's reservations are kept in the room folder `owners-<primary>` (`owners_room`). Records of
earlier versions' chats are read only through `owners.former_conductor`.
"""
from __future__ import annotations

import re

OWNERS_PREFIX = "owners-"
# An internal Main session of one chat: `<primary>-c<N>` (extension session-controller.ts INTERNAL_SESSION).
LANE = re.compile(r"^(.+)-c(\d+)$")


def primary_of(agent_id: str) -> str:
    """The chat's first session: itself, or the session an internal `-c<N>` session belongs to."""
    match = LANE.fullmatch(agent_id or "")
    return match.group(1) if match else agent_id


def owners_room(agent_id: str) -> str:
    """The room folder that keeps an owner's reservations (`owners-<primary>`, the name earlier records use)."""
    return OWNERS_PREFIX + primary_of(agent_id)
