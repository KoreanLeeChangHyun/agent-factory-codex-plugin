"""Claude Code permission modes, per-tool approval requests and plan review for every provider.

The single–helper chat offers Claude Code's permission modes (code.claude.com/docs/en/permissions, checked 2026-12-20)
for Claude, Codex and Antigravity alike. A provider adapter asks the Human through `Broker.request`: the request is
written into the run directory and announced as a `permission.requested` event; the host answers it with
`exec.py permission`, which writes the decision next to it; the adapter polls for that decision and answers the
provider. Design: docs/skills/design-main-chat/references/permission-modes.md.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from storage.errors import ContractError
from storage.files import atomic_write_json, now, safe_read_json, session_file, update_json

MODES = ("default", "acceptEdits", "plan", "auto", "bypassPermissions")
# Claude Code's Shift+Tab order: default → acceptEdits → plan, then bypassPermissions and auto "in that order".
CYCLE = ("default", "acceptEdits", "plan", "bypassPermissions", "auto")
# The former execution permission values and the nearest mode (design 26.2).
LEGACY = {"cli-default": "default", "read-only": "default", "workspace-write": "acceptEdits",
          "danger-full-access": "bypassPermissions", "bypass": "bypassPermissions"}
TOOL_DECISIONS = ("allow", "deny", "always")
PLAN_DECISIONS = ("acceptEdits", "default", "keepPlanning")
# A provider's question to the Human (Claude AskUserQuestion, Codex request_user_input; design-main-chat 29.1).
QUESTION_DECISIONS = ("answer", "decline")
MAX_QUESTIONS = 8
MAX_OPTIONS = 12
MAX_ANSWER_CHARACTERS = 8000
DECLINED = "The user declined to answer these questions. Continue on your own judgment and say what you assumed."
# Codex approval policy of each mode (design 26.3). Like Claude Code, the Human's approvals are the control: the
# sandbox stays the host-captured one, because a narrower OS sandbox (bwrap) fails outright where user namespaces are
# unavailable (observed 2026-12-20: "bwrap: loopback: Failed RTM_NEWADDR"). `acceptEdits` answers file changes itself.
CODEX_POLICY = {"default": "untrusted", "acceptEdits": "untrusted", "plan": "untrusted", "auto": "on-request",
                "bypassPermissions": "never"}
POLL_SECONDS = 0.2
DIRECTORY = "permissions"
DENIED = "The user denied this tool call. Do not retry it; continue with what you can do without it or explain what is needed."
KEEP_PLANNING = "The user wants to keep planning and has not approved the plan. Revise it"


TOOL_GUIDANCE = (
    "\n\nPermission mode: {mode}. The chat asks the Human to approve each tool call as you make it, so do not stop to ask "
    "for approval before starting: carry out the request and make the tool calls. When a call is denied, do not retry it; "
    "continue with what you can do without it and say what was not done.\n")


def tool_guidance(mode: str | None) -> str:
    """Instructions of a mode whose tool calls the Human approves in the chat; none without a mode or when bypassing."""
    return TOOL_GUIDANCE.format(mode=mode) if mode in MODES and mode != "bypassPermissions" else ""


QUESTION_GUIDANCE = (
    "\n\nQuestions: when you need the Human's choice or a clarification to continue, ask it with your {tool} tool "
    "instead of ending the run to ask; the chat shows the question and returns the answer to this same run.\n")


def question_guidance(tool: str) -> str:
    """Instructions that send a mid-run question through the provider's question tool (design-main-chat 29.1)."""
    return QUESTION_GUIDANCE.format(tool=tool)


def mode_of(options: dict[str, Any] | None) -> str | None:
    value = (options or {}).get("permissionMode")
    return value if value in MODES else None


def normalize_mode(value: str | None) -> str | None:
    """A mode, a former execution permission value mapped to its nearest mode, or None."""
    if value in MODES:
        return value
    return LEGACY.get(value) if isinstance(value, str) else None


QUESTIONS_UNAVAILABLE = ("Antigravity print mode (agy --print) cannot return an answer to a question during the run, "
                         "so its questions come at the end of the answer and the reply continues with the next message.")


