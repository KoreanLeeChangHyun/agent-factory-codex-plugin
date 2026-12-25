"""What may be done with an agent's runs now, and the run-lifecycle values a screen shows (unit P9: K1, K3, K14).

The judgement lived in the extension host's memory (`busy`, `currentRunId`, `pendingDecisionRunId`,
`goalControlPending`) and in the webview (`canAnswerInterview`). It is computed here from the run records instead, by
the functions the commands themselves check:

- `cancel_verdict` → `exec.py cancel` (`commands.stop_run`)
- `goal_verdict` → `exec.py goal` (`commands.command_goal`)
- `execution.intents.question_reason` → an intent answer (`exec.py send --intent-answer`)

A decision is answered in one of two places. A dispatched child run's decision belongs to the task loop that holds it
(`loop.py answer`); every other run's decision is answered by the next message of the same conversation, so a later run
or a new conversation closes it. Messages waiting in a queue never close or block a decision: the answer goes first
(K1; the queue ledger that holds them behind it is unit P10).

A one-click approval approves only what the response says. A response that names irreversible operations
(`git reset --hard`, a forced push, discarding uncommitted work, ...) is never approvable by one click
(`decision_irreversible`, unit P10 from E2): the Human names the operations in a reply. The operations found are listed
on the decision as `irreversible`.

Functions here read nothing; `Agent` carries the records they judge. `load` reads them for one agent.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from contracts import actions as contract
from contracts import status as run_status
from execution import intents
from storage.errors import ContractError
from storage.files import safe_read_json

# Goal controls that only read; a pending one never blocks another control.
GOAL_READS = ("get", "refresh")


@dataclass
class Agent:
    """One agent's records as the verdicts read them. `states` are its run states oldest first."""
    session: Mapping[str, Any] | None
    states: list[Mapping[str, Any]]
    loops: list[Mapping[str, Any]] = field(default_factory=list)
    intent: Mapping[str, Any] | None = None
    # runId → the response text (`result.md`) of each run waiting for a decision.
    responses: Mapping[str, str] = field(default_factory=dict)

    @property
    def conversation(self) -> Any:
        return (self.session or {}).get("conversationId")

    def later(self, state: Mapping[str, Any]) -> bool:
        """Whether a run of this agent was accepted after `state`."""
        newest = str(self.states[-1].get("runId") or "") if self.states else ""
        return newest > str(state.get("runId") or "")

    def active(self) -> list[Mapping[str, Any]]:
        return [state for state in self.states if state.get("status") in run_status.RUN_ACTIVE]


