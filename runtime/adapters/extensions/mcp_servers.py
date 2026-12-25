"""The MCP servers each provider connects, for the chat's `/mcp` (design-main-chat 30.2).

Each provider's own configuration files stay the source of truth: servers are read from them and switched on and off
there (Claude `~/.claude.json` project lists, Codex `config.toml` through its app-server, Antigravity `agy mcp`).
Status comes from the provider where it reports one (`claude mcp list`, Codex `mcpServerStatus/list`) and otherwise from
connecting to the server (mcp_probe). Agent Factory's own tool server is listed too and cannot be switched off.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from adapters.extensions import mcp_probe

AGENT_FACTORY = "agent-factory"
PROTECTED_REASON = "Agent Factory needs this server; it is attached to every run and cannot be switched off"
CLAUDE_LIST_TIMEOUT = 60
STATUS_WORDS = (("needs authentication", "needs-auth"), ("connected", "connected"), ("pending approval", "pending"),
                ("disabled", "disabled"), ("rejected", "disabled"), ("blocked", "disabled"), ("failed", "failed"),
                ("not configured", "failed"))
REASONS = {
    "claude": {"approval": "", "login": "", "reconnect": "Claude reconnects every server when a run starts; this checks the connection now"},
    "codex": {"approval": "", "login": "", "reconnect": "Codex starts the servers again for the next run; this checks the connection now"},
    "antigravity": {"approval": "agy --print has no channel that returns approval requests, so MCP tools run without approval cards",
                    "login": "agy has no MCP sign-in command; add the server's credentials as headers or environment variables",
                    "reconnect": "agy connects the servers when a run starts; this checks the connection now"},
}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_json(path: Path, change: Callable[[dict[str, Any]], None], *, create: bool = False) -> None:
    """Read, change one part and replace the file atomically, keeping every other key. A missing file is created only
    when `create` says the provider keeps this setting in a file of its own that may not exist yet."""
    value = _read_json(path)
    if value is None and create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
        value = {}
    if value is None:
        raise ValueError(f"{path} is missing or is not a JSON object")
    change(value)
    descriptor, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(value, file, indent=2, ensure_ascii=False)
            file.write("\n")
        os.chmod(temporary, path.stat().st_mode & 0o7777)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _definition(raw: dict[str, Any]) -> dict[str, Any]:
    """A provider's server entry in one shape: stdio command or HTTP URL with its headers."""
    kind = str(raw.get("type") or raw.get("transport") or "").lower()
    url = raw.get("url") or raw.get("serverUrl") or raw.get("httpUrl")
    if url or kind in ("http", "streamable-http", "streamable_http", "sse", "ws"):
        headers = dict(raw.get("headers") or raw.get("http_headers") or {})
        token = raw.get("bearer_token_env_var")
        if token and os.environ.get(str(token)):
            headers["Authorization"] = "Bearer " + os.environ[str(token)]
        transport = "sse" if kind == "sse" else "ws" if kind == "ws" else "http"
        return {"transport": transport, "url": url or "", "headers": headers}
    return {"transport": "stdio", "command": raw.get("command") or "", "args": list(raw.get("args") or []),
            "env": dict(raw.get("env") or {})}


def _entry(name: str, scope: str, raw: dict[str, Any], enabled: bool, path: Path | None) -> dict[str, Any]:
    definition = _definition(raw)
    target = definition.get("url") or " ".join([str(definition.get("command") or ""), *map(str, definition.get("args") or [])]).strip()
    return {"name": name, "scope": scope, "transport": definition["transport"], "target": target[:300], "enabled": enabled,
            "status": "disabled" if not enabled else "not-checked", **({"path": str(path)} if path else {}),
            "definition": definition}


def _protected(provider: str, tool_count: int) -> dict[str, Any]:
    return {"name": AGENT_FACTORY, "scope": "agent-factory", "transport": "stdio", "enabled": True, "status": "managed",
            "toolCount": tool_count, "protected": True, "reason": PROTECTED_REASON}


def _catalog_count() -> int:
    from execution.tools.catalog import CATALOG
    catalog = _read_json(CATALOG) or {}
    return len(catalog.get("tools") or [])


