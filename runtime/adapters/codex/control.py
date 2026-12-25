"""Codex Goal controls and persisted observation diagnostics."""
import contextlib
import json
import re
import time
import uuid
from pathlib import Path
from storage import paths as runtime_paths
from storage.files import update_json, session_file, safe_read_json
from system.transport import append_event
from storage.errors import ContractError
from execution.providers import permissions
from .policy import permission_config

def request_native_pause(path: Path) -> None:
    update_json(path, path.parent / ".state.lock", lambda value: value.update({
        "goalControl": {"id": str(uuid.uuid4()), "action": "pause"}}))


def record_goal_uncertainty(path: Path, message: str) -> None:
    fields = {"goalError": message}
    state = update_json(path, path.parent / ".state.lock", lambda value: value.update(fields))
    target = session_file(runtime_paths.project_for(path), str(state["agentId"]))
    update_json(target, target.parent / ".session-state.lock", lambda value: value.update(fields)
                if value.get("conversationId") == state.get("conversationId") else None)
    # A full log cannot conceal the diagnostic: status/result and session are
    # authoritative fallbacks even when no more bounded events fit.
    with contextlib.suppress(Exception):
        append_event(Path(state["eventsPath"]), json.dumps({"type": "goal.error", "message": message}) + "\n")


def wait_native_pause(path: Path) -> None:
    # Give the live RPC owner a bounded opportunity before ordinary containment
    # termination. Never open a competing app-server against an active thread.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        state = safe_read_json(path)
        if state.get("goalError"):
            return
        if state.get("goal") and state["goal"].get("status") != "active":
            return
        if not state.get("goal") and (state.get("goalObservedAt") or not state.get("nativeGoalExpected")):
            return
        time.sleep(0.05)
    record_goal_uncertainty(path, "Native pause unconfirmed after containment stop; refresh Goal before reopening")



def goal_command(runtime, args, root, session):
    from pathlib import Path
    import uuid
    if session["role"] != "main":
        raise ContractError("goal_role_invalid", "Goal controls belong to Main")
    if args.action == "get":
        runtime.emit({"kind": "goal", "agentId": args.agent, "sessionId": session.get("sessionId"),
              "goal": session.get("goal"), "observedAt": session.get("goalObservedAt"),
              "error": session.get("goalError"), "source": "last-native-observation"})
        return 0
    if not session.get("sessionId"):
        raise ContractError("session_missing", "Start a Main session with a Goal first")
    directory = runtime.agent_directory(root, args.agent)
    with runtime.file_lock(directory / ".dispatch.lock"):
        active = [state for state in runtime.iter_run_states(root, args.agent) if state.get("status") in runtime.active_states]
        if active:
            if len(active) != 1 or args.action in ("resume", "reopen"):
                raise ContractError("session_busy", "Pause the active run before reopening Goal")
            state = active[0]
            if state.get("backend") != "app-server":
                raise ContractError("goal_unavailable", "The active run does not own a native Goal connection")
            path = Path(state["statePath"])
            control = {"id": str(uuid.uuid4()), "action": "get" if args.action == "refresh" else args.action}
            runtime.update_json(path, path.parent / ".state.lock", lambda value: value.update({"goalControl": control}))
            runtime.emit({"kind": "goal-control", "status": "accepted", "agentId": args.agent, "runId": state["runId"], **control})
            return 0
    # Reuse managed acceptance, locks, process containment, events and run results.
    if args.action in ("resume", "reopen") and not session.get("goal"):
        raise ContractError("goal_missing", "Goal was cleared; send a new objective with Goal enabled")
    send_args = runtime.parse_args(["send", "--project-root", str(root), "--agent", args.agent,
                           "--actor", "human", "--message", "Continue the existing native Goal through the Main → Work → Verification graph.",
                           *(["--goal-mode"] if args.action in ("resume", "reopen") else ["--no-goal-mode"] if args.action in ("clear", "cancel", "disable") else [])])
    send_args.goal_action = "get" if args.action == "refresh" else args.action
    return runtime.submit(send_args, False)


def before_stop(state_path, state, *, cancel=False):
    if state.get("backend") != "app-server":
        return
    try:
        if not cancel:
            request_native_pause(state_path)
        wait_native_pause(state_path)
    except Exception:
        with contextlib.suppress(Exception):
            record_goal_uncertainty(state_path, "Native pause could not be confirmed; refresh Goal before reopening")


