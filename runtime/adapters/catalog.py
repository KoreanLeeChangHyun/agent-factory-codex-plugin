"""The plugin's one model catalog: model→provider, model vendor, the fallback tables and account usage (P11, K24).

- Model→provider is one prefix rule (`provider_of`); `adapters.provider_for` and the affinity table use it.
- `ROLE_FALLBACK` is the role→role setting fallback (Explorer and Scribe use the Worker's settings, the Worker the
  Expert's); `FALLBACK_CANDIDATES` is the ordered per-role model ranking the automatic provider switch picks from
  (the researched Maestro ranking, extension `maestro-selection.ts`, copied unchanged until E5 reads it from here).
- The models a host can use are observed by the host (bootstrap exception Q4) and stored with the model settings;
  this module never runs a provider CLI.
- Account usage is account-wide, so it is kept once per runtime home (`cache/account-usage.json`), in the shape of
  the extension's former `agentFactory.accountUsage.v1`: account → 5-hour and weekly windows plus `reportedAt` (ms).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

# Model identifier prefix that selects each non-default provider. Antigravity also serves other
# families; `antigravity/<id>` names such a model explicitly (e.g. antigravity/claude-sonnet-4-6).
PREFIXES = {"antigravity": ("antigravity/", "gemini-"), "claude": ("claude-",)}
PROVIDERS = ("codex", *PREFIXES)
ANY_MODEL = ("antigravity",)
ROLE_FALLBACK = {"explore": "workLight", "scribe": "workLight", "workLight": "work"}
ACCOUNT_USAGE = ("cache", "account-usage.json")
WINDOWS = ("fiveHour", "weekly")


def provider_of(model: str) -> str:
    """The provider that runs a model ID; plain IDs without a known prefix are Codex's."""
    return next((name for name, prefixes in PREFIXES.items() if model.startswith(prefixes)), "codex")


def vendor_of(model: str) -> str:
    """Who made the model, whichever CLI runs it: Antigravity's Claude is still Anthropic's."""
    identifier = model[len("antigravity/"):] if model.startswith("antigravity/") else model
    if identifier.startswith("claude-"):
        return "anthropic"
    if identifier.startswith("gemini-"):
        return "google"
    return "openai" if identifier.startswith(("gpt-", "codex-")) or identifier[:1] == "o" and identifier[1:2].isdigit() else "other"


def _c(model: str, effort: str | None = None, fast: bool = False) -> dict[str, Any]:
    return {"model": model, **({"reasoningEffort": effort} if effort else {}), "fast": fast}


def _ag(model: str) -> dict[str, Any]:
    # Antigravity's Claude IDs carry their effort; it is recorded because a copied set needs one per role.
    effort = model.rsplit("-", 1)[-1]
    return _c("antigravity/" + model, effort if effort in ("low", "medium", "high") else None)