def capability(provider: str, plan_native: bool = True) -> dict[str, Any]:
    """What the provider's chat path supports; hosts disable the rest and show the reason (design 26.3, 29.4)."""
    if provider == "antigravity":
        reason = "Antigravity print mode (agy --print) cannot return a tool approval to the host, so it cannot ask per tool."
        return {"modes": ["acceptEdits", "plan", "auto", "bypassPermissions"], "prompts": False, "alwaysAllow": False,
                "planReview": True, "questions": False,
                "reasons": {"default": reason, "prompts": reason, "alwaysAllow": reason, "planDefault": reason,
                            "questions": QUESTIONS_UNAVAILABLE}}
    return {"modes": list(MODES), "prompts": True, "alwaysAllow": True, "planReview": True, "questions": True,
            "reasons": {} if plan_native or provider != "codex" else
            {"planNative": "This Codex has no native plan collaboration mode; planning runs as a read-only turn."}}


def _bounded(value: Any, limit: int) -> str | None:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def normalize_questions(questions: Any) -> list[dict[str, Any]] | None:
    """A provider's questions as the chat's question card shows them, or None when unusable (design 29.1.1).

    Each is `{id, header?, text, options: [{label, description?}], multiSelect, secret}`; `id` is the provider's own
    identity of the question (Codex `id`, Claude the question text)."""
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        return None
    normalized = []
    for index, question in enumerate(questions):
        if not isinstance(question, dict):
            return None
        text = _bounded(question.get("question") or question.get("text"), 2000)
        if text is None:
            return None
        options = []
        for option in question.get("options") or []:
            label = _bounded(option.get("label"), 300) if isinstance(option, dict) else None
            if label is None:
                return None
            entry = {"label": label}
            description = _bounded(option.get("description"), 1000)
            if description:
                entry["description"] = description
            options.append(entry)
        if len(options) > MAX_OPTIONS:
            return None
        identity = question.get("id") if isinstance(question.get("id"), str) and question.get("id") else str(index + 1)
        item = {"id": identity[:300], "text": text, "options": options, "multiSelect": question.get("multiSelect") is True,
                "secret": question.get("isSecret") is True}
        header = _bounded(question.get("header"), 60)
        if header:
            item["header"] = header
        normalized.append(item)
    return normalized


def normalize_answers(value: Any, questions: list[dict[str, Any]]) -> dict[str, list[str]]:
    """The Human's answers keyed by question id; unknown questions and empty answers are dropped."""
    known = {question["id"] for question in questions if isinstance(question, dict) and isinstance(question.get("id"), str)}
    answers: dict[str, list[str]] = {}
    for key, items in (value.items() if isinstance(value, dict) else ()):
        if key not in known:
            continue
        listed = [items] if isinstance(items, str) else items if isinstance(items, list) else []
        cleaned = [item.strip()[:MAX_ANSWER_CHARACTERS] for item in listed if isinstance(item, str) and item.strip()]
        if cleaned:
            answers[key] = cleaned[:MAX_OPTIONS + 1]
    return answers


def category(tool: str, payload: dict[str, Any] | None = None) -> str:
    name = (tool or "").lower()
    if name in ("write", "edit", "multiedit", "notebookedit", "filechange", "applypatch"):
        return "edit"
    if name in ("bash", "powershell", "commandexecution", "execcommand", "monitor"):
        return "command"
    if name in ("webfetch", "websearch", "network") or (payload or {}).get("network"):
        return "network"
    if name == "exitplanmode":
        return "plan"
    return "tool"