# Permission approvals ----------------------------------------------------------------------------------------
# Codex app-server approvals and plan review for the chat's permission mode (design-main-chat 26.3).
#
# Each mode selects a Codex sandbox and approval policy that never widens the policy the host captured; approval
# requests (`item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, the legacy
# `execCommandApproval`/`applyPatchApproval`, and `item/permissions/requestApproval`) become approval cards. Shapes were
# recorded from codex-cli 0.173.0 on 2026-12-20: `accept`, `acceptForSession` and `decline` (the turn continues).
# In plan mode a Main run plans in a plan-collaboration turn (a read-only turn where Codex has none), the plan becomes a
# plan card, and the Human's choice starts the implementation turn in the chosen mode or another planning turn.

PLAN_SCHEMA = {"type": "object", "additionalProperties": False,
               "properties": {"status": {"type": "string", "enum": ["planned", "needs-human-decision"]},
                              "plan": {"type": "string", "minLength": 1}},
               "required": ["status", "plan"]}
PLAN_REQUEST = ("Permission mode is plan: investigate read-only and plan this request; do not modify files or run "
                "changing commands. Return the complete plan in Markdown as `plan` with status planned, or "
                "needs-human-decision only for a required unresolved Human choice. The user reviews the plan next.")
IMPLEMENT = ("The user approved the plan above. Implement it now in this session, run the necessary checks, and return "
             "the final result.")
SANDBOX_TYPES = {"read-only": "readOnly", "workspace-write": "workspaceWrite", "danger-full-access": "dangerFullAccess"}
LEGACY_DECISIONS = {"allow": "approved", "always": "approved_for_session", "deny": "denied"}
DECISIONS = {"allow": "accept", "always": "acceptForSession", "deny": "decline"}
# Codex's plan collaboration mode wraps the plan in this tag (observed 2026-12-20); the card shows only the plan.
PROPOSED_PLAN = re.compile(r"^\s*<proposed_plan>\s*(.*?)\s*</proposed_plan>\s*$", re.DOTALL)


def plan_text(text):
    match = PROPOSED_PLAN.match(text)
    return match.group(1) if match else text.strip()


def mode_for(state):
    options = state.get("executionOptions", {})
    return None if options.get("taskMode") == "orchestrate" else permissions.mode_of(options)


def mode_policy(mode, policy, working_directory):
    """(sandbox type, approval policy, writable roots) of a mode: the captured sandbox with the mode's approvals."""
    captured = policy["sandboxPolicy"]
    roots = captured.get("writable_roots") or [str(working_directory)]
    return captured["type"], permissions.CODEX_POLICY[mode], roots


def apply_mode(mode, policy, config, params, run_directory, working_directory):
    """Rewrite thread/start config and params for the mode; the child policy snapshot stays the captured one."""
    sandbox, approval, roots = mode_policy(mode, policy, working_directory)
    for key in [key for key in config if key == "sandbox_mode" or key.startswith(("sandbox_workspace_write.", "permissions."))
                or key == "default_permissions"]:
        del config[key]
    params.pop("permissions", None)
    params.pop("sandbox", None)
    # codex-cli 0.173 refuses `approval_policy = "untrusted"` in configuration but takes it as a thread parameter
    # (observed 2026-12-20), so the mode's policy goes in the thread/start parameters only.
    config.pop("approval_policy", None)
    if sandbox == "read-only":
        profile = permission_config(str(run_directory), network=False)
        config.update(profile)
        params["permissions"] = profile["default_permissions"]
    else:
        config["sandbox_mode"] = sandbox
        if sandbox == "workspace-write":
            config["sandbox_workspace_write.writable_roots"] = sorted(set([*roots, str(run_directory)]))
            config["sandbox_workspace_write.network_access"] = False
        else:
            config["default_permissions"] = ":danger-full-access"
        params["sandbox"] = sandbox
    params["approvalPolicy"] = approval
    if "developerInstructions" in params:
        params["developerInstructions"] += permissions.tool_guidance(mode) + permissions.question_guidance("request_user_input")
    if mode == "auto":
        params["approvalsReviewer"] = "auto_review"
    return config, params


