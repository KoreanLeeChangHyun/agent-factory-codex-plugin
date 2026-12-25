"""Local stdio Codex adapter; execution and containment remain exec.py-owned."""
from __future__ import annotations

from collections import deque
import contextlib
import hashlib
import os
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from contracts.receipts import receipt_judgment_defect
from execution.prompts import PromptParts
from execution.streaming import DeltaBuffer
from execution.interview import codex_request_events, extract_markers
from execution.conversation import checkpoints, fork as conversation_fork
from adapters.codex.capabilities import (  # noqa: F401 - re-exported; callers patch these names here
    NativeError, RpcError, CAPABILITY_CACHE_TTL, _cached_capabilities, _capability_identity, _probe_capabilities, inspect_capabilities,
)
from adapters.codex.events import NotificationHandlers
from adapters.codex import control as codex_approvals, policy as codex_policy
from execution.providers.permissions import Broker
from hooks import team_inbox
from adapters.codex.transport.rpc import FrameQueue, MAX_RPC_FRAME_BYTES, MAX_RPC_QUEUE_BYTES, Rpc, emit  # noqa: F401 - the module's names stay here
from adapters.codex.transport.compaction import (  # noqa: F401 - callers and tests patch these names here
    await_compaction, compact_fork, compact_fork_process, compact_thread, compact_thread_process, standby_continuity_text,
)


def service_tier(models: list[dict], model: str, fast: bool | None) -> str | None:
    if fast is None:
        return None
    if fast is False:
        return "default"
    selected = next((item for item in models if model in (item.get("model"), item.get("id"))), None)
    if selected is None:
        raise NativeError(f"Model {model!r} is absent from Codex model/list; Fast cannot be selected")
    tiers = selected.get("serviceTiers", [])
    matches = [tier["id"] for tier in tiers if isinstance(tier, dict) and isinstance(tier.get("id"), str)
               and (tier.get("name", "").casefold() == "fast" or tier["id"] in ("fast", "priority"))]
    if len(matches) != 1:
        raise NativeError(f"Model {model!r} does not advertise one unambiguous Fast tier; choose a supporting model or turn Fast off")
    return matches[0]



def fixed_instructions_present(thread: dict, instructions: str) -> bool:
    """Confirm an unchanged contract in the resumed thread's retained native history.

    Only recovery/migration of the delivery sidecar needs this read. Unknown history
    falls back to injection; logs are never rewritten and user text is not evidence.
    """
    marker = "These are the current Agent Factory fixed instructions."
    path = thread.get("path")
    if (marker not in instructions or not isinstance(thread.get("id"), str) or not thread["id"]
            or not isinstance(path, str) or not Path(path).is_absolute()):
        return False
    present = False

    def observe(item):
        nonlocal present
        if item.get("type") != "message" or item.get("role") != "developer":
            return
        body = "\n".join(part.get("text", "") for part in item.get("content", [])
                         if part.get("type") in ("input_text", "text"))
        if marker in body:
            # A later revision supersedes a matching earlier contract. Unrelated
            # native permissions/Skill messages do not replace this contract.
            present = body == instructions or body.startswith(instructions + "\n")

    try:
        with Path(path).open(encoding="utf-8") as stream:
            first = json.loads(next(stream))
            if first.get("type") != "session_meta" or first.get("payload", {}).get("id") != thread.get("id"):
                return False
            for line in stream:
                record = json.loads(line)
                payload = record.get("payload", {})
                if record.get("type") == "compacted":
                    present = False
                    for item in payload.get("replacement_history") or []:
                        observe(item)
                elif record.get("type") == "response_item":
                    observe(payload)
                elif record.get("type") == "event_msg" and payload.get("type") == "thread_rolled_back":
                    present = False
    except (OSError, ValueError, TypeError, AttributeError, StopIteration):
        return False
    return present


# Queued team messages reach an active turn this often; a failed steer waits longer before retrying.
TEAM_CHECK_SECONDS = 2.0
TEAM_RETRY_SECONDS = 30.0



# A Goal turn cannot carry a per-turn outputSchema, so its final message is constrained by
# instructions only. One schema-constrained turn restates the result instead of failing finished work;
# a final message that already satisfies the contract starts no extra turn.
RESULT_REPAIR_REQUEST = (
    "Your previous final message did not satisfy this run's result contract: {reason}\n"
    "The work itself is not in question. Do not use tools, change files or repeat any work in this turn. "
    "Return only the final JSON required by the output schema: the status you reached, `resultPath` exactly "
    "as required, and the complete answer you already reached in `resultText`."
)
# Response contract 2: the same turn also returns the receipt judgment, which only the Agent knows.
RECEIPT_REPAIR_REQUEST = (
    " The schema's receipt fields (`outcome`, `changedPaths`, `tests`, `addressedFindingIds`) must carry "
    "this run's real values: the project-root-relative paths you changed and the own checks you actually ran."
)


