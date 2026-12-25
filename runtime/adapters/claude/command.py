"""Claude print launch: phases, CLI arguments and the first stream-json user message."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sys
import uuid

from adapters.claude import control as approvals
from adapters.claude.capabilities import MODELS
from adapters.claude.control import goal_commands
from adapters.claude.policy import (effort, inspection_arguments, orchestrator_arguments, orchestrator_hook, permission_arguments,
                                    settings_arguments, team_tools, tool_server_arguments, validate, work_subagent_arguments,
                                    work_subagent_hook)
from storage.files import atomic_write, atomic_write_json, safe_read_bytes, safe_read_json
from contracts.receipts import result_only_schema
from contracts.skills import PUBLIC_SKILLS

TRANSPORT = Path(__file__).with_name("transport.py")


def build_command(session, state, session_id, *, prompt_parts=False):
    validate({**session, **state.get("executionOptions", {})})
    snapshot = Path(state["statePath"]).parent / "provider-session.json"
    atomic_write_json(snapshot, session)
    return [sys.executable, str(TRANSPORT), str(state["statePath"]), str(snapshot)]


PLAN_MODES = ("plan", "plan-work", "plan-work-verification")
PLAN_REQUEST = ("Plan this request only. Investigate as needed but do not modify files or run changing commands. "
                "Return the complete plan as resultText.")
EXECUTE_REQUEST = ("The plan above is approved. Implement it now in this session, run the necessary own checks, "
                   "and return the final result.")


def hook_events(session):
    """Whether this Claude CLI streams hook runs: recorded on the session, else the cached `--help` probe."""
    if "hookEvents" in session:
        return session["hookEvents"] is True
    from adapters.claude.capabilities import inspect_capabilities
    try:
        return ((inspect_capabilities(session["claude"]) or {}).get("submit") or {}).get("hookEvents") is True
    except (OSError, ValueError, KeyError):
        return False


def planning_phases(state):
    """Claude has no collaboration mode: plan in plan permission mode, then resume the same session to execute."""
    mode = state.get("executionOptions", {}).get("taskMode")
    if state.get("role") != "work" or mode not in PLAN_MODES:
        return [None]
    return ["plan"] if mode == "plan" else ["plan", "execute"]


def cli_command(session, state, parts, phase=None):
    directory = Path(state["statePath"]).parent
    fixed = directory / "claude-instructions.txt"
    root = Path(__file__).resolve().parents[3]  # plugin root
    bindings = f"\n\nAgent Factory plugin root (`<plugin-root>`): {root}\n" + \
        "Agent Factory installed skill sources (read only when needed):\n" + "\n".join(
        f"- agent-factory:{name}: {root / 'skills' / name / 'SKILL.md'}" for name in PUBLIC_SKILLS)
    atomic_write(fixed, (parts.fixed + bindings + approvals.guidance(approvals.mode_for(state, phase))).encode("utf-8"))
    # Claude's validator does not register the 2020-12 meta-schema. Our result
    # contract uses only shared object/const/enum/type keywords; retain all of
    # those constraints and leave the persisted runtime schema unchanged.
    schema = dict(safe_read_json(Path(state["responseSchemaPath"])))
    schema.pop("$schema", None)
    if phase == "plan":
        schema = result_only_schema(schema)  # A plan completes no Work, so it returns no receipt fields.
    # Partial messages stream text as it is generated; every CLI with the options below supports them.
    # Print mode leaves thinking display to the model default, which is empty on current models; the chat
    # shows the summarized thinking. `--help` omits this flag, and the showThinkingSummaries setting has no
    # effect in print mode. CLIs older than 2.1.40 reject it, so it is added only when the probe recorded support.
    command = [session["claude"], "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose", "--include-partial-messages",
               *(["--thinking-display", "summarized"] if session.get("thinkingDisplay") else []),
               # Hook runs become chat activity rows (adapters/hook_runs.py, design-main-chat 30.1).
               *(["--include-hook-events"] if hook_events(session) else []),
               "--replay-user-messages", "--append-system-prompt-file", str(fixed), "--system-prompt-snapshot", "off",
               "--json-schema", json.dumps(schema)]
    working_directory = session.get("workingDirectory", session.get("projectRoot"))
    guards = []
    interactive = approvals.mode_for(state, phase)
    rules = approvals_rules(session, state) if interactive else []
    if phase == "plan":
        command += ["--permission-mode", "plan", "--permission-prompts", "none"]
    elif state.get("role") == "main" and state.get("executionOptions", {}).get("taskMode") == "orchestrate":
        command += orchestrator_arguments(root, directory)
        guards.append(orchestrator_hook())
    elif interactive:
        # The chat's Claude Code permission mode; each prompt becomes an approval card (design-main-chat 26.3).
        legacy = permission_arguments(session, working_directory)
        command += approvals.arguments(interactive, rules, team_tools(root)) + legacy[4:]
    else:
        command += permission_arguments(session, working_directory)
    if interactive:
        pass  # Its --allowedTools already names the team tools and the remembered session rules.
    elif phase == "plan" or (command[command.index("--permission-mode") + 1] == "dontAsk"
                             and "--allowedTools" not in command):
        command += inspection_arguments(root)
    elif command[command.index("--permission-mode") + 1] == "acceptEdits":
        # acceptEdits prompts for every shell command, and prompts are off; the team tools stay usable.
        command += ["--allowedTools", ",".join(team_tools(root))]
    if state.get("role") == "work":
        command += work_subagent_arguments()
        guards.append(work_subagent_hook())
    if interactive:
        approvals.disallow(command)
    # The delegation (orchestrate) route gets no output style (design-main-chat 31).
    style = None if state.get("executionOptions", {}).get("taskMode") == "orchestrate" else state.get("executionOptions", {}).get("outputStyle")
    command += settings_arguments(guards, fast=session.get("fast") is True, output_style=style) + tool_server_arguments()
    if session.get("sessionId"):
        command += ["--resume", session["sessionId"]]
    if session.get("model"):
        command += ["--model", MODELS.get(session["model"], session["model"])]
    if effort(session.get("reasoningEffort")):
        command += ["--effort", effort(session["reasoningEffort"])]
    if phase == "execute":
        return command, {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": [{"type": "text", "text": EXECUTE_REQUEST}]}}
    text = parts.dynamic if phase != "plan" else parts.dynamic + "\n\n" + PLAN_REQUEST
    content = [{"type": "text", "text": text}]
    content.extend({"type": "image", "source": {"type": "base64", "media_type": image["mediaType"],
                       "data": base64.b64encode(safe_read_bytes(Path(image["path"]), None)).decode("ascii")}} for image in state.get("imageInputs", []))
    return command, {"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": content}}


def approvals_rules(session, state):
    """The 'always allow' rules this conversation recorded; they are passed again so Claude does not ask twice."""
    from execution.providers.permissions import Broker
    return Broker(state, session, "claude", lambda event: None).rules()


def setup_messages(session, state, phase=None):
    """User messages sent before the request; the plan phase never sets or clears a Goal."""
    if phase == "plan":
        return []
    return [{"type": "user", "uuid": str(uuid.uuid4()), "message": {"role": "user", "content": command}}
            for command in goal_commands(session, state)]