def turn_sandbox(mode, policy, run_directory, working_directory):
    """The turn/start sandbox override of a mode chosen at plan approval."""
    sandbox, approval, roots = mode_policy(mode, policy, working_directory)
    value = {"type": SANDBOX_TYPES[sandbox]}
    if sandbox == "workspace-write":
        value.update({"writableRoots": sorted(set([*roots, str(run_directory)])), "networkAccess": False})
    return value, approval


class Approvals:
    """One Codex run's approval cards and plan review."""

    def __init__(self, bridge, broker):
        self.bridge, self.broker = bridge, broker
        self.changes = {}
        self.review_turn_id = None
        self.mode = permissions.mode_of(broker.state.get("executionOptions"))

    # Questions ------------------------------------------------------------------------------------------------
    def questions(self, params):
        """Answer `item/tool/requestUserInput` with the Human's answers from the chat's question card (design 29.1.1).

        A declined or skipped question gets an empty answer list, as Codex's own UI sends when nothing is chosen."""
        asked = [question for question in (params or {}).get("questions") or [] if isinstance(question, dict)]
        decision = self.broker.question(asked, "request_user_input")
        answers = (decision or {}).get("answers") or {}
        return {"answers": {str(question.get("id")): {"answers": answers.get(str(question.get("id")), [])}
                            for question in asked}}

    # Approval requests ----------------------------------------------------------------------------------------
    def observe(self, item):
        if item.get("type") == "fileChange" and isinstance(item.get("id"), str):
            self.changes[item["id"]] = item.get("changes") or []

    def describe(self, method, params):
        if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            changes = params.get("fileChanges") or self.changes.get(params.get("itemId")) or []
            if isinstance(changes, dict):
                changes = [{"path": path, **(value if isinstance(value, dict) else {})} for path, value in changes.items()]
            paths = [str(change.get("path")) for change in changes if isinstance(change, dict) and change.get("path")]
            diff = "\n".join(str(change.get("diff") or change.get("unified_diff") or change.get("content") or "")
                             for change in changes if isinstance(change, dict))[:4000]
            return {"tool": "fileChange", "category": "edit", "title": params.get("reason") or ", ".join(paths) or "File change",
                    "path": paths[0] if len(paths) == 1 else None, "paths": paths or None, "diff": diff or None}
        if method == "item/permissions/requestApproval":
            requested = params.get("permissions") or {}
            network = bool(requested.get("network"))
            return {"tool": "permissions", "category": "network" if network else "tool",
                    "title": params.get("reason") or "Additional permissions",
                    "detail": permissions.describe_json(requested)}
        command = params.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        actions = params.get("commandActions") or []
        shown = " && ".join(str(action.get("command")) for action in actions if isinstance(action, dict) and action.get("command"))
        network = bool(params.get("networkApprovalContext"))
        return {"tool": "commandExecution", "category": "network" if network else "command",
                "title": params.get("reason") or shown or command or "Command", "command": shown or command,
                "cwd": params.get("cwd")}

    def mcp_tool(self, params):
        """Codex asks before an MCP tool call with an elicitation marked `codex_approval_kind: mcp_tool_call`; the chat's
        approval card answers it like any other tool (design-main-chat 30.1). Other elicitations are not answered here."""
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        if meta.get("codex_approval_kind") != "mcp_tool_call":
            return None
        server = str(params.get("serverName") or "")
        tool = str(meta.get("tool_name") or meta.get("toolName") or "")
        fields = {"tool": "mcp__" + server + ("__" + tool if tool else ""), "category": "tool",
                  "title": str(params.get("message") or ("MCP " + server)), "detail": str(meta.get("tool_params") or "")[:4000] or None}
        decision = self.broker.request({key: value for key, value in fields.items() if value is not None})["decision"]
        if decision == "always":
            self.broker.remember([{"provider": "codex", "category": "tool", "tool": fields["tool"]}])
        return {"action": "decline"} if decision == "deny" else {"action": "accept", "content": {}}

    def answer(self, method, params):
        """The JSON-RPC result for an approval server request, or None for any other request."""
        if method == "mcpServer/elicitation/request":
            return self.mcp_tool(params if isinstance(params, dict) else {})
        if method not in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                          "execCommandApproval", "applyPatchApproval", "item/permissions/requestApproval"):
            return None
        params = params if isinstance(params, dict) else {}
        fields = self.describe(method, params)
        if self.mode == "acceptEdits" and fields["category"] == "edit":
            # Edits are allowed in this mode (Claude Code acceptEdits); commands and other tools are still asked.
            self.broker.emit({"type": "permission.resolved", "id": "perm-mode-" + str(params.get("itemId") or "edit"),
                              "decision": "allow", "source": "rule"})
            return {"decision": LEGACY_DECISIONS["allow"]} if method == "applyPatchApproval" else {"decision": DECISIONS["allow"]}
        decision = self.broker.request({key: value for key, value in fields.items() if value is not None})
        value = decision["decision"]
        if value == "always":
            rule = {"provider": "codex", "category": fields["category"], "tool": fields["tool"]}
            if fields.get("command"):
                rule["command"] = fields["command"]
            if fields.get("path"):
                rule["path"] = fields["path"]
            self.broker.remember([rule])
        if method == "item/permissions/requestApproval":
            granted = params.get("permissions") if value != "deny" else {}
            return {"permissions": granted or {}, "scope": "session" if value == "always" else "turn"}
        if method in ("execCommandApproval", "applyPatchApproval"):
            return {"decision": LEGACY_DECISIONS[value]}
        return {"decision": DECISIONS[value]}

    # Plan review ----------------------------------------------------------------------------------------------
    def plan_turn(self, turn, inputs, model, feedback=None):
        """The planning turn of plan mode: Codex's plan collaboration mode where it has one."""
        text = PLAN_REQUEST if feedback is None else permissions.plan_feedback(feedback) + "\n" + PLAN_REQUEST
        planned = {**turn, "input": [*inputs, {"type": "text", "text": text}], "outputSchema": PLAN_SCHEMA}
        if self.bridge.session.get("nativeCapabilities", {}).get("plan") is True and model:
            planned["collaborationMode"] = {"mode": "plan", "settings": self.settings(model)}
        else:
            planned["approvalPolicy"] = "untrusted"  # Anything beyond a known-safe read is asked while planning.
        return planned

    def settings(self, model):
        return {"model": model, "reasoning_effort": self.bridge.session.get("reasoningEffort"), "developer_instructions": None}

    def review(self, model):
        """Ask the Human about the finished plan; True ends the run (a required decision), False continues it."""
        bridge = self.bridge
        plan = json.loads(bridge.last_message or "null")
        if not isinstance(plan, dict) or plan.get("status") not in ("planned", "needs-human-decision") \
                or not isinstance(plan.get("plan"), str) or not plan["plan"].strip():
            raise ValueError("Native planning result is invalid")
        if plan["status"] == "needs-human-decision":
            bridge.last_message = json.dumps({"status": "needs-human-decision", "resultPath": bridge.state["resultPath"],
                                              "resultText": plan["plan"], "decisionKind": "clarification"})
            bridge.finish_turn()
            return True
        decision = self.broker.request({"tool": "plan", "category": "plan", "title": "Plan", "plan": plan_text(plan["plan"])})
        if decision["decision"] == "keepPlanning":
            turn = self.plan_turn(bridge.result_turn, [], model, decision.get("message") or "")
            self.review_turn_id = bridge.rpc.call("turn/start", turn)["turn"]["id"]
        else:
            mode = decision["decision"]
            self.broker.set_mode(mode)
            self.mode = mode
            run_directory = Path(bridge.state["statePath"]).parent
            working_directory = bridge.session.get("workingDirectory", bridge.session["projectRoot"])
            sandbox, approval = turn_sandbox(mode, bridge.runtime.execution_policy.session_policy(bridge.session),
                                             run_directory, working_directory)
            turn = {**bridge.result_turn, "input": [{"type": "text", "text": IMPLEMENT}],
                    "sandboxPolicy": sandbox, "approvalPolicy": approval}
            if bridge.session.get("nativeCapabilities", {}).get("plan") is True and model:
                turn["collaborationMode"] = {"mode": "default", "settings": self.settings(model)}
            self.review_turn_id = None
            bridge.turn_id = bridge.rpc.call("turn/start", turn)["turn"]["id"]
        bridge.last_message = None
        return False