def activate_persisted_goal(rpc, thread_id, params, turn):
    """Reload a confirmed paused goal, then let native activation start work.

    Per-turn outputSchema cannot precede native goal activation without starting
    unaccounted work. Put the exact contract in developer instructions instead;
    the runtime continues enforcing JSON/result/receipt validation at exit.
    """
    if turn.get("threadId") != thread_id or "outputSchema" not in turn:
        raise NativeError("Goal startup requires exact thread identity and result contract")
    if any(item.get("type") == "localImage" for item in turn.get("input", [])):
        raise NativeError("Native Goal activation does not support local image input")
    before = rpc.call("thread/goal/get", {"threadId": thread_id}).get("goal")
    if not before or before.get("status") != "paused":
        raise NativeError("Owned Goal must be confirmed paused before backend reload")
    rpc.restart_owned()
    config = {**params.get("config", {}), "features.goals": True}
    if turn.get("effort"):
        config["model_reasoning_effort"] = turn["effort"]
    resume = {**params, "threadId": thread_id, "config": config,
              "developerInstructions": params["developerInstructions"] +
              "\nMandatory final JSON contract for every Goal turn (runtime enforced):\n" +
              json.dumps(turn["outputSchema"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))}
    for key in ("model", "serviceTier"):
        if key in turn:
            resume[key] = turn[key]
    result = rpc.call("thread/resume", resume)
    if result["thread"]["id"] != thread_id:
        raise NativeError("Codex changed session while reloading persisted Goal")
    after = rpc.call("thread/goal/get", {"threadId": thread_id}).get("goal")
    for key in ("threadId", "objective", "status", "tokensUsed", "timeUsedSeconds", "tokenBudget"):
        if not after or after.get(key) != before.get(key):
            raise NativeError("Persisted Goal identity/accounting changed during backend reload")
    # Resuming changes configuration, but existing history can retain the old
    # developer baseline until compaction. Goal activation supplies no turn input.
    # Install this run's request and result contract before it can start a turn.
    rpc.call("thread/inject_items", {"threadId": thread_id, "items": [
        {"type": "message", "role": "developer", "content": [
            {"type": "input_text", "text": resume["developerInstructions"]}]}]})
    return rpc.call("thread/goal/set", {"threadId": thread_id, "status": "active"}).get("goal")