class Broker:
    """One run's approval requests: announce, wait for the Human's decision, remember session rules."""

    def __init__(self, state: dict[str, Any], session: dict[str, Any], provider: str, emit: Callable[[dict], None]):
        self.state, self.session, self.provider, self.emit = state, session, provider, emit
        self.directory = Path(state["statePath"]).parent / DIRECTORY
        self.mode = mode_of(state.get("executionOptions")) or normalize_mode(session.get("permissionMode"))

    # Session rules ---------------------------------------------------------------------------------------------
    def _session_path(self) -> Path:
        return session_file(Path(self.session["projectRoot"]), self.state["agentId"])

    def rules(self) -> list[dict[str, Any]]:
        """The rules 'always allow' recorded for this conversation (cleared with the conversation)."""
        try:
            stored = safe_read_json(self._session_path()).get("permissionRules")
        except (ContractError, OSError, ValueError):
            return []
        if not isinstance(stored, dict) or stored.get("conversationId") != self.state.get("conversationId"):
            return []
        return [rule for rule in stored.get("rules", []) if isinstance(rule, dict)]

    def remember(self, rules: list[dict[str, Any]]) -> None:
        conversation = self.state.get("conversationId")

        def change(value):
            stored = value.get("permissionRules")
            current = stored.get("rules", []) if isinstance(stored, dict) and stored.get("conversationId") == conversation else []
            value["permissionRules"] = {"conversationId": conversation,
                                        "rules": [*current, *(rule for rule in rules if rule not in current)]}
        path = self._session_path()
        try:
            update_json(path, path.parent / ".session-state.lock", change)
        except (ContractError, OSError) as error:
            # The answer still applies to this run; only its reuse in later runs is lost.
            self.emit({"type": "permission.rules.unsaved", "message": str(error)[:300]})

    def matches(self, request: dict[str, Any]) -> bool:
        for rule in self.rules():
            if rule.get("provider") not in (None, self.provider) or rule.get("category") != request.get("category"):
                continue
            if rule.get("category") == "edit" and rule.get("path") in (None, request.get("path")):
                return True
            if rule.get("command") is not None and rule.get("command") == request.get("command"):
                return True
            if rule.get("tool") is not None and rule.get("tool") == request.get("tool") and rule.get("command") is None:
                return True
        return False

    def set_mode(self, mode: str) -> None:
        """Record a mode the conversation switched to (a session rule or a plan approval) and tell the host."""
        if mode not in MODES or mode == self.mode:
            return
        self.mode = mode
        conversation = self.state.get("conversationId")
        path = self._session_path()
        try:
            update_json(path, path.parent / ".session-state.lock",
                        lambda value: value.update({"permissionMode": mode}) if value.get("conversationId") == conversation else None)
        except (ContractError, OSError):
            pass  # The host saves the mode it is told about; the session copy only serves capabilities.
        self.emit({"type": "permission.mode", "mode": mode})

    def cancelled(self) -> bool:
        try:
            return bool(safe_read_json(Path(self.state["statePath"])).get("cancelRequested"))
        except (ContractError, OSError, ValueError):
            return False

    # Requests --------------------------------------------------------------------------------------------------
    def request(self, request: dict[str, Any], *, auto: bool = True) -> dict[str, Any]:
        """Ask the Human; returns {"decision", "message"?, "source"}. A remembered rule answers without asking."""
        kind = "plan" if request.get("category") == "plan" else "question" if request.get("category") == "question" else "tool"
        identifier = "perm-" + uuid.uuid4().hex[:16]
        if kind == "tool" and auto and self.matches(request):
            self.emit({"type": "permission.resolved", "id": identifier, "decision": "allow", "source": "rule"})
            return {"decision": "allow", "source": "rule"}
        capability_value = capability(self.provider)
        choices = list(PLAN_DECISIONS if kind == "plan" else QUESTION_DECISIONS if kind == "question" else TOOL_DECISIONS)
        disabled = {}
        if kind == "tool" and not capability_value["alwaysAllow"]:
            disabled["always"] = capability_value["reasons"].get("alwaysAllow")
        if kind == "plan" and "default" not in capability_value["modes"]:
            disabled["default"] = capability_value["reasons"].get("planDefault")
        record = {"id": identifier, "kind": kind, **{key: value for key, value in request.items() if value is not None},
                  "choices": choices, "disabled": disabled, "agentId": self.state.get("agentId"),
                  "runId": self.state.get("runId"), "provider": self.provider, "requestedAt": now()}
        atomic_write_json(self.directory / f"{identifier}.request.json", record)
        self.emit({"type": "permission.requested", "request": record})
        decision_path = self.directory / f"{identifier}.decision.json"
        polls = 0
        while True:
            try:
                decision = safe_read_json(decision_path)
                break
            except (ContractError, OSError, ValueError):
                polls += 1
                if polls % 5 == 0 and self.cancelled():
                    self.emit({"type": "permission.resolved", "id": identifier, "decision": "cancelled", "source": "cancel"})
                    raise ContractError("cancelled", "The run was cancelled while it waited for a permission decision") from None
                time.sleep(POLL_SECONDS)
        fallback = {"tool": "deny", "plan": "keepPlanning", "question": "decline"}[kind]
        value = decision.get("decision") if decision.get("decision") in choices and decision.get("decision") not in disabled else fallback
        result = {"decision": value, "source": "user"}
        if isinstance(decision.get("message"), str) and decision["message"].strip():
            result["message"] = decision["message"].strip()
        if kind == "question":
            result["answers"] = normalize_answers(decision.get("answers"), request.get("questions") or []) if value == "answer" else {}
        self.emit({"type": "permission.resolved", "id": identifier, "decision": value, "source": "user",
                   **({"message": result["message"]} if "message" in result else {}),
                   **({"answers": result["answers"]} if result.get("answers") else {})})
        return result

    def question(self, questions: Any, tool: str) -> dict[str, Any] | None:
        """Ask the Human a provider's questions; {"decision": "answer"|"decline", "answers": {id: [...]}} or None when
        the questions are unusable (the caller then answers the provider without them)."""
        normalized = normalize_questions(questions)
        if normalized is None:
            return None
        title = normalized[0].get("header") or normalized[0]["text"][:80]
        return self.request({"category": "question", "tool": tool, "title": title, "questions": normalized}, auto=False)


