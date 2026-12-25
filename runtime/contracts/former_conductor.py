"""Stored names and values that still carry the removed conductor's name (사용자님 2026-12-20, message 98f90619).

The conductor is gone, but its word is written in the user's existing data, so the plugin keeps these values and
reads them only from here. Rename none of them: that would lose the data or the setting they are stored under.
"""
from __future__ import annotations

# The project's queue ledger file (`owners.queue.sends`); existing ledgers keep their inputs.
LEDGER_FILE = "conductor-queue.sqlite3"
# The removed conductor's designation record, read-only (`owners.former_conductor`).
DESIGNATION_FILE = "conductor.json"
# Titles the old conductor chats were recorded under.
CHAT_TITLE = "지휘자"
DEMOTED_CHAT_TITLE = "지휘자 (정리됨)"
# A role's stored `selection` when the owner chooses among its registered models (`tasks.models.candidates`).
OWNER_CHOOSES = "conductor"
