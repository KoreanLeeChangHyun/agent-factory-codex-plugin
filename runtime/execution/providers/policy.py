"""Automatic provider switch and provider handoff policy (P11: K12, K20, K2; decision Q1).

Human decision 2026-10-18 (message 73404444): when a provider's usage limit runs out, every role, the owner
included, moves to the same role's model on a provider with quota left, and the Human is told about each switch.
Q1 (2026-12-01, message 04983be7) moved the rule into the plugin so it applies to every send (extension UI, MCP, CLI,
queue ledger) and leaves a switch notice off-screen as well: the accepted run's ack carries `providerSwitch`, and
`<runtimeRoot>/provider-switches.jsonl` keeps every applied switch.

The rule and the tables are the plugin's; the inputs come from the catalog (`adapters.catalog`: model→provider and the
per-role fallback ranking), the account windows runs and hosts reported, and the host-observed model list stored with
the model settings. Without an observed model list nothing switches: a role without a fallback keeps its model and
the run reports the provider's refusal, as before.

The functions taking `catalog` are pure. `before_send`, `undo` and `notify` run inside `runs.submit` and reach the
catalog and the model settings through the runs host (execution may not import adapters or tasks).
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Iterable

from storage.errors import ContractError

# A window at or above this share counts as used up for new work; a longer run would stop before it finishes.
QUOTA_EXHAUSTED_PERCENT = 95
WINDOW_MS = {"fiveHour": 5 * 3600_000, "weekly": 7 * 24 * 3600_000}
# A task stopped by a used-up provider moves to another provider at most this many times (Human decision 2026-10-18).
QUOTA_HANDOFFS = 2
AUTHORIZATION = "Human decision 2026-10-18, message 73404444: switch providers automatically when quota runs out"
NOTICES = "provider-switches.jsonl"


def exhausted_providers(accounts: dict[str, Any], now_ms: float | None = None) -> set[str]:
    """Accounts whose 5-hour or weekly window is used up now. A window past its reset time has refilled."""
    now = time.time() * 1000 if now_ms is None else now_ms
    exhausted = set()
    for account, usage in (accounts or {}).items():
        for window, length in WINDOW_MS.items():
            used, resets = usage.get(window + "UsedPercent"), usage.get(window + "ResetsAt")
            if type(used) not in (int, float) or used < QUOTA_EXHAUSTED_PERCENT:
                continue
            # resetsAt is Unix seconds; without it, the report itself ages out after one window.
            refilled = resets * 1000 if type(resets) in (int, float) and resets > 0 else usage.get("reportedAt", 0) + length
            if refilled > now:
                exhausted.add(account)
    return exhausted


def fallback_model(role: str, exhausted: Iterable[str], available: Iterable[str], *, catalog) -> dict[str, Any] | None:
    """The role's best candidate outside the used-up providers among the models the host offers."""
    offered, used_up = set(available), set(exhausted)
    for candidate in catalog.FALLBACK_CANDIDATES.get(role, ()):
        if candidate["model"] in offered and catalog.provider_of(candidate["model"]) not in used_up:
            return dict(candidate)
    return None


def provider_fallback_models(available: Iterable[str], exhausted: Iterable[str] = (), *, catalog) -> dict[str, dict[str, Any]]:
    """Read-only preview of the exact fallback each role takes when each provider is used up."""
    available, exhausted = list(available), set(exhausted)
    preview = {}
    for role in (*catalog.FALLBACK_CANDIDATES, "direct"):
        # Direct-mode sends use the primary session's fallback policy.
        options = {provider: fallback_model("main" if role == "direct" else role, exhausted | {provider}, available, catalog=catalog)
                   for provider in catalog.PROVIDERS}
        preview[role] = {provider: setting for provider, setting in options.items() if setting}
    return preview