# Claude ---------------------------------------------------------------------------------------------------------------
def claude_paths(home: Path) -> tuple[Path, Path]:
    """The state file holding user/local servers and per-project lists, and the settings folder."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    if configured:
        return Path(configured) / ".claude.json", Path(configured)
    return home / ".claude.json", home / ".claude"


def claude_plugins(settings_dir: Path, root: Path) -> list[tuple[str, Path]]:
    """Enabled plugins and their install folders (user and project settings, installed_plugins.json)."""
    enabled: dict[str, bool] = {}
    for path in (settings_dir / "settings.json", root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"):
        enabled.update({str(key): value is True for key, value in ((_read_json(path) or {}).get("enabledPlugins") or {}).items()})
    installed = (_read_json(settings_dir / "plugins" / "installed_plugins.json") or {}).get("plugins") or {}
    found = []
    for key, records in installed.items():
        if enabled.get(key) and isinstance(records, list) and records and isinstance(records[0], dict) and records[0].get("installPath"):
            found.append((key.split("@", 1)[0], Path(records[0]["installPath"])))
    return found


def _claude_servers(root: Path, home: Path) -> tuple[list[dict[str, Any]], list[str]]:
    state_path, settings_dir = claude_paths(home)
    state = _read_json(state_path) or {}
    project = (state.get("projects") or {}).get(str(root)) or {}
    disabled = set(project.get("disabledMcpServers") or [])
    # `.mcp.json` servers a settings file rejects (Claude reads the key from any of them; older versions kept it here too).
    rejected = set(project.get("disabledMcpjsonServers") or [])
    for path in (settings_dir / "settings.json", root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"):
        rejected.update(str(name) for name in (_read_json(path) or {}).get("disabledMcpjsonServers") or [])
    servers = [_entry(name, "user", raw, name not in disabled, state_path) for name, raw in (state.get("mcpServers") or {}).items() if isinstance(raw, dict)]
    servers += [_entry(name, "local", raw, name not in disabled, state_path) for name, raw in (project.get("mcpServers") or {}).items() if isinstance(raw, dict)]
    shared = root / ".mcp.json"
    servers += [_entry(name, "project", raw, name not in rejected, shared) for name, raw in ((_read_json(shared) or {}).get("mcpServers") or {}).items() if isinstance(raw, dict)]
    for plugin, folder in claude_plugins(settings_dir, root):
        config = _read_json(folder / ".mcp.json") or {}
        for name, raw in (config.get("mcpServers") or config).items():
            if isinstance(raw, dict) and (raw.get("command") or raw.get("url")):
                scoped = f"plugin:{plugin}:{name}"
                servers.append(_entry(scoped, "plugin", raw, scoped not in disabled, folder / ".mcp.json"))
    return servers, [str(state_path), str(shared)]


def parse_claude_list(text: str) -> dict[str, tuple[str, str, str]]:
    """`claude mcp list` lines (`name: target - ✔ Connected`) as name -> (status, detail, target)."""
    found = {}
    for line in text.splitlines():
        match = re.match(r"^(.+?): (.*) - (.+)$", line.strip())
        if not match:
            continue
        name, label = match.group(1), match.group(3).lower()
        status = next((value for word, value in STATUS_WORDS if word in label), "unknown")
        found[name] = (status, match.group(3).lstrip("✔✘!⏸⊘ ").strip()[:300], match.group(2).strip())
    return found


def _claude_check(servers: list[dict[str, Any]], root: Path, executable: str) -> None:
    try:
        result = subprocess.run([executable, "mcp", "list"], cwd=str(root), capture_output=True, text=True,
                                timeout=CLAUDE_LIST_TIMEOUT, check=False, stdin=subprocess.DEVNULL)
        listed = parse_claude_list(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        listed = {}
    known = {entry["name"] for entry in servers}
    for name, (status, detail, target) in listed.items():
        if name not in known and name.startswith("claude.ai "):
            servers.append({"name": name, "scope": "claude.ai", "transport": "http", "target": target[:300],
                            "enabled": status != "disabled", "status": status, "detail": detail})
    for entry in servers:
        if entry["name"] in listed and entry["scope"] != "claude.ai":
            entry["status"], entry["detail"] = listed[entry["name"]][0], listed[entry["name"]][1]
            if entry["status"] != "connected":
                entry.pop("definition", None)  # Claude's own status stands; tools are listed only for connected servers.
            if entry["status"] == "pending":
                entry["enabled"] = False  # A project server Claude has not approved yet; switching it on approves it.


def claude_toggle(root: Path, home: Path, name: str, enabled: bool, scope: str) -> None:
    """Claude Code's `/mcp` switch. Other servers go in the project's disabledMcpServers in `~/.claude.json`; a `.mcp.json`
    server's approval goes in the project's `.claude/settings.local.json` (enabledMcpjsonServers or disabledMcpjsonServers),
    which Claude applies in a trusted folder, as its own approval dialog records it."""
    if scope == "project":
        def approve(settings: dict[str, Any]) -> None:
            on = [value for value in settings.get("enabledMcpjsonServers") or [] if value != name]
            off = [value for value in settings.get("disabledMcpjsonServers") or [] if value != name]
            settings["enabledMcpjsonServers"], settings["disabledMcpjsonServers"] = ([*on, name], off) if enabled else (on, [*off, name])
        write_json(root / ".claude" / "settings.local.json", approve, create=True)
        return

    def change(state: dict[str, Any]) -> None:
        project = state.setdefault("projects", {}).setdefault(str(root), {})
        names = [value for value in project.get("disabledMcpServers") or [] if value != name]
        project["disabledMcpServers"] = names if enabled else [*names, name]
    write_json(claude_paths(home)[0], change)


# Codex ----------------------------------------------------------------------------------------------------------------
def codex_home(home: Path) -> Path:
    return Path(os.environ.get("CODEX_HOME") or home / ".codex")


def _codex_defining_file(name: str, root: Path, home: Path) -> Path:
    header = re.compile(r'^\s*\[mcp_servers\.(?:"' + re.escape(name) + r'"|' + re.escape(name) + r')\]\s*$', re.M)
    project = root / ".codex" / "config.toml"
    try:
        if header.search(project.read_text(encoding="utf-8")):
            return project
    except OSError:
        pass
    return codex_home(home) / "config.toml"


def _codex_servers(root: Path, home: Path, executable: str, check: bool, codex_session: Any) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        result = subprocess.run([executable, "mcp", "list", "--json"], cwd=str(root), capture_output=True, text=True,
                                timeout=30, check=False, stdin=subprocess.DEVNULL)
        configured = json.loads(result.stdout or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        configured = []
    servers = []
    for item in configured if isinstance(configured, list) else []:
        transport = item.get("transport") or {}
        raw = {"url": transport.get("url"), "command": transport.get("command"), "args": transport.get("args"), "type": transport.get("type")}
        entry = _entry(str(item.get("name")), "user", raw, item.get("enabled") is not False, None)
        entry.pop("definition")
        path = _codex_defining_file(entry["name"], root, home)
        entry.update({"scope": "project" if path.parent.parent == root else "user", "path": str(path)})
        if item.get("auth_status") == "notLoggedIn":
            entry["status"] = "needs-auth"
        servers.append(entry)
    if check and codex_session is not None:
        statuses = {str(item.get("name")): item for item in codex_session.mcp_status()}
        for entry in servers:
            status = statuses.pop(entry["name"], None)
            if status and entry["enabled"]:
                entry.update(_codex_status(status))
        for name, status in statuses.items():
            if name != "agent_factory":
                servers.append({"name": name, "scope": "built-in", "transport": "http", "enabled": True, **_codex_status(status),
                                "toggle": False, "reason": "Codex provides this server itself (ChatGPT apps); switch it in Codex settings"})
    return servers, [str(root / ".codex" / "config.toml"), str(codex_home(home) / "config.toml")]


def _codex_status(status: dict[str, Any]) -> dict[str, Any]:
    tools = status.get("tools") or {}
    names = sorted(tools.keys()) if isinstance(tools, dict) else []
    listed = [{"name": name, **({"description": str(tools[name].get("description"))[:500]}
                                if isinstance(tools[name], dict) and tools[name].get("description") else {})} for name in names[:mcp_probe.MAX_TOOLS]]
    if status.get("authStatus") == "notLoggedIn":
        return {"status": "needs-auth", "toolCount": len(names), "tools": listed}
    if status.get("toolsError"):
        return {"status": "failed", "detail": str(status["toolsError"])[:300]}
    return {"status": "connected", "toolCount": len(names), "tools": listed}


# Antigravity ----------------------------------------------------------------------------------------------------------
def agy_config(home: Path) -> Path:
    return home / ".gemini" / "config"


def _agy_servers(home: Path) -> tuple[list[dict[str, Any]], list[str]]:
    config = agy_config(home)
    path = config / "mcp_config.json"
    servers = [_entry(name, "user", raw, raw.get("disabled") is not True, path)
               for name, raw in ((_read_json(path) or {}).get("mcpServers") or {}).items() if isinstance(raw, dict)]
    try:
        plugins = sorted(child for child in (config / "plugins").iterdir() if child.is_dir())
    except OSError:
        plugins = []
    for plugin in plugins:
        if plugin.name.startswith("agent-factory"):
            continue  # Agent Factory's own guard plugin carries its tool server, listed once as protected.
        plugin_path = plugin / "mcp_config.json"
        for name, raw in ((_read_json(plugin_path) or {}).get("mcpServers") or {}).items():
            if isinstance(raw, dict):
                entry = _entry(name, "plugin", raw, raw.get("disabled") is not True, plugin_path)
                servers.append({**entry, "toggle": False, "reason": f"Plugin servers are switched with their plugin: agy plugin disable {plugin.name}"})
    return servers, [str(path)]


# Common ---------------------------------------------------------------------------------------------------------------
def listing(provider: str, root: Path, home: Path, *, check: bool = False, only: str | None = None,
            executables: dict[str, str] | None = None, codex_session: Any = None) -> dict[str, Any]:
    """The `/mcp` list: configured servers, Agent Factory's server, and with `check` their status and tools."""
    executables = executables or {}
    if provider == "claude":
        servers, files = _claude_servers(root, home)
        if check:
            _claude_check(servers, root, executables.get("claude", "claude"))
    elif provider == "codex":
        servers, files = _codex_servers(root, home, executables.get("codex", "codex"), check, codex_session)
    else:
        servers, files = _agy_servers(home)
    if only is not None:
        servers = [entry for entry in servers if entry["name"] == only]
    if check:
        mcp_probe.probe_all([entry for entry in servers if entry.get("status") in ("not-checked", "connected", "failed", "unknown")], root)
    for entry in servers:
        entry.pop("definition", None)
        if entry["transport"] in ("sse", "ws") and entry.get("status") == "not-checked" and check:
            entry.update({"status": "unknown", "detail": f"{entry['transport'].upper()} servers are not checked here"})
        if entry["status"] == "needs-auth" and provider in ("claude", "codex"):
            entry["login"] = f"{provider} mcp login {entry['name']}"
    if only is None:
        servers.append(_protected(provider, _catalog_count()))
    reasons = REASONS.get(provider, REASONS["antigravity"])
    return {"configFiles": files, "servers": servers,
            "supports": {"toggle": True, "reconnect": True, "tools": True, "auth": provider != "antigravity", "approval": provider != "antigravity"},
            "reasons": {key: value for key, value in reasons.items() if value}}


