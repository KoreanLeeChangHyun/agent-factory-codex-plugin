"""Codex account usage (P11, K23): the 5-hour and weekly windows of the provider account.

Codex runs report no account windows yet; the host reads them (Codex app-server) and reports them with
`settings.py set`.
The windows are stored once per runtime home by `adapters.catalog`; the automatic provider switch reads them there.
"""
from __future__ import annotations

from typing import Any

from adapters import catalog

ACCOUNT = "codex"


def record(home: Any, event: Any, *, reported_at: float | None = None) -> dict[str, Any] | None:
    """Store the windows of one `provider.rate_limits` event. Other events change nothing, and a failed write never
    fails the run that reported it."""
    if not isinstance(event, dict) or event.get("type") != "provider.rate_limits":
        return None
    try:
        return catalog.record_account_usage(home, ACCOUNT, event, reported_at=reported_at)
    except (OSError, ValueError):
        return None