def switch_role_models(models: dict[str, Any], exhausted: Iterable[str], available: Iterable[str], *,
                       catalog) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Role settings with every role on a used-up provider moved to its fallback; a role without one keeps its model."""
    exhausted, available = set(exhausted), list(available)
    if not exhausted:
        return models, []
    result, switches = dict(models), []
    for role, setting in models.items():
        model = setting.get("model") if isinstance(setting, dict) else None
        if not isinstance(model, str) or not model or catalog.provider_of(model) not in exhausted:
            continue
        fallback = fallback_model(role, exhausted, available, catalog=catalog)
        if not fallback:
            continue
        result[role] = fallback
        switches.append({"role": role, "from": model, "to": fallback["model"], "provider": catalog.provider_of(model)})
    return result, switches


def quota_handoff_allowed(handoffs: Iterable[dict[str, Any]]) -> bool:
    """A task moves on a quota stop at most `QUOTA_HANDOFFS` times; Human handoffs are not counted."""
    return sum(1 for item in handoffs or () if isinstance(item, dict) and item.get("trigger") == "quota") < QUOTA_HANDOFFS


def quota_handoff_target(role: str, failed_provider: str | None, exhausted: Iterable[str], available: Iterable[str], *,
                         catalog) -> dict[str, Any] | None:
    """The model a quota-stopped task of `role` continues on: its fallback on a provider other than the failed one."""
    used_up = set(exhausted) | ({failed_provider} if failed_provider else set())
    target = fallback_model(role, used_up, available, catalog=catalog)
    return target if target and catalog.provider_of(target["model"]) != failed_provider else None


def state(accounts: dict[str, Any], available: Iterable[str], *, catalog, now_ms: float | None = None) -> dict[str, Any]:
    """The switch state shown in the catalog snapshot and `settings.py show`."""
    exhausted = exhausted_providers(accounts, now_ms)
    available = list(available)
    return {"quotaExhaustedPercent": QUOTA_EXHAUSTED_PERCENT, "exhaustedProviders": sorted(exhausted),
            "quotaHandoffLimit": QUOTA_HANDOFFS, "fallbacks": provider_fallback_models(available, exhausted, catalog=catalog)}


# --- The send path (runs.submit) -------------------------------------------------------------------------------------

def _available(runtime, runtime_root: Path) -> list[str]:
    settings = runtime.task_model_settings.load(runtime_root)
    return [item["id"] for item in runtime.adapters.catalog.observed_models(settings.get("observedModels"))]


def _already_accepted(runtime, project_root: Path, args) -> bool:
    dispatch_id = getattr(args, "dispatch_id", None)
    if not dispatch_id or not runtime.session_file(project_root, args.agent).parent.is_dir():
        return False
    return any(value.get("dispatchId") == dispatch_id for value in runtime.iter_run_states(project_root, args.agent))


def _migrate(runtime, args, to_model: str, reasoning_effort: str | None, reference: str) -> dict[str, Any]:
    from execution.providers import migration as provider_migration
    move = argparse.Namespace(**{**vars(args), "to_model": to_model, "reasoning_effort": reasoning_effort,
                                 "authorization_reference": reference})
    return provider_migration.migrate(runtime, move)


def before_send(runtime, args, new_agent: bool) -> dict[str, Any] | None:
    """Apply the automatic switch and a requested provider move before a run is accepted; None when nothing changed.

    Changes `args` (model, effort, Fast, role models) in place. A Main conversation bound to another provider moves in
    the same command (`exec.py migrate` semantics); `undo` returns it when the run is then refused.
    """
    reference = getattr(args, "provider_move_reference", None)
    if reference is not None and (not isinstance(reference, str) or not reference.strip()):
        raise ContractError("migration_reference_invalid", "A provider move needs the source of the Human decision")
    project_root = runtime.resolve_project_root(args.project_root)
    binding = runtime.runtime_paths.resolve(project_root)
    exhausted = exhausted_providers(runtime.adapters.catalog.account_usage(binding["home"])) if binding.get("runtimeRoot") else set()
    if not exhausted and reference is None:
        return None
    session = None if new_agent else runtime.load_session(project_root, args.agent)
    role = args.role if new_agent else session.get("role")
    record: dict[str, Any] = {"schemaVersion": 1, "kind": "provider-switch", "agentId": args.agent,
                              "exhaustedProviders": sorted(exhausted), "switches": [], "migration": None}
    kept = None  # The send's own model fields before the switch replaced them.
    if exhausted and not _already_accepted(runtime, project_root, args):
        catalog = runtime.adapters.catalog
        available = _available(runtime, Path(binding["runtimeRoot"]))
        own = getattr(args, "model", None) or (session or {}).get("model")
        own_role = "main" if role == "main" else (getattr(args, "work_profile", None) or role)
        fallback = fallback_model(own_role, exhausted, available, catalog=catalog) if own and catalog.provider_of(own) in exhausted else None
        bound = bool(session and session.get("sessionId"))
        if fallback and (not bound or role == "main"):
            kept = {name: getattr(args, name, None) for name in ("model", "reasoning_effort", "fast")}
            record["switches"].append({"role": own_role, "from": own, "to": fallback["model"], "provider": catalog.provider_of(own)})
            args.model, args.reasoning_effort = fallback["model"], fallback.get("reasoningEffort")
            args.fast = True if fallback.get("fast") else None
        models = getattr(args, "agent_models", None)
        try:
            captured = json.loads(models) if models is not None else None
        except ValueError:
            captured = None  # The request validation reports the malformed value.
        if isinstance(captured, dict):
            switched, switches = switch_role_models(captured, exhausted, available, catalog=catalog)
            if switches:
                args.agent_models = json.dumps(switched)
                record["switches"].extend(switches)
    if session and session.get("sessionId") and getattr(args, "model", None) \
            and runtime.adapters.catalog.provider_of(args.model) != session.get("provider", "codex"):
        # Move and send are one command (K2): the move is returned when the run is refused.
        if reference is not None:
            record["migration"] = _migrate(runtime, args, args.model, getattr(args, "reasoning_effort", None), reference)
        elif kept is not None and role == "main":
            try:
                record["migration"] = _migrate(runtime, args, args.model, getattr(args, "reasoning_effort", None), AUTHORIZATION)
            except ContractError as error:
                # The conversation cannot move now (busy, an unstarted move): it stays, as before the switch existed.
                record["switches"].pop(0)
                record["skipped"] = {"role": "main", "code": error.code}
                for name, value in kept.items():
                    setattr(args, name, value)
    if not record["switches"] and not record["migration"]:
        return None
    args.provider_switch = {key: record[key] for key in ("exhaustedProviders", "switches", "migration", "skipped") if key in record}
    return record


def undo(runtime, args, record: dict[str, Any] | None) -> None:
    """Return a provider move made by `before_send` when the run it was for was not accepted."""
    if record and record.get("migration"):
        from execution.providers import migration as provider_migration
        provider_migration.undo(runtime, runtime.resolve_project_root(args.project_root), args.agent, record["migration"])


def notify(runtime, args, record: dict[str, Any] | None, run_id: str | None = None) -> None:
    """Keep the applied switch as an off-screen notice; screens show the latest one from the catalog snapshot."""
    if not record:
        return
    runtime_root = Path(runtime.runtime_paths.resolve(runtime.resolve_project_root(args.project_root))["runtimeRoot"])
    notice = {**record, "runId": run_id, "dispatchId": getattr(args, "dispatch_id", None), "recordedAt": runtime.now()}
    with runtime.file_lock(runtime_root / (NOTICES + ".lock")), (runtime_root / NOTICES).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(notice, sort_keys=True, ensure_ascii=False) + "\n")


def notices(runtime_root: Path) -> list[dict[str, Any]]:
    """Every recorded switch notice, oldest first; unreadable lines are skipped."""
    path = Path(runtime_root) / NOTICES
    result = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            result.append(value)
    return result