def respond(project_root: Path, agent_id: str, run_id: str, request_id: str, decision: str, message: str | None,
            run_directory: Path, run_active: bool, answers: Any = None) -> dict[str, Any]:
    """Record the Human's decision for one open request of an active run (exec.py permission)."""
    if not isinstance(request_id, str) or not request_id.startswith("perm-") or "/" in request_id or ".." in request_id:
        raise ContractError("permission_request_invalid", "request id is invalid")
    directory = run_directory / DIRECTORY
    try:
        request = safe_read_json(directory / f"{request_id}.request.json")
    except (ContractError, OSError, ValueError) as error:
        raise ContractError("permission_request_missing", "no such permission request in this run") from error
    if (directory / f"{request_id}.decision.json").exists() or not run_active:
        raise ContractError("permission_request_closed", "this permission request was already answered or its run ended")
    if decision not in request.get("choices", []) or decision in (request.get("disabled") or {}):
        raise ContractError("permission_decision_invalid", f"decision {decision!r} is not offered for this request")
    value = {"decision": decision, "decidedAt": now(), "agentId": agent_id, "runId": run_id}
    if message:
        value["message"] = message[:8000]
    if request.get("kind") == "question" and decision == "answer":
        value["answers"] = normalize_answers(answers, request.get("questions") or [])
    atomic_write_json(directory / f"{request_id}.decision.json", value)
    return {"kind": "permission", "status": "recorded", "agentId": agent_id, "runId": run_id, "requestId": request_id,
            "decision": decision}


def pending(run_directory: Path) -> list[dict[str, Any]]:
    """Open requests of one run, oldest first."""
    directory = run_directory / DIRECTORY
    if not directory.is_dir():
        return []
    items = []
    for path in sorted(directory.glob("perm-*.request.json")):
        if (directory / path.name.replace(".request.json", ".decision.json")).exists():
            continue
        try:
            items.append(safe_read_json(path))
        except (ContractError, OSError, ValueError):
            continue
    return sorted(items, key=lambda item: str(item.get("requestedAt", "")))


def plan_feedback(message: str | None) -> str:
    return KEEP_PLANNING + (": " + message if message else " and present it again.")


def describe_json(value: Any, limit: int = 4000) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    return text[:limit]
