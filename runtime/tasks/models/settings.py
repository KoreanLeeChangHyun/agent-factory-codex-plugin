"""The project's model, provider and execution settings, owned by the plugin (P11: K13, K22, K24, K30; decision Q2).

`<runtimeRoot>/model-settings.json` holds the values every send path applies, whichever host sends:

- `roles`: each role's applied default model, effort and Fast (the Human's role settings; Q2 keeps named presets and
  sets as extension input templates, and the values they apply are stored here). `fastModes` keeps the per-model
  Fast choices those settings carried.
- `sessions`: the model one conversation runs on, chosen for it (`sessionModels`), with its helper models.
- `execution`: the project's Work isolation default and per-agent choices (K30, read by `execution.requests`).
- `hire`: the role-pool hiring defaults an earlier version used when a hire named no settings (K22); kept as
  recorded data, nothing reads it now.
- `observedModels`: the models the host observed its providers offer (provider CLIs stay the host's, Q4).

Account windows are account-wide and live in the runtime home (`adapters.catalog`). `settings.py import` takes the
extension's former VS Code settings and globalState/workspaceState values once, without loss: the payload is kept
verbatim beside the settings and only values the plugin does not hold yet are applied. Old keys are not deleted.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from adapters import catalog
from execution.providers import policy
from storage import files
from storage.errors import ContractError
from tasks.models import candidates

FILE = "model-settings.json"
IMPORTS = "model-settings-imports"
SECTIONS = ("roles", "fastModes", "sessions", "execution", "hire", "observedModels")
AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HIRE_PROFILES = ("work", "workLight", "verification", "explore", "scribe", "designer", "resolver")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")


def path(runtime_root: Path) -> Path:
    return Path(runtime_root) / FILE


def empty() -> dict[str, Any]:
    return {"schemaVersion": 1, "kind": "model-settings", "revision": 0, "updatedAt": None, "imports": [],
            **{section: {} for section in SECTIONS}}


def load(runtime_root: Path) -> dict[str, Any]:
    """The stored settings; absent settings read as empty (revision 0)."""
    file = path(runtime_root)
    if not file.exists():
        return empty()
    value = files.safe_read_json(file)
    if not isinstance(value, dict) or value.get("kind") != "model-settings":
        raise ContractError("model_settings_invalid", "The stored model settings are unreadable")
    return {**empty(), **value}


def work_isolation(runtime_root: Path, agent_id: str | None) -> bool | None:
    """The Work isolation a Main send applies when it captured none: the agent's own choice, else the project's."""
    execution = load(runtime_root).get("execution") or {}
    chosen = (execution.get("sessionWorkIsolation") or {}).get(agent_id) if agent_id else None
    return chosen if isinstance(chosen, bool) else execution.get("workIsolation") if isinstance(execution.get("workIsolation"), bool) else None


def hire_default(runtime_root: Path, profile: str) -> dict[str, Any] | None:
    """The role-pool hiring settings for a profile, or None when the Human set none."""
    value = (load(runtime_root).get("hire") or {}).get(profile)
    return dict(value) if isinstance(value, dict) else None


# --- validation -------------------------------------------------------------------------------------------------------

def _model_setting(value: Any, where: str, *, extra: tuple[str, ...] = ()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContractError("model_settings_invalid", where + " must be an object")
    unknown = set(value) - {"model", "reasoningEffort", "fast", *extra}
    if unknown:
        raise ContractError("model_settings_invalid", where + " has unknown fields " + ", ".join(sorted(unknown)))
    model, effort = value.get("model"), value.get("reasoningEffort")
    if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 100):
        raise ContractError("model_settings_invalid", where + " model must be a nonempty model ID")
    if effort is not None and (not isinstance(effort, str) or not re.fullmatch(r"[a-z]{1,16}", effort)):
        raise ContractError("model_settings_invalid", where + " reasoningEffort is invalid")
    if value.get("fast") is not None and not isinstance(value["fast"], bool):
        raise ContractError("model_settings_invalid", where + " fast must be a boolean")
    return {key: item for key, item in value.items() if item is not None}


def _role(name: str, value: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", name):
        raise ContractError("model_settings_invalid", "role names are identifiers")
    if name in candidates.ROLES:
        try:
            return candidates.validate({name: value})[name]
        except ValueError as error:
            raise ContractError("model_settings_invalid", str(error)) from error
    return _model_setting(value, name)


def _agent(name: Any) -> str:
    if not isinstance(name, str) or not AGENT_ID.fullmatch(name):
        raise ContractError("model_settings_invalid", "agent IDs must match the runtime agent ID")
    return name


def _invalid(where: str):
    raise ContractError("model_settings_invalid", where)


def _flags(value: Any, where: str) -> dict[str, bool]:
    """A map of names to booleans."""
    if not isinstance(value, dict) or not all(isinstance(key, str) and isinstance(item, bool) for key, item in value.items()):
        _invalid(where + " must map names to booleans")
    return dict(value)


def _hire(profile: str, value: Any) -> dict[str, Any]:
    if profile not in HIRE_PROFILES:
        _invalid("hire profiles are " + ", ".join(HIRE_PROFILES))
    setting = _model_setting(value, "hire " + profile, extra=("provider", "sandbox", "approvalPolicy"))
    # A recorded hiring default keeps the rule the earlier role pool applied; nothing reads it now.
    if not setting.get("model") or setting.get("provider") not in catalog.PROVIDERS \
            or setting.get("sandbox") not in SANDBOXES or setting.get("approvalPolicy") not in ("bypass", "required"):
        _invalid("hire " + profile + " needs model, provider, sandbox and approvalPolicy")
    return setting


def _session(agent_id: str, value: Any) -> dict[str, Any]:
    where = "session " + _agent(agent_id)
    if not isinstance(value, dict):
        _invalid(where + " must be an object")
    helpers = value.get("helpers")
    if helpers is not None and not isinstance(helpers, dict):
        _invalid(where + " helpers must map roles to settings")
    setting = _model_setting({key: item for key, item in value.items() if key != "helpers"}, where)
    return {**setting, **({"helpers": {role: _role(role, item) for role, item in helpers.items()}} if helpers else {})}


def _fast_modes(name: str, value: Any) -> dict[str, Any]:
    if name == "byModel":
        return _flags(value, "fastModes byModel")
    if name == "byRoleModel" and isinstance(value, dict):
        return {role: _flags(item, "fastModes byRoleModel " + str(role)) for role, item in value.items()}
    return _invalid("fastModes holds byRoleModel and byModel maps")


def _execution(name: str, value: Any) -> Any:
    if name == "workIsolation" and isinstance(value, bool):
        return value
    if name == "sessionWorkIsolation":
        return {_agent(agent): flag for agent, flag in _flags(value, "sessionWorkIsolation").items()}
    return _invalid("execution holds a workIsolation boolean and a sessionWorkIsolation map")


def _observed(name: str, value: Any) -> Any:
    if name in ("checkedAt", "availability", "source") and isinstance(value, str):
        return value
    if name == "candidates" and isinstance(value, list) and all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in value):
        return [dict(item) for item in value]
    return _invalid("observedModels holds checkedAt, availability, source and a candidates list of {id}")


CHECKS = {"roles": _role, "sessions": _session, "hire": _hire, "fastModes": _fast_modes, "execution": _execution,
          "observedModels": _observed}


def _entries(section: str, value: dict[str, Any]) -> dict[str, Any]:
    """One section's entries, validated; a None value removes the entry."""
    return {name: (None if item is None else CHECKS[section](name, item)) for name, item in value.items()}


