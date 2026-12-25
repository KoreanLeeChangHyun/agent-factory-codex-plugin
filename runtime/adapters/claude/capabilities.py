"""Claude CLI capabilities and supported public model aliases."""
import json
import os
import re
from pathlib import Path
import shutil
import subprocess

from contracts.modes import TASK_MODES
from hooks.subagent_guard import ALLOWED_TYPE

MODELS = {"claude-opus": "opus", "claude-sonnet": "sonnet", "claude-haiku": "haiku"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Codex-only effort names map to the nearest Claude level; "none" leaves Claude's default.
EFFORT_ALIASES = {"none": None, "minimal": "low", "ultra": "max"}


REQUIRED_OPTIONS = ("--print", "--output-format", "--input-format", "--json-schema", "--permission-prompts",
                    "--system-prompt-snapshot", "--replay-user-messages", "--include-partial-messages")
CAPABILITY_CACHE_TTL = 60
# `--thinking-display` is absent from `--help`; 2.1.39 and older reject it as an unknown option.
THINKING_DISPLAY_VERSION = (2, 1, 40)
# Fast mode in print mode needs `--settings '{"fastMode": true}'`, from Claude Code 2.1.205
# (code.claude.com/docs/en/fast-mode, checked 2026-11-10). Only Opus 5.5, Opus 5 and Opus 4.8 run fast;
# on any other model the CLI keeps standard speed.
FAST_MODE_VERSION = (2, 1, 205)


def fast_mode_available(config_dir=None):
    """Whether this Claude account can run fast mode now, as Claude Code itself last observed it.

    Fast mode is billed to usage credits only; without them a Fast request runs at standard speed
    (observed 2026-11-10: `fast_mode_disabled_reason: extra_usage_disabled`). Claude Code caches the account
    state in `.claude.json`: `penguinModeOrgEnabled` (fast mode on for the account) and
    `cachedExtraUsageDisabledReason` (null when usage credits are on). These are undocumented CLI cache keys, so
    anything missing or unreadable counts as unavailable (Human decision 2026-11-10: the Fast switch is enabled
    only for an account that turned usage credits on)."""
    directory = config_dir if config_dir is not None else os.environ.get("CLAUDE_CONFIG_DIR", "")
    path = Path(directory) / ".claude.json" if directory else Path.home() / ".claude.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(state, dict) and state.get("penguinModeOrgEnabled") is True
            and "cachedExtraUsageDisabledReason" in state and state["cachedExtraUsageDisabledReason"] is None)


def inspect_capabilities(executable, *, refresh=False, runtime_home=None, **_kwargs):
    """Probe `claude --help`; reuse a recent successful probe of the same binary and config home."""
    from adapters.capability_cache import cached_capabilities
    return cached_capabilities(executable, provider="claude", identify=_identity, probe=_probe,
                               ttl=CAPABILITY_CACHE_TTL, refresh=refresh, runtime_home=runtime_home)


def _identity(executable):
    path = Path(shutil.which(executable) or executable).resolve(strict=True)
    info = path.stat()
    return {"path": str(path), "size": info.st_size, "mtimeNs": info.st_mtime_ns,
            "configDir": os.environ.get("CLAUDE_CONFIG_DIR", ""), "fastMode": fast_mode_available()}


def _probe(executable):
    diagnostic = None
    available = False
    try:
        # CLI output is UTF-8 even when Windows Python uses a legacy code page.
        result = subprocess.run([executable, "--help"], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=10)
        missing = [flag for flag in REQUIRED_OPTIONS if flag not in (result.stdout or "")]
        available = result.returncode == 0 and not missing
        if not available:
            diagnostic = ("Installed Claude CLI lacks required print protocol options: " + ", ".join(missing)
                          if missing else f"Claude CLI --help exited with {result.returncode}")
    except (OSError, subprocess.TimeoutExpired) as error:
        diagnostic = f"Claude CLI unavailable: {error}"
    version = (_version(executable) or ()) if available else ()
    thinking_display = available and version >= THINKING_DISPLAY_VERSION
    fast = available and version >= FAST_MODE_VERSION and fast_mode_available()
    # Fast is Claude Code's fast mode (see FAST_MODE_VERSION). Goal uses Claude's own /goal command, which print mode supports.
    # workSubagents: the only sub-agent type a Work launch lets the model start.
    supported = {"model": available, "reasoning": available, "fast": fast, "goal": available,
                 "plan": available, "instructionDelivery": available, "images": available,
                 "taskModes": list(TASK_MODES) if available else [], "automaticRequestHash": True,
                 "worktrees": available, "workSubagents": ALLOWED_TYPE, "thinkingDisplay": thinking_display,
                 # `--include-hook-events` streams each hook run (design-main-chat 30.1); listed in `--help` where supported.
                 "hookEvents": available and "--include-hook-events" in (result.stdout or "")}
    return {"schemaVersion": "0.1.0", "kind": "execution-capabilities", "backend": "claude-print",
            "submit": supported, "send": dict(supported), "diagnostic": diagnostic}


def _version(executable):
    """Return `claude --version` as a tuple such as (2, 1, 285), or None when it cannot be read."""
    try:
        result = subprocess.run([executable, "--version"], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", result.stdout or "") if result.returncode == 0 else None
    return tuple(int(part) for part in match.groups()) if match else None