class Bridge(NotificationHandlers):
    def __init__(self, runtime, session, state, rpc):
        from storage.trace import DeliveryRpc
        self.runtime, self.session, self.state, self.rpc = runtime, session, state, DeliveryRpc(rpc, state)
        self.thread_id = None
        self.turn_id = None
        self.goal = None
        self.last_message = None
        self.turn_messages = {}
        # Live previews of agent messages keyed by item id; see stream_text.
        self.deltas = DeltaBuffer()
        self.streams = {}
        self.completed_turns = {}
        self.control_id = None
        self.next_completion_check = 0.0
        self.goal_supported = session.get("nativeCapabilities", {}).get("goal", True)
        self.goal_enabled = session.get("role") in {"main", "work"} and self.goal_supported and (
            session.get("goalMode") is not None or bool(session.get("goal")) or bool(state.get("goalAction")))
        self.stopped = False
        self.planning = state.get("role") == "work" and state.get("executionOptions", {}).get("taskMode") in ("plan", "plan-work", "plan-work-verification")
        self.plan_only = self.planning and state.get("executionOptions", {}).get("taskMode") == "plan"
        self.execution_turn = None
        self.planning_turn_id = None
        self.goal_transition_id = None
        self.goal_start = None
        self.goal_started = False
        self.next_idle_goal_check = 0.0
        self.next_team_check = 0.0
        # The run's own result turn parameters, and the single repair turn started from them.
        self.result_turn = None
        self.repair_turn_id = None
        # The chat's Claude Code permission mode: approval cards and, in plan mode, the plan card (design 26.3).
        mode = codex_approvals.mode_for(state)
        self.approvals = codex_approvals.Approvals(self, Broker(state, session, "codex", emit)) if mode else None
        self.plan_review = mode == "plan" and not self.planning
        self.plan_model = None
        self.rpc.server_request_handler = self.handle_server_request

    def handle_server_request(self, method, params):
        """Answer approval requests through the Human's approval cards; surface Plan-mode request_user_input
        without inventing a Human answer."""
        if self.approvals is not None:
            answer = self.approvals.answer(method, params)
            if answer is not None:
                return answer
        if method != "item/tool/requestUserInput":
            return None
        if self.approvals is not None:
            # The chat's question card answers it in this turn (design-main-chat 29.1.1).
            return self.approvals.questions(params)
        events = codex_request_events(params)
        if not events:
            raise NativeError("Codex request_user_input did not match the Interview question contract")
        for event in events:
            emit(event)
        return {"answers": {question["id"]: {"answers": []}
                            for question in (params or {}).get("questions", [])}}

    def publish_goal(self, goal):
        if goal is not None and (not isinstance(goal, dict) or goal.get("threadId") != self.thread_id):
            raise NativeError("Native goal belongs to a different session")
        self.goal = goal
        fields = {"goal": goal, "goalObservedAt": self.runtime.now()}
        if goal is None or goal.get("status") != "active":
            fields["goalError"] = None
        state_path = Path(self.state["statePath"])
        self.runtime.update_json(state_path, state_path.parent / ".state.lock", lambda value: value.update(fields))
        session_path = self.runtime.session_file(Path(self.session["projectRoot"]), self.state["agentId"])
        self.runtime.update_json(session_path, session_path.parent / ".session-state.lock", lambda value: value.update(fields) if value.get("conversationId") == self.state.get("conversationId") else None)
        emit({"type": "goal.updated", "thread_id": self.thread_id, "goal": goal})

    def get_goal(self):
        goal = self.rpc.call("thread/goal/get", {"threadId": self.thread_id}).get("goal")
        self.publish_goal(goal)
        return goal

    def set_goal(self, **values):
        result = self.rpc.call("thread/goal/set", {"threadId": self.thread_id, **values})
        self.publish_goal(result.get("goal"))

    def control(self, action):
        if action == "get":
            self.get_goal()
            return
        if action in ("clear", "disable", "cancel"):
            session_path = self.runtime.session_file(Path(self.session["projectRoot"]), self.state["agentId"])
            self.runtime.update_json(session_path, session_path.parent / ".session-state.lock", lambda value: value.update({"goalMode": False}) if value.get("conversationId") == self.state.get("conversationId") else None)
            self.rpc.call("thread/goal/clear", {"threadId": self.thread_id})
            self.publish_goal(None)
        elif action == "pause":
            if self.goal:
                self.set_goal(status="paused")
        else:
            raise NativeError("Unsupported live Goal control")
        if self.turn_id is None:
            thread = self.rpc.call("thread/read", {"threadId": self.thread_id, "includeTurns": True}).get("thread", {})
            active = [turn for turn in thread.get("turns", []) if turn.get("status") == "inProgress"]
            if active:
                self.turn_id = active[-1]["id"]
        if self.turn_id:
            self.rpc.call("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id})
        self.stopped = True

    def finish_control(self, action):
        # A Human control is an operational result, never an objective completion.
        text = f"Goal {action}. Native goal: {self.goal.get('status') if self.goal else 'cleared'}.\n"
        terminal = {"status": "needs-human-decision", "resultPath": self.state["resultPath"]}
        if self.runtime.inline_result(self.state):
            terminal["resultText"] = text
        else:
            self.runtime.atomic_write(Path(self.state["resultPath"]), text.encode())
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(terminal)}})

    def setup(self, prompt):
        # The core owns reinjection of developer instructions during compaction,
        # including inside a turn. Never race notifications with a user turn.
        # Every owned start/resume installs today's fixed text, also for sessions
        # created before this protocol. The sidecar handles ordinary reuse; native
        # retained history can confirm delivery after a fork or sidecar recovery.
        parts = prompt if isinstance(prompt, PromptParts) else None
        if parts is not None:
            developer_instructions = prompt.fixed + codex_policy.PLAN_TOOL_INSTRUCTION
            full_prompt = prompt.full
            # A fork without a recorded turn continues from the earlier conversation as text (F04).
            prompt = conversation_fork.history_prefix(self.session) + prompt.dynamic
        else:
            # Historical direct adapter callers retain full-prompt semantics.
            developer_instructions = full_prompt = prompt
        if not getattr(self.rpc, "initialized", False):
            self.rpc.call("initialize", {"clientInfo": {"name": "agent_factory", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
            self.rpc.write({"method": "initialized"})
            self.rpc.initialized = True
        if codex_policy.guard_environment(self.state, self.session):
            codex_policy.ensure_guard_trusted(self.rpc, self.session.get("workingDirectory", self.session["projectRoot"]))
        if self.session.get("nativeCapabilities", {}).get("instructionDelivery") is True:
            # Compose effective user/project configuration before creating a thread.
            # A failed/ambiguous read must not silently discard user instructions.
            effective = self.rpc.call("config/read", {"cwd": self.session.get("workingDirectory", self.session["projectRoot"]), "includeLayers": False})
            values = effective.get("config") if isinstance(effective, dict) else None
            if not isinstance(values, dict):
                raise NativeError("Effective Codex configuration is unavailable")
            inherited = values.get("developer_instructions")
            if inherited is not None and not isinstance(inherited, str):
                raise NativeError("Invalid configured developer instructions")
            if inherited:
                developer_instructions = inherited + "\n\n" + developer_instructions
                full_prompt = inherited + "\n\n" + full_prompt
        wants_goal = self.session.get("goalMode") is True or bool(self.state.get("goalAction"))
        if wants_goal and not self.goal_supported:
            raise NativeError("Installed backend lacks Goal APIs; update/select Codex to manage this objective")
        if self.session.get("goal") and not self.goal_supported:
            self.runtime.record_goal_uncertainty(Path(self.state["statePath"]),
                "Goal APIs unavailable: off disables continuation locally but native clearing is unconfirmed; restore Goal support and refresh")
        # Loading a persisted active goal must not race schema installation.
        # Native lifecycle RPCs remain available with continuation disabled.
        # Reasoning items carry an empty summary unless one is requested; the chat shows this summary.
        config = {"features.goals": False, "model_reasoning_summary": "auto", "tools.update_plan.enabled": True}
        if self.session.get("fast") is False:
            config["service_tier"] = "default"
        if self.session.get("reasoningEffort"):
            config["model_reasoning_effort"] = self.session["reasoningEffort"]
        policy = self.runtime.execution_policy.session_policy(self.session)
        config.update(self.runtime.execution_policy.config(policy, Path(self.state["statePath"]).parent))
        params = {"cwd": self.session.get("workingDirectory", self.session["projectRoot"]),
                  **({"permissions": config["default_permissions"]} if "default_permissions" in config else {"sandbox": policy["sandboxPolicy"]["type"]}),
                  "approvalPolicy": policy["approvalPolicy"], "config": config,
                  "developerInstructions": developer_instructions}
        if self.approvals is not None:
            # Questions reach the chat in every collaboration mode, not only plan (design-main-chat 29.1.1).
            config["features.default_mode_request_user_input"] = True
            codex_approvals.apply_mode(codex_approvals.mode_for(self.state), policy, config, params,
                                       Path(self.state["statePath"]).parent, params["cwd"])
        if self.planning:
            params["developerInstructions"] += "\nHost phase contract: while actual collaboration mode is plan, inspect and plan only, produce the planning output schema and no receipt. In default mode implement and follow the original final result/receipt contract. For taskMode plan, stop after planning; the host records its read-only completion receipt. Other Plan routes automatically transition within this same Work session after a planned result; required unresolved Human choices stop execution.\n"
        if self.session.get("model"):
            params["model"] = self.session["model"]
        fork = conversation_fork.pending(self.session)
        if fork and (fork.get("point") or {}).get("turnId"):
            # A forked agent's first run continues the source thread through the fork point in a new thread
            # (contract WC-cli-feature-parity F04); the source thread is not changed.
            forked = self.rpc.call("thread/fork", {"threadId": fork["sessionId"], "lastTurnId": fork["point"]["turnId"],
                                                   "excludeTurns": True, "cwd": params["cwd"]}, timeout=None)
            fork_id = (forked.get("thread") or {}).get("id") if isinstance(forked, dict) else None
            if not isinstance(fork_id, str) or not fork_id or fork_id == fork["sessionId"]:
                raise NativeError("Codex did not create a distinct forked thread")
            self.session["sessionId"] = fork_id
        prior = self.session.get("sessionId")
        if prior:
            params["threadId"] = prior
        if getattr(self.rpc, "retained_thread", None):
            # Run-scoped environment (parent state and permission snapshot) changes
            # on every send. Restart our owned server before resume so a loaded
            # thread cannot retain the previous run's configuration. Codex has no
            # thread/unload RPC; thread/unsubscribe leaves it loaded for a grace
            # period and therefore cannot provide this configuration boundary.
            self.rpc.restart_owned()
            self.rpc.retained_thread = None
        response = self.rpc.call("thread/resume" if prior else "thread/start", params, timeout=None)
        self.thread_id = response["thread"]["id"]
        if prior and prior != self.thread_id:
            raise NativeError("Codex resumed a different session")
        delivery_record = None
        pending_fixed_update = False
        if parts is not None:
            delivery_path = self.runtime.session_file(
                Path(self.session["projectRoot"]), self.state["agentId"]
            ).with_name("instruction-delivery.json")
            delivery_record = {"version": 1, "threadId": self.thread_id,
                               "fixedSha256": hashlib.sha256(developer_instructions.encode("utf-8")).hexdigest()}
            try:
                previous_delivery = self.runtime.safe_read_json(delivery_path)
            except self.runtime.ContractError as error:
                if error.code != "file_not_found":
                    raise
                previous_delivery = None
            pending_fixed_update = bool(prior and previous_delivery != delivery_record)
            if pending_fixed_update and fixed_instructions_present(response["thread"], developer_instructions):
                pending_fixed_update = False
        emit({"type": "thread.started", "thread_id": self.thread_id})
        fast = self.session.get("fast") if self.state.get("goalAction") in (None, "resume", "reopen") else None
        models = []
        if fast is True:
            cursor = None
            while True:
                page = self.rpc.call("model/list", {"limit": 100, **({"cursor": cursor} if cursor else {})})
                models.extend(page.get("data", []))
                cursor = page.get("nextCursor")
                if not cursor:
                    break
        tier = service_tier(models, response.get("model", self.session.get("model", "")), fast)
        inputs = [{"type": "text", "text": prompt}]
        continuity = standby_continuity_text(self.state.get("standbyContinuity"))
        if continuity:
            # Fallback paths below rewrite input[0]; the prompt stays first.
            inputs.append({"type": "text", "text": continuity})
        inputs.extend({"type": "localImage", "path": image["path"]} for image in self.state.get("imageInputs", []))
        turn = {"threadId": self.thread_id, "input": inputs,
                "cwd": self.session.get("workingDirectory", self.session["projectRoot"]),
                "outputSchema": self.runtime.safe_read_json(Path(self.state["responseSchemaPath"]))}
        if self.session.get("model"):
            turn["model"] = self.session["model"]
        if self.session.get("reasoningEffort"):
            turn["effort"] = self.session["reasoningEffort"]
        if tier is not None and self.session.get("nativeCapabilities", {}).get("fast", True):
            turn["serviceTier"] = tier
        self.result_turn = {key: value for key, value in turn.items() if key != "input"}
        if self.planning:
            if self.session.get("nativeCapabilities", {}).get("plan") is not True:
                raise NativeError("Installed Codex lacks genuine Plan collaboration mode")
            masks = self.rpc.call("collaborationMode/list", {}).get("data", [])
            if not all(any(isinstance(mask, dict) and mask.get("mode") == mode for mask in masks) for mode in ("plan", "default")):
                raise NativeError("Codex does not advertise both Plan and default collaboration modes")
            model = response.get("model") or self.session.get("model")
            if not model:
                raise NativeError("Plan collaboration requires the resolved Codex model")
            settings = {"model": model, "reasoning_effort": self.session.get("reasoningEffort"), "developer_instructions": None}
            self.execution_turn = {**turn, "collaborationMode": {"mode": "default", "settings": settings},
                                   "input": [{"type": "text", "text": "Execute the plan in this same Work session within the already authorized request. Respect unresolved Human decisions. Complete the original result and receipt contract.\n" + prompt}]}
            turn = {**turn, "collaborationMode": {"mode": "plan", "settings": settings},
                    "input": [*inputs, {"type": "text", "text": "This is the planning phase only. Inspect and plan the bounded request without implementation or a Work receipt. Return the planning schema. Use needs-human-decision only for a required unresolved Human choice; otherwise return planned. The host stops after planning for taskMode plan; otherwise it transitions this same session to execution automatically."}],
                    "outputSchema": {"type": "object", "additionalProperties": False,
                                     "properties": {"status": {"type": "string", "enum": ["planned", "needs-human-decision"]}, "plan": {"type": "string", "minLength": 1}},
                                     "required": ["status", "plan"]}}
        if self.plan_review:
            self.plan_model = response.get("model") or self.session.get("model")
            turn = self.approvals.plan_turn(turn, inputs, self.plan_model)
        activate_goal = False
        if self.goal_enabled:
            self.get_goal()
            action = self.state.get("goalAction")
            if action in ("get", "pause", "cancel", "clear", "disable"):
                self.control(action)
                self.finish_control(action)
                return False
            mode = self.session.get("goalMode")
            if mode is False:
                if self.goal:
                    self.rpc.call("thread/goal/clear", {"threadId": self.thread_id})
                    self.publish_goal(None)
            elif mode is True:
                objective = self.state.get("goalObjective")
                if objective:
                    if self.runtime.structured_receipt(self.state):
                        objective += ("\nReceipt lifecycle: finish the bounded work and return the final JSON with truthful "
                                      "receipt fields. The runtime creates receipt.json AFTER that final response. "
                                      "Do not wait for that file or block this Goal solely because it does not exist yet.")
                    self.set_goal(objective=objective, status="paused")
                    activate_goal = True
                elif self.goal:
                    activate_goal = self.goal.get("status") == "active" or self.state.get("executionOptions", {}).get("goalMode") is True or action in ("resume", "reopen")
                    if activate_goal:
                        self.set_goal(status="paused")
                else:
                    raise NativeError("Goal needs a nonempty objective (--goal-objective)")
        if pending_fixed_update and (not activate_goal or self.planning):
            # Resume configuration need not replace history before compaction.
            # A Goal activation installs the complete current contract itself;
            # inject fixed-only updates only for turns that need them, before start.
            try:
                self.rpc.call("thread/inject_items", {"threadId": self.thread_id, "items": [
                    {"type": "message", "role": "developer", "content": [
                        {"type": "input_text", "text": developer_instructions}]}]})
            except RpcError as error:
                if error.code != -32601:
                    raise
                # Only definite method-not-found permits the historical fallback.
                turn["input"][0]["text"] = full_prompt
                if self.planning:
                    self.execution_turn["input"][0]["text"] = (
                        "Execute the plan in this same Work session within the already authorized request. "
                        "Respect unresolved Human decisions. Complete the original result and receipt contract.\n" + full_prompt)
                delivery_record = None
        if activate_goal:
            # Native Goal starts without turn input; keep the run's path explicit
            # even when the caller supplies plain text and the schema is stable.
            full_prompt += "\nCurrent run resultPath: " + json.dumps(self.state["resultPath"], ensure_ascii=False) + "\n"
        if activate_goal and self.planning:
            # Keep Goal paused until an actual default-mode transition completes.
            self.goal_start = ({**params, "developerInstructions": full_prompt}, self.execution_turn)
            activate_goal = False
        if activate_goal:
            # Native Goal activation starts without turn/start input. Its owned
            # reload must retain this run's complete request/result contract.
            params["developerInstructions"] = full_prompt
            goal = activate_persisted_goal(self.rpc, self.thread_id, params, turn)
            self.turn_id = None
            self.publish_goal(goal)
            self.goal_started = True
        else:
            result = self.rpc.call("turn/start", turn)
            self.turn_id = result["turn"]["id"]
            if self.planning:
                self.planning_turn_id = self.turn_id
            if self.plan_review:
                self.approvals.review_turn_id = self.turn_id
        if delivery_record is not None:
            self.runtime.atomic_write_json(delivery_path, delivery_record)
        return True

    def start_result_repair(self, reason):
        """Start the one repair turn for an invalid final result; False when none is available."""
        if self.repair_turn_id is not None or self.result_turn is None or self.planning:
            return False
        request = RESULT_REPAIR_REQUEST.format(reason=reason)
        if self.runtime.structured_receipt(self.state):
            request += RECEIPT_REPAIR_REQUEST
        try:
            result = self.rpc.call("turn/start", {**self.result_turn, "input": [{"type": "text", "text": request}]})
        except RpcError:
            return False  # Report the original contract failure, not the failed repair.
        self.repair_turn_id = self.turn_id = result["turn"]["id"]
        self.last_message = None
        emit({"type": "native.commentary",
              "text": "The final response did not match the result contract; the runtime requested it once more."})
        return True

    def finish_turn(self, turn_id=None):
        """Emit the terminal result. False means a repair turn started and the run continues."""
        if not self.last_message:
            # A completed turn can end on commentary alone; ask for the result as for an invalid one.
            failure = "Native turn returned no final result"
            if self.start_result_repair(failure):
                return False
            defect = NativeError(failure)
            defect.code, defect.stage, defect.turn_id = "result_missing", "finish_turn", turn_id or self.turn_id
            raise defect
        message = self.last_message
        try:
            terminal = json.loads(message)
        except (json.JSONDecodeError, TypeError) as error:
            failure = (
                "Native final result is not valid JSON "
                f"(stage=finish_turn, turn={turn_id or self.turn_id or 'unknown'}, "
                f"characters={len(message) if isinstance(message, str) else 'non-text'}). "
                "The Goal status does not prove managed result completion; the final response must match the result schema."
            )
            if self.start_result_repair(failure):
                return False
            defect = NativeError(failure)
            defect.code, defect.stage, defect.turn_id = "result_invalid", "finish_turn", turn_id or self.turn_id
            raise defect from error
        if isinstance(terminal, dict) and isinstance(terminal.get("resultText"), str):
            terminal["resultText"], questions = extract_markers(terminal["resultText"])
            for question in questions:
                emit(question)
            message = json.dumps(terminal, ensure_ascii=False)
        try:
            self.runtime.validate_terminal_result(terminal, self.state)
        except self.runtime.ContractError as error:
            if self.start_result_repair(error.message):
                return False
            defect = NativeError(error.message)
            defect.code, defect.stage, defect.turn_id = error.code, "finish_turn", turn_id or self.turn_id
            raise defect from error
        if self.goal_started and (not self.goal or self.goal.get("status") != "complete"):
            # Never rewrite a reported failure or a real Human decision as success.
            if terminal["status"] == "completed":
                status = self.goal.get("status") if self.goal else "cleared"
                terminal["status"] = "failed"
                terminal["decisionKind"] = None
                terminal["resultText"] = f"Native Goal stopped without completion ({status}).\n" + terminal["resultText"]
                message = json.dumps(terminal)
        if terminal["status"] == "completed" and self.runtime.structured_receipt(self.state):
            # The runtime never fills receipt values. Ask the Agent once, schema-constrained; a result
            # still lacking them is emitted as returned and fails as `receipt_missing` at the run boundary.
            defect = receipt_judgment_defect(terminal)
            if defect and self.start_result_repair(f"the result is `completed` but {defect}."):
                return False
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": message}})
        return True

    def finish_latest_goal_turn(self, *, force=False):
        """Join current native state to consumed events for the same latest turn.

        RPC reads can overtake our event consumer. A terminal goal snapshot is
        not a completion marker for whichever turn happened to be consumed last.
        """
        if self.planning or self.goal_transition_id:
            return False
        if self.repair_turn_id is not None and self.repair_turn_id not in self.completed_turns:
            return False  # The repair turn owns the result; never re-judge the turn it replaces.
        now = time.monotonic()
        if not force and now < self.next_completion_check:
            return False
        # New completions bypass coalescing; idle retries retain recovery.
        goal = self.get_goal()
        if goal and goal.get("status") == "active":
            return False
        thread = self.rpc.call("thread/read", {"threadId": self.thread_id, "includeTurns": True}).get("thread", {})
        self.next_completion_check = time.monotonic() + 1.0
        if thread.get("id") != self.thread_id:
            raise NativeError("Native completion history belongs to a different thread")
        turns = thread.get("turns")
        if not isinstance(turns, list) or not turns:
            raise NativeError("Native completion history has no applicable turn")
        latest = turns[-1]
        latest_id, status = latest.get("id"), latest.get("status")
        if not isinstance(latest_id, str):
            raise NativeError("Native latest turn has no identity")
        if status == "inProgress" or thread.get("status", {}).get("type") == "active":
            return False
        # Wait for the authoritative latest turn's own completion and item
        # events, not queue emptiness or a fixed delay. Earlier turns cannot win.
        if latest_id not in self.completed_turns:
            return False
        if status != "completed" or self.completed_turns[latest_id] != status:
            raise NativeError(f"Native final turn {status}: {json.dumps(latest.get('error'))[:2000]}")
        self.last_message = self.turn_messages.get(latest_id)
        return self.finish_turn(turn_id=latest_id)

    def run(self, prompt):
        try:
            if not self.setup(prompt):
                return
            from storage.files import ChangedJsonReader
            control_reader = ChangedJsonReader(Path(self.state["statePath"]), self.runtime.safe_read_json)
            while True:
                current = control_reader.read()
                control = current.get("goalControl")
                if current.get("cancelRequested"):
                    if self.goal_enabled:
                        self.control("pause")
                    return
                if control and control.get("id") != self.control_id:
                    self.control_id = control["id"]
                    self.control(control["action"])
                    emit({"type": "goal.control", "controlId": self.control_id, "action": control["action"]})
                    if control["action"] != "get":
                        self.finish_control(control["action"])
                        return
                self.steer_team_messages()
                try:
                    event = self.rpc.event()
                except queue.Empty:
                    for pending in self.deltas.flush():
                        emit(pending)
                    # A native idle/status transition can lag turn completion.
                    # Recheck authoritative history, never treat an empty queue
                    # itself as evidence that all native work is complete.
                    if self.goal_enabled and self.completed_turns and (self.goal is None or self.goal.get("status") != "active"):
                        if time.monotonic() >= self.next_idle_goal_check:
                            self.next_idle_goal_check = time.monotonic() + 1.0
                            if self.finish_latest_goal_turn():
                                return
                    continue
                method, params = event.get("method"), event.get("params", {})
                if params.get("threadId") not in (None, self.thread_id):
                    continue
                if self.handle(method, params):
                    return
        except Exception as error:
            from storage.trace import exception
            exception(self.state, "provider.adapter.failed", error)
            # Best effort only: state/events report an unconfirmed pause if RPC fails.
            if self.thread_id and self.goal_enabled and self.goal and self.goal.get("status") == "active":
                try:
                    self.set_goal(status="paused")
                except Exception:
                    self.runtime.record_goal_uncertainty(Path(self.state["statePath"]), "Native pause unconfirmed; refresh Goal before reopening")
            raise


    def steer_team_messages(self):
        """Hand queued team messages to the active turn between its steps, as the Claude hook does."""
        if self.turn_id is None or self.thread_id is None or time.monotonic() < self.next_team_check:
            return
        self.next_team_check = time.monotonic() + TEAM_CHECK_SECONDS
        try:
            text, ids = team_inbox.collect(self.state["statePath"])
            if not text:
                return
            self.rpc.call("turn/steer", {"threadId": self.thread_id, "expectedTurnId": self.turn_id,
                                         "input": [{"type": "text", "text": text}]})
            team_inbox.mark(self.state["statePath"], ids, "steer")
        except Exception as error:  # noqa: BLE001 - delivery is auxiliary and must never end the run
            # The turn may have just ended; the next turn or the agent's own inbox check delivers them.
            self.next_team_check = time.monotonic() + TEAM_RETRY_SECONDS
            from storage.trace import record
            record(self.state, "team.steer.skipped", reason=str(error)[:300])
            return
        from storage.trace import record
        record(self.state, "team.steer.delivered", messageIds=ids, turnId=self.turn_id)


def bridge_services():
    """Explicit services consumed by the native bridge; no CLI orchestrator import."""
    from types import SimpleNamespace
    from storage import paths as runtime_paths  # noqa: F401 - collected through locals() below
    from adapters.codex import policy as execution_policy  # noqa: F401 - collected through locals() below
    from adapters.codex.control import record_goal_uncertainty  # noqa: F401 - collected through locals() below
    from storage.errors import ContractError  # noqa: F401 - collected through locals() below
    from storage.files import atomic_write, atomic_write_json, safe_read_json, session_file, update_json  # noqa: F401 - collected through locals() below
    from system.containment import now  # noqa: F401 - collected through locals() below
    from system.transport import inline_result, structured_receipt, validate_terminal_result  # noqa: F401 - collected through locals() below
    return SimpleNamespace(**{name: value for name, value in locals().items() if name != "SimpleNamespace"})



def main():
    if sys.argv[1:] == ["--connection-host"]:
        return connection_host()
    if sys.argv[1:] == ["--connection-worker"]:
        return connection_worker()
    runtime = bridge_services()
    state = runtime.safe_read_json(Path(sys.argv[1]))
    runtime.runtime_paths.bind(state["runtimeBinding"])
    session = runtime.safe_read_json(Path(state["nativeSessionPath"]))
    try:
        return run_request(runtime, state, session)
    finally:
        # The run's end state bounds what a later rewind restores (contract F14).
        checkpoints.capture_after(state)


def run_request(runtime, state, session):
    if (os.environ.get("AGENT_FACTORY_CODEX_POOL") and session.get("role") == "main"
            and not session.get("goalMode") and not session.get("goal") and not state.get("goalAction")):
        return pooled_request()
    prompt = sys.stdin.read()
    if sys.argv[2:] == ["--prompt-parts"]:
        prompt = PromptParts.decode(prompt)
    elif sys.argv[2:]:
        raise NativeError("Unsupported native prompt transport")
    def process_factory():
        command, environment = codex_policy.app_server(session, state)
        return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr,
                                text=True, encoding="utf-8", bufsize=1, env=environment)
    rpc = Rpc(process_factory(), process_factory=process_factory)
    try:
        Bridge(runtime, session, state, rpc).run(prompt)
        return 0
    except Exception as error:
        # Same diagnostic fields as the pooled path, so result_invalid stays a contract failure.
        emit({"type": "error", "message": str(error)[:4000],
              "code": getattr(error, "code", "native_backend_error"),
              "stage": getattr(error, "stage", "adapter"), "turnId": getattr(error, "turn_id", None),
              "requestId": getattr(error, "request_id", None)})
        return 1
    finally:
        # No detached service: parent containment owns this process and descendants.
        with contextlib.suppress(Exception):
            rpc.process.stdin.close()
            rpc.process.terminate()
            rpc.process.wait(timeout=2)



# The connection pool uses the names above through this package.
from adapters.codex.transport.pool import connection_host, connection_worker, pool_identity, pooled_request  # noqa: E402,F401