def toggle(provider: str, root: Path, home: Path, name: str, enabled: bool, *, executables: dict[str, str] | None = None,
           codex_session: Any = None) -> None:
    """Switch one server in the provider's own configuration; refuse Agent Factory's server and unknown names."""
    executables = executables or {}
    if name == AGENT_FACTORY:
        raise ValueError(PROTECTED_REASON)
    current = {entry["name"]: entry for entry in listing(provider, root, home, executables=executables)["servers"]}
    entry = current.get(name)
    if entry is None:
        raise ValueError(f"MCP server {name!r} is not configured for {provider}")
    if entry.get("toggle") is False:
        raise ValueError(entry.get("reason") or "this server cannot be switched here")
    if provider == "claude":
        claude_toggle(root, home, name, enabled, entry["scope"])
    elif provider == "codex":
        if codex_session is None:
            raise ValueError("Codex app-server is unavailable")
        codex_session.write_value(f"mcp_servers.{name}.enabled", enabled, entry.get("path"))
    else:
        result = subprocess.run([executables.get("agy", "agy"), "mcp", "enable" if enabled else "disable", name],
                                capture_output=True, text=True, timeout=30, check=False, stdin=subprocess.DEVNULL,
                                env={**os.environ, "HOME": str(home)})
        if result.returncode:
            raise ValueError((result.stderr or result.stdout or "agy mcp failed").strip()[:300])
