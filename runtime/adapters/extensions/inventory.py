"""`exec.py extensions`: the Skills, MCP servers and hooks a provider uses, for the chat's `/skills`, `/mcp` and `/hooks`
(design-main-chat 30). Each provider's own files stay the source of truth; Codex is asked through a short-lived
app-server, which reports its hooks with their trust state, its MCP servers with tools and sign-in state, and writes
its own `config.toml`. Agent Factory's runtime hooks are listed apart from the Human's and cannot be switched off.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Any

from execution.context import input_references
from adapters.extensions import mcp_servers

PROVIDERS = ("claude", "codex", "antigravity")
INTERNAL_REASON = "Agent Factory runs this hook for its own work (team messages, role rules); it cannot be switched off here"
HOOK_REASONS = {
    "claude": {},
    "codex": {},
    "antigravity": {"runs": "agy reports no hook runs; only a PreToolUse hook that blocks a tool is shown, from the tool's error"},
}
CODEX_EVENTS = {"preToolUse": "PreToolUse", "postToolUse": "PostToolUse", "permissionRequest": "PermissionRequest",
                "preCompact": "PreCompact", "postCompact": "PostCompact", "sessionStart": "SessionStart", "sessionEnd": "SessionEnd",
                "userPromptSubmit": "UserPromptSubmit", "subagentStart": "SubagentStart", "subagentStop": "SubagentStop",
                "stop": "Stop", "interrupt": "Interrupt", "preModelRequest": "PreModelRequest", "postModelRequest": "PostModelRequest"}


class CodexSession:
    """One short-lived `codex app-server` for listing and writing Codex's own configuration."""

    def __init__(self, executable: str, cwd: Path):
        from adapters.codex.transport.rpc import Rpc
        self.process = subprocess.Popen([executable, "app-server", "--listen", "stdio://"], cwd=str(cwd), text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.rpc = Rpc(self.process)
        self.rpc.call("initialize", {"clientInfo": {"name": "agent_factory", "version": "0.1.0"},
                                     "capabilities": {"experimentalApi": True}}, timeout=30)
        self.rpc.write({"method": "initialized"})

    def mcp_status(self) -> list[dict[str, Any]]:
        found, cursor = [], None
        for _page in range(10):
            result = self.rpc.call("mcpServerStatus/list", {"detail": "toolsAndAuthOnly", **({"cursor": cursor} if cursor else {})}, timeout=60)
            found += [item for item in result.get("data") or [] if isinstance(item, dict)]
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return found

    def hooks(self, cwd: Path) -> list[dict[str, Any]]:
        result = self.rpc.call("hooks/list", {"cwds": [str(cwd)]}, timeout=30)
        return [hook for entry in result.get("data") or [] for hook in entry.get("hooks") or [] if isinstance(hook, dict)]

    def write_value(self, key: str, value: Any, file: str | None) -> None:
        self.rpc.call("config/value/write", {"keyPath": key, "value": value, "mergeStrategy": "upsert",
                                             **({"filePath": file} if file else {})}, timeout=30)

    def close(self) -> None:
        try:
            self.process.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()


# Skills ---------------------------------------------------------------------------------------------------------------
def _skill_dirs(provider: str, root: Path, working: Path, home: Path) -> list[tuple[Path, str, str]]:
    """(folder, source, name prefix) in the provider's discovery order (design-main-chat 30.2)."""
    if provider == "claude":
        _state, settings = mcp_servers.claude_paths(home)
        return ([(working / ".claude" / "skills", "project", ""), (settings / "skills", "user", "")]
                + [(folder / "skills", "plugin", plugin + ":") for plugin, folder in mcp_servers.claude_plugins(settings, root)])
    if provider == "codex":
        chain = input_references._repository_chain(working, root)
        return ([(folder / ".agents" / "skills", "project", "") for folder in chain]
                + [(folder / ".codex" / "skills", "project", "") for folder in chain]
                + [(home / ".agents" / "skills", "user", ""), (mcp_servers.codex_home(home) / "skills", "user", ""),
                   (Path("/etc/codex/skills"), "system", "")])
    from adapters.antigravity.command import SKILLS_ROOT
    return [(working / ".agents" / "skills", "project", ""), (home / ".agents" / "skills", "user", ""), (SKILLS_ROOT, "plugin", "")]


def _skills_of(provider: str, root: Path, working: Path, home: Path) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for folder, source, prefix in _skill_dirs(provider, root, working, home):
        try:
            children = sorted(child for child in folder.iterdir() if (child / "SKILL.md").is_file())
        except OSError:
            continue
        for child in children:
            text = input_references._read_text(child / "SKILL.md")
            if text is None:
                continue
            fields, body = input_references._frontmatter(text)
            name = prefix + (fields.get("name") or child.name)
            if name in found:
                continue
            implicit = fields.get("disable-model-invocation", "").lower() != "true"
            policy = input_references._read_text(child / "agents" / "openai.yaml") or ""
            if provider == "codex" and "allow_implicit_invocation: false" in policy:
                implicit = False
            found[name] = {"name": name, "description": (fields.get("description") or input_references._first_paragraph(body))[:500],
                           "source": source, "path": str(child / "SKILL.md"), "modelInvocation": implicit,
                           "userInvocable": fields.get("user-invocable", "").lower() != "false",
                           **({"argumentHint": fields["argument-hint"]} if fields.get("argument-hint") else {})}
    return found


def skills(provider: str, root: Path, working: Path, home: Path) -> dict[str, Any]:
    """Every Skill any provider reads, with the providers that read it; the current provider's own entry wins."""
    catalogs = {name: _skills_of(name, root, working, home) for name in PROVIDERS}
    names = sorted({skill for catalog in catalogs.values() for skill in catalog}, key=str.lower)
    items = []
    for name in names:
        entry = dict(catalogs[provider].get(name) or next(catalog[name] for catalog in catalogs.values() if name in catalog))
        entry["providers"] = [other for other in PROVIDERS if name in catalogs[other]]
        invocable = entry.pop("userInvocable")
        entry["available"] = provider in entry["providers"] and invocable
        if provider not in entry["providers"]:
            entry["reason"] = "This provider does not read the folder this Skill is in"
        elif not entry["available"]:
            entry["reason"] = "This Skill sets user-invocable: false; only the model can use it"
        items.append(entry)
    return {"items": items}


# Hooks ----------------------------------------------------------------------------------------------------------------
def _handlers(groups: Any, event: str, source: str, path: Path, enabled: bool) -> list[dict[str, Any]]:
    """Claude/Codex matcher groups or agy flat handler lists of one event."""
    items = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        handlers = group.get("hooks") if isinstance(group.get("hooks"), list) else [group]
        for handler in handlers:
            if isinstance(handler, dict) and (handler.get("command") or handler.get("type")):
                items.append({"event": event, **({"matcher": str(group["matcher"])} if group.get("matcher") not in (None, "", "*") else {}),
                              "command": str(handler.get("command") or handler.get("prompt") or handler.get("url") or handler.get("type"))[:500],
                              "type": str(handler.get("type") or "command"), "source": source, "path": str(path), "enabled": enabled})
    return items


def _claude_hooks(root: Path, home: Path) -> list[dict[str, Any]]:
    _state, settings = mcp_servers.claude_paths(home)
    files = [(settings / "settings.json", "user"), (root / ".claude" / "settings.json", "project"),
             (root / ".claude" / "settings.local.json", "local")]
    files += [(folder / "hooks" / "hooks.json", "plugin") for _plugin, folder in mcp_servers.claude_plugins(settings, root)]
    loaded = [(path, source, mcp_servers._read_json(path) or {}) for path, source in files]
    off = any(value.get("disableAllHooks") is True for _path, _source, value in loaded)
    items = []
    for path, source, value in loaded:
        for event, groups in (value.get("hooks") or {}).items():
            items += _handlers(groups, str(event), source, path, not off)
    from adapters.claude import policy
    from hooks import orchestrator_guard, subagent_guard, team_inbox
    items += [{"event": "PostToolUse", "command": team_inbox.HOOK_COMMAND, "source": "agent-factory", "internal": True, "enabled": True},
              {"event": "PreToolUse", "matcher": policy.orchestrator_hook()["matcher"], "command": orchestrator_guard.HOOK_COMMAND,
               "source": "agent-factory", "internal": True, "enabled": True, "when": "role"},
              {"event": "PreToolUse", "matcher": subagent_guard.MATCHER, "command": subagent_guard.HOOK_COMMAND,
               "source": "agent-factory", "internal": True, "enabled": True, "when": "role"}]
    return items


def _codex_hooks(session: CodexSession | None, working: Path) -> list[dict[str, Any]]:
    from hooks import orchestrator_guard
    items = []
    for hook in session.hooks(working) if session is not None else []:
        command = hook.get("command") or hook.get("tool") or hook.get("handlerType")
        if hook.get("source") == "sessionFlags" and command == orchestrator_guard.HOOK_COMMAND:
            continue
        items.append({"event": CODEX_EVENTS.get(str(hook.get("eventName")), str(hook.get("eventName"))),
                      **({"matcher": str(hook["matcher"])} if hook.get("matcher") not in (None, "", "*", ".*") else {}),
                      "command": str(command)[:500], "type": str(hook.get("handlerType") or "command"),
                      "source": str(hook.get("source") or "unknown"), "path": str(hook.get("sourcePath") or ""),
                      "enabled": hook.get("enabled") is not False, "trust": str(hook.get("trustStatus") or "")})
    from adapters.codex import policy
    items.append({"event": "PreToolUse", "matcher": policy.GUARD_MATCHER, "command": orchestrator_guard.HOOK_COMMAND,
                  "source": "agent-factory", "internal": True, "enabled": True, "when": "role"})
    return items


def _agy_hooks(root: Path, working: Path, home: Path) -> list[dict[str, Any]]:
    config = mcp_servers.agy_config(home)
    files = [(folder / ".agents" / "hooks.json", "project") for folder in input_references._repository_chain(working, root)]
    files.append((config / "hooks.json", "user"))
    try:
        files += [(child / "hooks.json", "plugin") for child in sorted((config / "plugins").iterdir()) if (child / "hooks.json").is_file()]
    except OSError:
        pass
    items = []
    for path, source in files:
        internal = source == "plugin" and path.parent.name.startswith("agent-factory")
        for name, spec in (mcp_servers._read_json(path) or {}).items():
            if not isinstance(spec, dict):
                continue
            for event, groups in spec.items():
                if event == "enabled":
                    continue
                for item in _handlers(groups, str(event), "agent-factory" if internal else source, path, spec.get("enabled") is not False):
                    items.append({**item, "name": str(name), **({"internal": True} if internal else {})})
    return items


def hooks(provider: str, root: Path, working: Path, home: Path, session: CodexSession | None) -> dict[str, Any]:
    if provider == "claude":
        items = _claude_hooks(working, home)  # Claude reads the folder it runs in: the chat's worktree.
        files = [str(mcp_servers.claude_paths(home)[1] / "settings.json"), str(root / ".claude" / "settings.json"), str(root / ".claude" / "settings.local.json")]
    elif provider == "codex":
        items = _codex_hooks(session, working)
        files = [str(mcp_servers.codex_home(home) / "hooks.json"), str(root / ".codex" / "hooks.json"), str(mcp_servers.codex_home(home) / "config.toml")]
    else:
        items = _agy_hooks(root, working, home)
        files = [str(root / ".agents" / "hooks.json"), str(mcp_servers.agy_config(home) / "hooks.json")]
    for item in items:
        if item.get("internal"):
            item["reason"] = INTERNAL_REASON
    return {"configFiles": files, "items": items, "supports": {"list": True, "runs": provider != "antigravity", "edit": False},
            "reasons": HOOK_REASONS.get(provider, {})}


# Command --------------------------------------------------------------------------------------------------------------
def describe(provider: str, root: Path, working: Path, home: Path, *, check: bool = False, server: str | None = None,
             enabled: bool | None = None, executables: dict[str, str] | None = None) -> dict[str, Any]:
    executables = executables or {}
    session, codex_error = None, ""
    try:
        if provider == "codex":
            try:
                session = CodexSession(executables.get("codex", "codex"), working)
            except (OSError, RuntimeError, ValueError) as error:
                codex_error = str(error) or type(error).__name__
        if server is not None and enabled is not None:
            mcp_servers.toggle(provider, working if provider == "claude" else root, home, server, enabled,
                               executables=executables, codex_session=session)
        document = {"schemaVersion": 1, "kind": "provider-extensions", "provider": provider, "projectRoot": str(root),
                    "workingDirectory": str(working),
                    "skills": skills(provider, root, working, home),
                    "mcp": mcp_servers.listing(provider, working if provider == "claude" else root, home, check=check,
                                               only=server if enabled is None else None, executables=executables, codex_session=session),
                    "hooks": hooks(provider, root, working, home, session)}
        if provider == "codex" and session is None:
            document["warning"] = "Codex app-server is unavailable: " + codex_error
        return document
    finally:
        if session is not None:
            session.close()


def command(runtime, args: argparse.Namespace) -> dict[str, Any]:
    root = runtime.resolve_project_root(args.project_root)
    session = runtime.load_session(root, args.agent) if args.agent else None
    provider = runtime.adapters.provider_for(args.model, args.provider, {**session, "sessionId": None} if session else None)
    working = Path(args.working_directory).resolve() if args.working_directory else root
    if session is not None and not args.working_directory:
        try:
            working = runtime.worktrees.checked_path(session)  # The conversation's own worktree, as its runs use.
        except (OSError, ValueError, KeyError, runtime.ContractError):
            working = root
    enabled = None if args.enabled is None else args.enabled == "true"
    if enabled is not None and not args.mcp_server:
        raise runtime.ContractError("invalid_arguments", "--enabled needs --mcp-server")
    return describe(provider, root, working, Path.home(), check=args.check, server=args.mcp_server, enabled=enabled,
                    executables={"claude": args.claude, "codex": args.codex or (session or {}).get("codex") or "codex", "agy": args.agy})
