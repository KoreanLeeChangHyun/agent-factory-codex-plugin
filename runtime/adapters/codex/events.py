"""Translate Codex app-server item notifications into runtime events."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from execution.streaming import JsonStringField
from adapters.codex.capabilities import NativeError
from adapters import hook_runs
from adapters.plan_progress import plan_progress

# app-server item types -> runtime item types shared with the Claude adapter and the extension.
ITEM_TYPES = {"commandExecution": "command_execution", "fileChange": "file_change", "mcpToolCall": "mcp_tool_call"}


def item_event(method: str, item: dict) -> dict:
    """item/started|completed for a non-message item as an item.started|completed runtime event."""
    item = dict(item)
    item["type"] = ITEM_TYPES.get(item.get("type"), item.get("type"))
    if "exitCode" in item:
        item["exit_code"] = item.pop("exitCode")
    return {"type": method.replace("/", "."), "item": item}


class CommentaryText:
    """Stream plain commentary verbatim or extract resultText from schema JSON."""

    def __init__(self):
        self.buffer = ""
        self.decoder = JsonStringField()

    def feed(self, fragment: str) -> str:
        if self.decoder is False:
            return fragment
        if self.decoder.start is not None:
            return self.decoder.feed(fragment)
        self.buffer += fragment
        decoded = self.decoder.feed(fragment)
        if self.decoder.start is not None:
            self.buffer = ""
            return decoded
        # Invalid JSON, a non-string resultText, or a complete root without
        # resultText is ordinary commentary. Replay its buffered prefix once.
        if self.decoder.closed:
            text, self.buffer, self.decoder = self.buffer, "", False
            return text
        return ""


def agent_message_stream(item: dict):
    """Live-preview stream for an agent message, unwrapping structured resultText."""
    return ("commentary", CommentaryText()) if item.get("phase") == "commentary" else ("final", JsonStringField())


def commentary_text(item: dict) -> str:
    """Return the authoritative commentary text without exposing its schema envelope."""
    text = item.get("text", "")
    if not isinstance(text, str):
        return ""
    try:
        structured = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text
    result = structured.get("resultText") if isinstance(structured, dict) else None
    return result if isinstance(result, str) else text


def emit(event):
    from adapters.codex import transport
    transport.emit(event)


def activate_persisted_goal(*args, **kwargs):
    from adapters.codex import transport
    return transport.activate_persisted_goal(*args, **kwargs)


class NotificationHandlers:
    """app-server notification handlers mixed into the transport Bridge, which owns the state."""

    # app-server notification -> handler; a handler returning True ends the run.
    HANDLERS = {
        "thread/tokenUsage/updated": "on_token_usage",
        "thread/goal/updated": "on_goal_updated",
        "thread/goal/cleared": "on_goal_cleared",
        "thread/status/changed": "on_status_changed",
        "turn/started": "on_turn_started",
        "item/started": "on_item",
        "item/completed": "on_item",
        "item/agentMessage/delta": "on_agent_message_delta",
        "turn/completed": "on_turn_completed",
        "turn/plan/updated": "on_plan_updated",
        "hook/completed": "on_hook_completed",
        "error": "on_error",
    }

    def handle(self, method, params):
        handler = self.HANDLERS.get(method)
        return bool(handler and getattr(self, handler)(method, params))

    def on_token_usage(self, method, params):
        # Ignore restored history notifications from earlier managed runs.
        owner = params.get("turnId")
        if isinstance(owner, str) and (owner == self.turn_id or owner in self.completed_turns):
            emit({"type": "token.usage", "turn_id": owner,
                  "tokenUsage": params.get("tokenUsage")})
            usage = params.get("tokenUsage")
            if isinstance(usage, dict) and owner == self.turn_id:
                last = usage.get("last")
                last = last if isinstance(last, dict) else {}
                # Keep the provider's last-inference count and denominator;
                # never substitute session-cumulative usage or catalog limits.
                emit({"type": "provider.context", "turn_id": owner,
                      "session_id": params.get("threadId"),
                      "usedTokens": last.get("totalTokens"),
                      "contextWindowTokens": usage.get("modelContextWindow"),
                      "source": "thread/tokenUsage/updated.tokenUsage.last.totalTokens",
                      "observedAt": datetime.now(timezone.utc).isoformat(),
                      "estimated": True})
        return False

    def on_goal_updated(self, method, params):
        self.publish_goal(params.get("goal"))
        if self.completed_turns and self.goal and self.goal.get("status") != "active":
            if self.finish_latest_goal_turn():
                return True
        return False

    def on_goal_cleared(self, method, params):
        self.publish_goal(None)
        if self.completed_turns and self.finish_latest_goal_turn():
            return True
        return False

    def on_status_changed(self, method, params):
        if self.goal_enabled and self.completed_turns and params.get("status", {}).get("type") == "idle":
            if self.finish_latest_goal_turn():
                return True
        return False

    def on_turn_started(self, method, params):
        self.turn_id = params["turn"]["id"]
        self.last_message = None
        emit({"type": "turn.started", "turn_id": self.turn_id})
        return False

    def on_item(self, method, params):
        item = dict(params.get("item", {}))
        kind = item.get("type")
        if kind == "agentMessage":
            identity = str(item.get("id", ""))
            if method == "item/started":
                # Current Codex versions can schema-wrap commentary as well as the final message.
                self.streams[identity] = agent_message_stream(item)
            else:
                for pending in self.deltas.flush(identity):
                    emit(pending)
                self.streams.pop(identity, None)
            if method == "item/completed" and item.get("phase") != "commentary":
                owner = params.get("turnId", self.turn_id)
                if not isinstance(owner, str):
                    raise NativeError("Native final message has no turn identity")
                self.turn_messages[owner] = item.get("text")
            # Retain commentary; terminal messages are emitted only at run end.
            if item.get("phase") == "commentary":
                emit({"type": "native.commentary", "text": commentary_text(item)})
        else:
            if getattr(self, "approvals", None) is not None:
                self.approvals.observe(item)
            emit(item_event(method, item))
        return False

    def on_plan_updated(self, method, params):
        # Only this run's turn counts; restored history can replay an earlier plan.
        if params.get("turnId") == self.turn_id:
            progress = plan_progress(params.get("plan"))
            if progress:
                emit(progress)
        return False

    def on_hook_completed(self, method, params):
        # A hook that blocked, failed or printed something becomes a chat activity row (design-main-chat 30.1).
        if params.get("turnId") in (None, self.turn_id):
            run = hook_runs.codex(params)
            if run:
                emit(run)
        return False

    def on_agent_message_delta(self, method, params):
        identity = str(params.get("itemId", ""))
        if identity in self.streams:
            stream, field = self.streams[identity]
            text = str(params.get("delta", ""))
            for pending in self.deltas.add(stream, identity, field.feed(text) if field else text):
                emit(pending)
        return False

    def on_turn_completed(self, method, params):
        turn = params["turn"]
        if self.turn_id == turn["id"]:
            self.turn_id = None
        self.completed_turns[turn["id"]] = turn.get("status")
        self.last_message = self.turn_messages.get(turn["id"])
        emit({"type": "turn.completed", "turn_id": turn["id"]})
        if turn.get("status") != "completed":
            raise NativeError(f"Native turn {turn.get('status')}: {json.dumps(turn.get('error'))[:2000]}")
        approvals = getattr(self, "approvals", None)
        if approvals is not None and approvals.review_turn_id == turn["id"]:
            return approvals.review(self.plan_model)
        if self.planning and turn["id"] == self.planning_turn_id:
            plan = json.loads(self.last_message or "null")
            if (not isinstance(plan, dict) or set(plan) != {"status", "plan"}
                    or plan.get("status") not in {"planned", "needs-human-decision"}
                    or not isinstance(plan.get("plan"), str) or not plan["plan"].strip()):
                raise NativeError("Native planning result is invalid")
            from tasks.plan_receipt import record_plan, record_plan_only_receipt
            record_plan(self.state, plan)
            if plan["status"] == "needs-human-decision":
                self.last_message = json.dumps({"status": "needs-human-decision", "resultPath": self.state["resultPath"], "resultText": plan["plan"], "decisionKind": "clarification"})
                self.finish_turn()
                return True
            # Cancellation/input authority is checked again before the automatic transition.
            current = self.runtime.safe_read_json(Path(self.state["statePath"]))
            if current.get("cancelRequested"):
                return True
            if self.plan_only:
                # Plan mode cannot write files. The host records only read-only completion.
                record_plan_only_receipt(self.state)
                self.last_message = json.dumps({"status": "completed", "resultPath": self.state["resultPath"], "resultText": plan["plan"]})
                self.finish_turn()
                return True
            self.planning = False
            emit({"type": "native.commentary", "text": "Planning is complete. Implementation is starting in the same Work session."})
            execution_turn = self.execution_turn
            if self.goal_start:
                # This turn switches the persisted collaboration mode only;
                # native Goal owns implementation and continued execution.
                execution_turn = {**execution_turn,
                    "input": [{"type": "text", "text": "Switch to default collaboration mode. Do not implement or use tools in this transition turn. Return only {\"status\":\"ready\"}; the host will activate the bounded native Goal next."}],
                    "outputSchema": {"type": "object", "properties": {"status": {"const": "ready"}},
                                     "required": ["status"], "additionalProperties": False}}
            result = self.rpc.call("turn/start", execution_turn)
            self.turn_id = result["turn"]["id"]
            if self.goal_start:
                self.goal_transition_id = self.turn_id
            self.last_message = None
            return False
        if self.goal_transition_id == turn["id"]:
            if json.loads(self.last_message or "null") != {"status": "ready"}:
                raise NativeError("Native default-mode transition did not complete")
            current = self.runtime.safe_read_json(Path(self.state["statePath"]))
            if current.get("cancelRequested"):
                return True
            params, execution_turn = self.goal_start
            goal = activate_persisted_goal(self.rpc, self.thread_id, params, execution_turn)
            self.goal_transition_id = None
            self.goal_started = True
            self.publish_goal(goal)
            self.last_message = None
            # Planning and transition output cannot complete the Goal.
            self.completed_turns.clear()
            self.turn_messages.clear()
            return False
        if self.goal_enabled:
            if self.finish_latest_goal_turn(force=True):
                return True
            emit({"type": "goal.continuing", "thread_id": self.thread_id})
            return False
        return self.finish_turn()

    def on_error(self, method, params):
        if not params.get("willRetry"):
            raise NativeError(json.dumps(params.get("error", params))[:2000])
        return False