def _merge(document: dict[str, Any], patch: dict[str, Any], *, only_missing: bool = False) -> list[str]:
    applied = []
    for section, value in patch.items():
        current = document.setdefault(section, {})
        if value is None:
            if not only_missing and current:
                document[section] = {}
                applied.append(section)
            continue
        for name, item in _entries(section, value).items():
            if only_missing and name in current:
                continue
            if item is None:
                if current.pop(name, None) is not None:
                    applied.append(section + "." + name)
            elif current.get(name) != item:
                current[name] = item
                applied.append(section + "." + name)
    return applied


def _patch(value: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(value, dict):
        raise ContractError("model_settings_invalid", "settings input must be a JSON object")
    unknown = set(value) - {*SECTIONS, "accountUsage"}
    if unknown:
        raise ContractError("model_settings_invalid", "unknown settings sections " + ", ".join(sorted(unknown)))
    for section in SECTIONS:
        if value.get(section) is not None and not isinstance(value[section], dict):
            raise ContractError("model_settings_invalid", section + " must be an object or null")
    accounts = value.get("accountUsage") or {}
    if not isinstance(accounts, dict) or not all(isinstance(item, dict) for item in accounts.values()):
        raise ContractError("model_settings_invalid", "accountUsage maps accounts to their windows")
    return {section: value[section] for section in SECTIONS if section in value}, accounts


def _write(runtime_root: Path, change, *, expected_revision: int | None = None) -> tuple[dict[str, Any], Any]:
    file = path(runtime_root)
    with files.file_lock(Path(runtime_root) / ".model-settings.lock"):
        document = load(runtime_root)
        if expected_revision is not None and expected_revision != document["revision"]:
            raise ContractError("model_settings_stale", f"settings changed (revision {document['revision']}); read them again")
        outcome = change(document)
        if outcome is not False:
            document["revision"] += 1
            document["updatedAt"] = files.now()
            files.atomic_write_json(file, document)
    return document, outcome


def _record_accounts(home: Any, accounts: dict[str, Any]) -> list[str]:
    recorded = []
    for account, windows in accounts.items():
        reported = windows.get("reportedAt")
        if catalog.record_account_usage(home, account, windows, reported_at=reported if type(reported) in (int, float) else None):
            recorded.append(account)
    return recorded


def update(runtime_root: Path, home: Any, value: Any, *, expected_revision: int | None = None) -> dict[str, Any]:
    """Apply a partial settings document (`settings.py set`); a null section or entry removes it."""
    patch, accounts = _patch(value)
    document, applied = _write(runtime_root, lambda current: _merge(current, patch) or False, expected_revision=expected_revision)
    recorded = _record_accounts(home, accounts)
    return {"schemaVersion": 1, "kind": "model-settings-update", "revision": document["revision"],
            "applied": applied or [], "accountsRecorded": recorded}


# Extension payload (`settings.py import`): VS Code settings and global/workspace state, read once by the host.
IMPORT_FIELDS = {"roleDefaults", "sessionModels", "workIsolation", "sessionWorkIsolation", "hireDefaults", "accountUsage",
                 "modelCatalog"}


def _from_extension(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]]]:
    """Map the extension's values onto settings sections; entries that fail validation are listed, not dropped silently."""
    sections: dict[str, Any] = {}
    skipped = []
    defaults = payload.get("roleDefaults") if isinstance(payload.get("roleDefaults"), dict) else {}
    roles = {name: value for name, value in defaults.items() if name not in ("fastByRoleModel", "fastByModel")
             and isinstance(value, dict) and value}
    fast = {"byRoleModel": defaults.get("fastByRoleModel"), "byModel": defaults.get("fastByModel")}
    candidates_by_section = {
        "roles": roles,
        "fastModes": {name: value for name, value in fast.items() if isinstance(value, dict) and value},
        "sessions": payload.get("sessionModels") if isinstance(payload.get("sessionModels"), dict) else {},
        "execution": {key: payload[key] for key in ("workIsolation", "sessionWorkIsolation") if key in payload},
        "hire": payload.get("hireDefaults") if isinstance(payload.get("hireDefaults"), dict) else {},
        "observedModels": payload.get("modelCatalog") if isinstance(payload.get("modelCatalog"), dict) else {},
    }
    for section, entries in candidates_by_section.items():
        accepted = {}
        for name, value in entries.items():
            if section == "observedModels" and name not in ("checkedAt", "availability", "source", "candidates"):
                continue
            try:
                _entries(section, {name: value})
            except ContractError as error:
                skipped.append({"field": section + "." + str(name), "reason": error.message})
                continue
            accepted[name] = value
        if accepted:
            sections[section] = accepted
    accounts = payload.get("accountUsage") if isinstance(payload.get("accountUsage"), dict) else {}
    accounts = {name: value for name, value in accounts.items() if isinstance(value, dict)}
    return sections, accounts, skipped