# Ordered candidates per role; the first offered one on a provider with quota left is the fallback.
FALLBACK_CANDIDATES: dict[str, tuple[dict[str, Any], ...]] = {
    "main": (_c("gpt-6-astra", "medium"), _c("claude-opus-5-5", "medium"), _c("gpt-6.1-sol", "high"), _c("claude-sonnet-5-5", "high"),
             _ag("claude-opus-5-5-medium"), _c("gemini-4-argon", "high"), _ag("claude-sonnet-5-5-high"), _c("gemini-3.8-flash", "high")),
    "router": (_c("gpt-6-luna", "low", fast=True), _c("claude-haiku-5-5")),
    "work": (_c("claude-opus-5-5", "high"), _c("claude-sonnet-5-5", "high"), _c("gpt-6-astra", "high"), _c("gpt-6.1-sol", "high"),
             _ag("claude-opus-5-5-high"), _c("gemini-4-argon", "high"), _ag("claude-sonnet-5-5-high"), _c("gemini-3.8-flash", "high")),
    "workLight": (_c("claude-sonnet-5-5", "medium"), _c("gpt-6.1-sol", "medium"), _ag("claude-sonnet-5-5-medium"), _c("gemini-3.8-flash", "high"),
                  _c("gpt-6-luna", "high")),
    "verification": (_c("gpt-6-astra", "high"), _c("claude-opus-5-5", "high"), _c("gpt-6.1-sol", "high"), _ag("claude-opus-5-5-high"),
                     _c("gemini-4-argon", "high"), _c("claude-sonnet-5-5", "high"), _ag("claude-sonnet-5-5-high"), _c("gemini-3.8-flash", "high")),
    "explore": (_c("gpt-6-luna", "medium"), _c("claude-haiku-5-5"), _c("gemini-3.8-flash", "medium"), _c("claude-sonnet-5-5", "low"),
                _ag("claude-sonnet-5-5-low")),
    "scribe": (_c("claude-sonnet-5-5", "medium"), _c("gpt-6.1-sol", "low"), _c("gemini-3.8-flash", "medium"), _ag("claude-sonnet-5-5-medium"),
               _c("gpt-6-luna", "high")),
    # Image tools exist only for OpenAI and Google models (Human request 2026-10-21, message c1c85ffb).
    "designer": (_c("gpt-6.1-sol", "medium"), _c("gemini-3.8-flash", "high"), _c("gpt-6-luna", "high"), _c("gemini-4-argon", "medium")),
    "resolver": (_c("claude-fable-5-1", "high"), _c("gpt-6-astra", "high"), _c("claude-opus-5-5", "high"), _ag("claude-opus-5-5-high"),
                 _c("gemini-4-argon", "high"), _c("gpt-6.1-sol", "high"), _c("claude-sonnet-5-5", "high"), _ag("claude-sonnet-5-5-high"),
                 _c("gemini-3.8-flash", "high")),
}


def observed_models(observed: Any) -> list[dict[str, Any]]:
    """The host-observed model candidates, each with its provider and vendor; an absent catalog lists none."""
    candidates = observed.get("candidates") if isinstance(observed, dict) else None
    result = []
    for item in candidates if isinstance(candidates, list) else ():
        identifier = item.get("id") if isinstance(item, dict) else None
        if isinstance(identifier, str) and identifier:
            result.append({**item, "provider": item.get("provider") or provider_of(identifier), "vendor": vendor_of(identifier)})
    return result


def _account_file(home: Path | str | None) -> Path:
    # Storage loads the POSIX runtime; it is imported on use so `import adapters` stays portable (sandbox diagnostics).
    from storage import paths
    return paths.home_path(home).joinpath(*ACCOUNT_USAGE)


def window_limits(value: Any) -> dict[str, float]:
    """The valid 5-hour and weekly fields of one usage report (percent 0–100, resets in Unix seconds)."""
    limits: dict[str, float] = {}
    for window in WINDOWS:
        used, resets = (value or {}).get(window + "UsedPercent"), (value or {}).get(window + "ResetsAt")
        if type(used) in (int, float) and 0 <= used <= 100:
            limits[window + "UsedPercent"] = used
        if type(resets) in (int, float) and resets > 0:
            limits[window + "ResetsAt"] = resets
    return limits


def account_usage(home: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Every account's latest windows; unreadable or absent records read as none."""
    from storage import paths
    try:
        value = paths.read(_account_file(home))
    except (OSError, ValueError):
        return {}
    accounts = value.get("accounts") if isinstance(value, dict) else None
    return {name: item for name, item in (accounts or {}).items()
            if isinstance(name, str) and isinstance(item, dict) and type(item.get("reportedAt")) in (int, float)}


def record_account_usage(home: Path | str | None, account: str, limits: dict[str, Any], *,
                         reported_at: float | None = None) -> dict[str, Any] | None:
    """Merge one account's reported windows (newer reports win); returns the account's record, or None when empty."""
    windows = window_limits(limits)
    if not isinstance(account, str) or not account or not windows:
        return None
    from storage import files, paths
    reported = reported_at if reported_at is not None else time.time() * 1000
    file = _account_file(home)
    paths.mkdir(file.parent)
    with files.file_lock(file.parent / ".account-usage.lock"):
        accounts = account_usage(home)
        previous = accounts.get(account) or {}
        if previous.get("reportedAt", 0) > reported:
            return previous
        accounts[account] = {**previous, **windows, "reportedAt": reported}
        paths.write(file, {"schemaVersion": 1, "kind": "account-usage", "accounts": accounts})
    return accounts[account]