def ordered(states: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Run states oldest first: run ids begin with their acceptance time."""
    return sorted(states, key=lambda state: str(state.get("runId") or ""))


def needs_loops(states: Iterable[Mapping[str, Any]]) -> bool:
    """Loops are read only when a dispatched run waits for a decision."""
    return any(state.get("status") == run_status.DECISION and state.get("role") in run_status.CHILD_ROLES
               for state in states)


def live_loops(agents_root: Path) -> list[dict[str, Any]]:
    """Every loop of the project that has not ended."""
    loops = []
    for path in sorted(Path(agents_root).glob("*/loops/*/state.json")):
        try:
            loop = safe_read_json(path)
        except (ContractError, OSError, ValueError):
            continue
        if loop.get("status") not in run_status.ENDED:
            loops.append(loop)
    return loops


def read_intent(directory: Path, session: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Main's request understanding (`intent.json`), when it exists and is well formed."""
    if not session or session.get("role") != "main":
        return None
    path = directory / "intent.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        value = safe_read_json(path)
    except (ContractError, OSError, ValueError):
        return None
    return value if isinstance(value.get("requests"), dict) else None


def load(agents_root: Path, agent_id: str, states: Iterable[Mapping[str, Any]] | None = None) -> Agent:
    """Read one agent's session, runs, intent and (only when a child decision waits) the live loops."""
    directory = Path(agents_root) / agent_id
    try:
        session = safe_read_json(directory / "session.json")
    except (ContractError, OSError, ValueError):
        session = None
    if states is None:
        states = []
        runs = directory / "runs"
        for item in sorted(runs.iterdir()) if runs.is_dir() and not runs.is_symlink() else []:
            try:
                states.append(safe_read_json(item / "state.json"))
            except (ContractError, OSError, ValueError):
                continue
    states = ordered(states)
    loops = live_loops(agents_root) if needs_loops(states) else []
    return Agent(session, states, loops, read_intent(directory, session), read_responses(directory, states))


def read_responses(directory: Path, states: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """The response text of each run waiting for a decision; a missing or unreadable one is left out."""
    responses = {}
    for state in states:
        run_id = str(state.get("runId") or "")
        if state.get("status") != run_status.DECISION or not run_id or "/" in run_id or run_id.startswith("."):
            continue
        path = directory / "runs" / run_id / "result.md"
        if path.is_file() and not path.is_symlink():
            try:
                responses[run_id] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return responses


# Irreversible operations (moved from the extension's modules/decisions/approval.ts, which E11 removes)

MAX_OPERATION_LENGTH = 160
MAX_OPERATIONS = 5
# Command shapes, not bare command names: `git checkout <branch>` or a staged-only restore are recoverable.
COMMANDS = (
    (re.compile(r"\bgit\s+checkout\b[^\n`;|&]*?\s(?:--|\.)(?=[\s`;|&]|$)[^\n`]*", re.ASCII), None),
    (re.compile(r"\bgit\s+restore\b[^\n`]*", re.ASCII),
     lambda match: not re.search(r"\s--staged\b", match, re.ASCII) or re.search(r"\s(?:--worktree|-W)\b", match, re.ASCII)),
    (re.compile(r"\bgit\s+reset\b[^\n`]*?\s--hard\b[^\n`]*", re.ASCII), None),
    (re.compile(r"\bgit\s+clean\b[^\n`]*", re.ASCII),
     lambda match: re.search(r"\s(?:-(?=[a-zA-Z]*f)[a-zA-Z]+|--force)(?=[\s`]|$)", match, re.ASCII)),
    (re.compile(r"\bgit\s+push\b[^\n`]*?(?:\s--force(?:-with-lease)?\b|\s-[a-zA-Z]*f(?=[\s`]|$)|\s\+\S)[^\n`]*", re.ASCII), None),
    (re.compile(r"\bgit\s+stash\s+(?:drop|clear)\b[^\n`]*", re.ASCII), None),
    (re.compile(r"\bgit\s+branch\b[^\n`]*?\s(?:-D|--delete\s+--force|--force\s+--delete)\b[^\n`]*", re.ASCII), None),
    (re.compile(r"\brm\s+[^\n`]*", re.ASCII),
     lambda match: re.search(r"\s(?:-(?=[a-zA-Z]*[rRf])[a-zA-Z]+|--recursive|--force)(?=[\s`]|$)", match, re.ASCII)),
)
# Prose that discards uncommitted work without naming a command.
UNCOMMITTED = re.compile(r"커밋(?:되지|하지)\s*않은|미커밋|uncommitted|unstaged|작업\s*트리|working[- ]tree|로컬\s*변경|local changes",
                         re.IGNORECASE | re.ASCII)
DISCARD = re.compile(r"삭제|폐기|버리|버림|되돌|원복|덮어|초기화|지우|지움|제거|리셋|날리|날림|discard|delete|revert|overwrite|"
                     r"throw away|wipe|roll ?back|\bremov|\berase|\breset\b|\bdrop\b|\bscrap\b|\bnuke\b", re.IGNORECASE | re.ASCII)
NEGATION = re.compile(r"지\s*않|지\s*말|하지\s*마|금지|보존|유지|그대로\s*두|남겨\s*두|\bnot\b|\bnever\b|n't\b|\bwithout\b|"
                      r"\bpreserv|\bkeep\b|\buntouched\b|\bintact\b|\bretain", re.IGNORECASE | re.ASCII)
FENCE = re.compile(r"```[\s\S]*?(?:```|$)")
BULLET = re.compile(r"^\s*(?:>\s*)*(?:#{1,6}\s+|[-+*]\s+|\d+[.)]\s+)?")


def truncate(value: str, limit: int) -> str:
    return value[:limit - 1].rstrip() + "…" if len(value) > limit else value


def irreversible_operations(text: str) -> list[str]:
    """Irreversible operations a response names, quoted (at most five)."""
    found: list[str] = []

    def add(value: str) -> None:
        operation = truncate(re.sub(r"\s+", " ", value).strip(), MAX_OPERATION_LENGTH)
        if operation and operation not in found and len(found) < MAX_OPERATIONS:
            found.append(operation)

    for pattern, accept in COMMANDS:
        for match in pattern.finditer(text):
            if accept is None or accept(match.group(0)):
                add(match.group(0))
    for sentence in re.split(r"(?<=[.?!。？])\s+|\r?\n", FENCE.sub("\n", text)):
        if not UNCOMMITTED.search(sentence):
            continue
        remainder = UNCOMMITTED.sub(" ", sentence)
        if DISCARD.search(remainder) and not NEGATION.search(remainder):
            add(BULLET.sub("", sentence, count=1))
    return found


# Decisions


def holder(state: Mapping[str, Any], loops: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The live loop that holds a dispatched run, if any."""
    return next((loop for loop in loops if run_status.loop_holds(loop, state)), None)


def superseded(state: Mapping[str, Any], agent: Agent) -> bool:
    """A conversation decision (not a dispatched child's) that a later run or a new conversation answered."""
    if state.get("role") in run_status.CHILD_ROLES:
        return False
    moved = "conversationId" in state and agent.conversation is not None and state["conversationId"] != agent.conversation
    return moved or agent.later(state)


def decision_open(state: Mapping[str, Any], agent: Agent) -> bool:
    """A run waiting for a decision that someone can still answer."""
    if state.get("status") != run_status.DECISION:
        return False
    if state.get("role") in run_status.CHILD_ROLES:
        return holder(state, agent.loops) is not None
    return not superseded(state, agent)


def decision_verdicts(state: Mapping[str, Any], agent: Agent) -> dict[str, Any]:
    """`canAnswer`, `canApprove` and `canCancel` of a run waiting for a decision.

    A conversation decision is answered by the next message (`via: send`) and can be cancelled whether or not another
    run is active (K3). A held child decision is answered through its loop (`via: loop`) while the loop waits for exactly
    this run, and stays protected from cancel; a released one can only be cancelled (P0, decision_released).
    """
    if state.get("status") != run_status.DECISION:
        closed = contract.block("decision_not_open")
        return {"canAnswer": closed, "canApprove": closed, "canCancel": cancel_verdict(state, agent)}
    if state.get("role") in run_status.CHILD_ROLES:
        loop = holder(state, agent.loops)
        if loop is None:
            answer = contract.block("decision_stale")
        elif run_status.loop_awaits(loop, state.get("runId")):
            answer = {"allowed": True, "via": "loop"}
        else:
            answer = contract.block("decision_stale")
    elif superseded(state, agent):
        answer = contract.block("decision_answered")
    else:
        answer = {"allowed": True, "via": "send"}
    approve = answer
    if answer["allowed"] and state.get("decisionKind") != "approval":
        approve = contract.block("decision_not_approval")
    elif answer["allowed"] and irreversible_operations(agent.responses.get(str(state.get("runId")), "")):
        approve = contract.block("decision_irreversible")
    return {"canAnswer": answer, "canApprove": approve, "canCancel": cancel_verdict(state, agent)}


# Runs


def cancel_verdict(state: Mapping[str, Any], agent: Agent) -> dict[str, Any]:
    """Whether `exec.py cancel` may stop this run now; `commands.stop_run` checks it under the state lock.

    A run whose worker may still be working is cancelled (`cancelling`). A decision run ends at once as `cancelled`
    when nothing else will answer it: a conversation decision that is still open (K3, P9), or a dispatched child's that
    no live loop holds (P0). Every other ended run is refused as `run_terminal`.
    """
    status = state.get("status")
    if status == run_status.DECISION:
        if state.get("role") in run_status.CHILD_ROLES:
            return contract.allow() if run_status.decision_released(state, agent.loops) else contract.block("run_terminal")
        return contract.block("run_terminal") if superseded(state, agent) else contract.allow()
    if status in run_status.RUN_TERMINAL:
        return contract.block("run_terminal")
    return contract.allow()


def ends_at_once(state: Mapping[str, Any]) -> bool:
    """A permitted cancel of a decision run ends it without stopping any process."""
    return state.get("status") == run_status.DECISION


def run_actions(state: Mapping[str, Any], agent: Agent) -> dict[str, Any]:
    if state.get("status") == run_status.DECISION:
        return decision_verdicts(state, agent)
    return {"canCancel": cancel_verdict(state, agent)}


# Goal


def goal_wait(agent: Agent) -> dict[str, Any] | None:
    """A Goal control accepted for a running turn and not applied yet (`goalControl` on an active run).

    The turn applies a pause, clear or other control and then ends, so the wait ends with the run. A refresh (`get`) is
    applied without ending the turn and is never a wait.
    """
    for state in reversed(agent.active()):
        control = state.get("goalControl")
        if isinstance(control, Mapping) and control.get("action") not in ("get", None):
            return {"runId": state.get("runId"), "action": control.get("action"), "controlId": control.get("id")}
    return None


def goal_verdict(agent: Agent) -> dict[str, Any]:
    """Whether a Goal control (pause, cancel, clear, disable, resume, reopen) may be sent now."""
    if (agent.session or {}).get("role") != "main":
        return contract.block("goal_role_invalid")
    if len(agent.active()) > 1:
        return contract.block("session_busy")
    if goal_wait(agent):
        return contract.block("goal_control_pending")
    return contract.allow()


# Intent questions


def open_questions(agent: Agent) -> list[dict[str, Any]]:
    """Unanswered questions of the current conversation's open requests, with `canAnswer`."""
    questions = []
    requests = (agent.intent or {}).get("requests") or {}
    for request_id, record in sorted(requests.items()):
        if not isinstance(record, Mapping) or record.get("closed") or record.get("conversationId") != agent.conversation:
            continue
        for question_id, question in sorted((record.get("questions") or {}).items()):
            if not isinstance(question, Mapping) or question.get("answer"):
                continue
            link = (question.get("question") or {}).get("intent") or {}
            reason = intents.question_reason(record, question, agent.conversation)
            questions.append({"requestId": request_id, "questionId": question_id, "itemId": question.get("itemId"),
                              "runId": question.get("runId"), "intent": link,
                              "actions": {"canAnswer": contract.verdict(reason[0] if reason else None)}})
    return questions


# The agent


def decision_entry(state: Mapping[str, Any], agent: Agent) -> dict[str, Any]:
    loop = holder(state, agent.loops) if state.get("role") in run_status.CHILD_ROLES else None
    value = {"runId": state.get("runId"), "role": state.get("role"), "decisionKind": state.get("decisionKind"),
             "decisionScope": state.get("decisionScope"), "details": state.get("decisionDetails"),
             "heldBy": loop.get("loopId") if loop else None, "actions": decision_verdicts(state, agent)}
    operations = irreversible_operations(agent.responses.get(str(state.get("runId")), ""))
    if operations:
        value["irreversible"] = operations
    return value


def lifecycle(agent: Agent) -> dict[str, Any]:
    """The run-lifecycle values a screen used to keep in host memory (K14), and the agent's allowed actions."""
    active = agent.active()
    latest = active[-1] if active else None
    decisions = [state for state in agent.states if decision_open(state, agent)]
    return {
        "activeRun": {key: latest.get(key) for key in ("runId", "status", "role", "acceptedAt", "startedAt", "goalAction")
                      if key in latest} if latest else None,
        "activeRunCount": len(active),
        "openDecision": decision_entry(decisions[-1], agent) if decisions else None,
        "goalWait": goal_wait(agent),
        "questions": open_questions(agent),
        "actions": {"canGoal": goal_verdict(agent)},
    }