def import_values(runtime_root: Path, home: Any, payload: Any, *, force: bool = False) -> dict[str, Any]:
    """Take the extension's settings once; the payload is kept verbatim and plugin values are never overwritten
    unless `force` is given."""
    if not isinstance(payload, dict) or payload.get("kind") != "extension-settings" or payload.get("schemaVersion") != 1:
        raise ContractError("model_settings_import_invalid", "import an extension-settings payload with schemaVersion 1")
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    sections, accounts, skipped = _from_extension(payload)
    import_id = "import-" + uuid.uuid4().hex[:12]
    kept = Path(runtime_root) / IMPORTS / (import_id + ".json")

    def change(document):
        if document["imports"] and not force:
            return False
        kept.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        files.atomic_write_json(kept, payload)
        applied = _merge(document, sections, only_missing=not force)
        document["imports"].append({"importId": import_id, "sha256": digest, "path": str(kept), "applied": applied,
                                    "skipped": skipped, "unmapped": sorted(set(payload) - IMPORT_FIELDS - {"kind", "schemaVersion"}),
                                    "importedAt": files.now(), "force": force})
        return applied

    document, applied = _write(runtime_root, change)
    if applied is False:
        return {"schemaVersion": 1, "kind": "model-settings-import", "status": "already-imported", "revision": document["revision"],
                "imports": document["imports"], "applied": [], "skipped": [], "accountsRecorded": []}
    recorded = _record_accounts(home, accounts)
    return {"schemaVersion": 1, "kind": "model-settings-import", "status": "imported", "importId": import_id,
            "revision": document["revision"], "sha256": digest, "path": str(kept), "applied": applied, "skipped": skipped,
            "accountsRecorded": recorded, "unmapped": document["imports"][-1]["unmapped"]}


def overview(runtime_root: Path, home: Any, *, now_ms: float | None = None) -> dict[str, Any]:
    """Settings with what the catalog and the switch policy derive from them (`settings.py show`, catalog snapshot)."""
    document = load(runtime_root)
    models = catalog.observed_models(document.get("observedModels"))
    accounts = catalog.account_usage(home)
    switch = policy.state(accounts, [item["id"] for item in models], catalog=catalog, now_ms=now_ms)
    notices = policy.notices(Path(runtime_root))
    return {"settings": {section: document.get(section) or {} for section in SECTIONS},
            "revision": document["revision"], "updatedAt": document.get("updatedAt"), "imports": document["imports"],
            "models": models, "roleFallback": dict(catalog.ROLE_FALLBACK),
            "fallbackCandidates": {role: [dict(item) for item in items] for role, items in catalog.FALLBACK_CANDIDATES.items()},
            "accountUsage": accounts, "providerSwitch": {**switch, "lastNotice": notices[-1] if notices else None,
                                                         "notices": len(notices)}}
