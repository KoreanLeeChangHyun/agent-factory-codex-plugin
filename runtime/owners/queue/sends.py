"""The queue ledger: every chat input waits here until a run takes it (refactoring unit P10: K1, K2, K5, K11, K31, O3).

The rules lived in the extension host's memory (`PrimaryQueue`, `batchBoundary`, `takeQueuedSend`, the start-failure
judgement and the request ledger). They are kept here, in the project's queue SQLite file (`contracts.former_conductor.LEDGER_FILE`,
the name older records use), so every window and the CLI read one record: one row per input, addressed to the owner or
helper whose run will carry it.

An input's life:

- `queued`: accepted (`enqueue`, idempotent by its `dispatchId`). It may be held (`hold`): behind a running run, a
  dispatch on its way, a Goal control being applied, or an open decision of the conversation.
- `dispatching`: `take` froze it into one batch with the inputs that may share a run (`boundary`), under one
  `dispatch-queue-…` id. The caller sends the batch with `exec.py send --dispatch-id <that id>`; a repeated `take`
  offers the same batch again, and the send's own `dispatchId` deduplication makes that retry safe. The first repeat
  is offered at once (a reopened window); each later one waits longer than the last (`retry_wait`), and after
  `RETRY_LIMIT` offers the batch fails as `retry_exhausted`, so a send
  that keeps failing without a recorded refusal cannot be repeated without end and the inputs behind it go on
  (defect #5: 2026-12-02 a refused report was sent 344 times in four minutes).
- `started`: a run state carries the batch's dispatch id. This is read from the run records, never trusted from the
  caller.
- `failed`: the send was refused before any run took it (`start_failed`, recorded by `exec.py send` itself or by a
  caller that failed earlier). A refusal that only means "not now" (`RETAINED`) puts the batch back in the queue.
- `withdrawn`: the Human withdrew a waiting input, or dismissed a failed one (`withdraw`).

A decision holds the queue (K1): inputs that were waiting when a conversation's run ended in a decision wait for its
answer; the first input accepted after the decision is that answer and goes first, alone. An explicit answer with the
waiting inputs (`take(answer=True)`) sends them together instead. A decision asked by a background report (a batch of
engine deliveries only) does not hold the Human's inputs: they answer it.

Readers (`view`, `requests`) open the file read-only and never create it.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from contracts import actions as contract, former_conductor
from contracts import status as run_status
from runs import actions as run_actions
from storage import paths as runtime_paths
from storage import screen_changes
from storage.errors import ContractError
from storage.files import AGENT_ID

# The ledger file keeps its earlier name, so existing ledgers keep their inputs.
FILE_NAME = former_conductor.LEDGER_FILE
DISPATCH_PREFIX = "dispatch-queue-"
STATUSES = ("queued", "dispatching", "started", "failed", "withdrawn")
# Inputs a screen lists: still waiting, or failed and not dismissed.
LISTED = ("queued", "dispatching", "failed")
# A send refused for one of these reasons did not fail: the batch waits for the next take.
RETAINED = frozenset({"session_busy"})
# Why waiting inputs are not taken now.
HOLDS = ("run_active", "dispatch_pending", "goal_control_pending", "decision_pending", "retry_wait")
# A dispatching batch is offered at most this many times; offer 2 is immediate, the wait before offer n+1 (n ≥ 2) is
# BASE·2^(n-2), at most MAX.
RETRY_LIMIT = 5
RETRY_BASE_SECONDS = 2.0
RETRY_MAX_SECONDS = 60.0
RETRY_EXHAUSTED = "retry_exhausted"
# A routed input that has not started within this time, or active work without progress for this long, is stalled
# (the extension's request ledger, NOT_STARTED_STALL_MS and ACTIVE_STALL_MS).
NOT_STARTED_STALL_SECONDS = 2 * 60
ACTIVE_STALL_SECONDS = 30 * 60
# Execution options that must be equal for inputs to share one run (the extension's batchBoundary).
SAME = ("documentContext", "agentPermissions", "agentModels", "model", "reasoningEffort")
SAME_FLAGS = ("fast", "inspectionOnly", "workIsolation", "goalMode")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sends(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, agent_id TEXT NOT NULL,
  message_id TEXT, text TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL, batch_id TEXT, run_id TEXT,
  code TEXT, detail TEXT, accepted_at REAL NOT NULL, updated_at REAL NOT NULL, revision INTEGER NOT NULL,
  offers INTEGER NOT NULL DEFAULT 0, retry_at REAL);
CREATE INDEX IF NOT EXISTS sends_agent ON sends(agent_id, status, seq);
CREATE INDEX IF NOT EXISTS sends_batch ON sends(batch_id);
"""
# Columns later than the first ledger file; added in place when a writer opens an older file. `promoted_at` is the
# Human's "send now" (`promote`): a promoted input waits ahead of the others, the latest promotion first.
ADDED_COLUMNS = (("offers", "INTEGER NOT NULL DEFAULT 0"), ("retry_at", "REAL"), ("promoted_at", "REAL"))
# The order inputs wait and leave in, by whether the file has `promoted_at`; a reader of a file no writer has opened since
# then keeps arrival order.
ORDERS = {True: "promoted_at DESC, seq", False: "seq"}
BATCH_QUERIES = {True: "SELECT * FROM sends WHERE batch_id=? ORDER BY promoted_at DESC, seq",
                 False: "SELECT * FROM sends WHERE batch_id=? ORDER BY seq"}


def retry_delay(offers: int) -> float:
    """Seconds a batch offered `offers` times waits before it is offered again (none after its first offer)."""
    return 0.0 if offers < 2 else min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (offers - 2))


def database_path(project_root, *, runtime_home=None, project_id=None) -> Path:
    """The project's queue file. It keeps its earlier name, so existing ledgers stay in use."""
    binding = runtime_paths.resolve(project_root, home=runtime_home, project_id=project_id)
    runtime_paths.require_ready(binding)
    if not binding["registered"]:
        raise ContractError("project_uninitialized", "Initialize the managed project first")
    return Path(binding["runtimeRoot"]) / FILE_NAME


# Batches


def execution(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """An input's execution options, from its public shape or from its ledger row."""
    value = item.get("execution") if "payload" not in item else json.loads(item["payload"]).get("execution")
    return value if isinstance(value, Mapping) else {}


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def boundary(items: list[Mapping[str, Any]]) -> int:
    """The index of the first input that cannot share one run with the first, or -1 when all can.

    Each input keeps its action and the settings captured when it was sent; only inputs with the same action and
    settings leave together, and an intent answer always leaves alone.
    """
    if not items:
        return -1
    first = execution(items[0])
    for index, item in enumerate(items):
        value = execution(item)
        if index and (value.get("intentAnswer") or first.get("intentAnswer")):
            return index
        if (value.get("businessMode") == "maestro") != (first.get("businessMode") == "maestro") \
                or (value.get("taskMode") or "direct") != (first.get("taskMode") or "direct") \
                or value.get("deliveryId") != first.get("deliveryId") \
                or any(canonical(value.get(key)) != canonical(first.get(key)) for key in SAME) \
                or any(bool(value.get(key)) != bool(first.get(key)) for key in SAME_FLAGS) \
                or (value.get("goalMode") is True and value.get("goalObjective") != first.get("goalObjective")):
            return index
    return -1


def together(items: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The inputs, in order, that leave with the first one."""
    end = boundary(items)
    return list(items if end < 0 else items[:end])


# Holds


def seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def decision_state(agent: run_actions.Agent) -> Mapping[str, Any] | None:
    """The open conversation decision the agent's next message answers (`canAnswer.via == send`), if any."""
    lifecycle = run_actions.lifecycle(agent)
    decision = lifecycle.get("openDecision")
    if not decision or (decision["actions"].get("canAnswer") or {}).get("via") != "send":
        return None
    return next((state for state in agent.states if state.get("runId") == decision["runId"]), None)


def hold(agent: run_actions.Agent, rows: list[dict[str, Any]], batch_rows: Callable[[str], list[Mapping[str, Any]]],
         *, answer: bool = False, now: float | None = None) -> tuple[str | None, list[dict[str, Any]]]:
    """Why the agent's queued inputs wait, and the batch that may leave now (empty while held).

    `rows` are the agent's `queued` and `dispatching` rows, oldest first; `batch_rows` reads every row of one batch. A
    batch already dispatching is offered again until a run takes it or its send fails, once its retry wait has passed.
    """
    dispatching = [row for row in rows if row["status"] == "dispatching"]
    if dispatching:
        batch = [row for row in dispatching if row["batch_id"] == dispatching[0]["batch_id"]]
        retry_at = batch[0].get("retry_at")
        if retry_at is not None and (time.time() if now is None else now) < retry_at:
            return "retry_wait", []
        return None, batch
    queued = [row for row in rows if row["status"] == "queued"]
    if not queued:
        return None, []
    if agent.active():
        return "run_active", []
    if run_actions.goal_wait(agent):
        return "goal_control_pending", []
    decision = decision_state(agent)
    if decision is not None and not answer and not background(decision, batch_rows):
        asked = seconds(decision.get("finishedAt")) or seconds(decision.get("updatedAt")) or 0.0
        answers = [row for row in queued if row["accepted_at"] > asked]
        if not answers:
            return "decision_pending", []
        return None, [answers[0]]
    return None, together(queued)


def background(decision: Mapping[str, Any], batch_rows: Callable[[str], list[Mapping[str, Any]]]) -> bool:
    """Whether the decision was asked by a batch of engine deliveries only (a background report's question)."""
    batch = str(decision.get("dispatchId") or "")
    carried = batch_rows(batch) if batch.startswith(DISPATCH_PREFIX) else []
    return bool(carried) and all(execution(row).get("deliveryId") for row in carried)


# Records


def entry(row: Mapping[str, Any]) -> dict[str, Any]:
    """The public shape of one input."""
    payload = json.loads(row["payload"])
    value = {"id": row["id"], "agentId": row["agent_id"], "messageId": row["message_id"], "text": row["text"],
             "attachments": payload.get("attachments") or [], "execution": payload.get("execution") or {},
             "status": row["status"], "dispatchId": row["batch_id"], "runId": row["run_id"],
             "acceptedAt": row["accepted_at"], "updatedAt": row["updated_at"], "revision": row["revision"]}
    if row["code"]:
        value["error"] = {"code": row["code"], "message": row["detail"] or ""}
    return value


def withdraw_verdict(row: Mapping[str, Any]) -> dict[str, Any]:
    """Whether the input can still be withdrawn: only before a batch took it, or after its start failed."""
    if row["status"] in ("queued", "failed"):
        return contract.allow()
    if row["status"] == "dispatching":
        return contract.block("queue_item_dispatching")
    if row["status"] == "started":
        return contract.block("queue_item_started")
    return contract.block("queue_item_withdrawn")


def started_runs(states: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """dispatch id → run id of the agent's queue batches that a run took."""
    return {str(state["dispatchId"]): str(state.get("runId")) for state in states
            if str(state.get("dispatchId") or "").startswith(DISPATCH_PREFIX)}


def reconciled(rows: list[dict[str, Any]], states: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rows with dispatching batches that a run took shown as `started` (readers do not write)."""
    runs = started_runs(states)
    return [{**row, "status": "started", "run_id": runs[row["batch_id"]]}
            if row["status"] == "dispatching" and row["batch_id"] in runs else row for row in rows]


class Ledger:
    """The `sends` table of one project's queue file."""

    def __init__(self, path, *, clock=time.time, read_only: bool = False):
        self.path = Path(path)
        self.clock = clock
        self.read_only = read_only
        self._connection: sqlite3.Connection | None = None
        self.promotable = True

    @classmethod
    def for_project(cls, project_root, *, runtime_home=None, project_id=None, clock=time.time) -> "Ledger":
        return cls(database_path(project_root, runtime_home=runtime_home, project_id=project_id), clock=clock)

    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            if self.read_only:
                connection = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None, timeout=60)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(str(self.path), isolation_level=None, timeout=60)
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA busy_timeout=60000")
                connection.executescript(SCHEMA)
                present = {row[1] for row in connection.execute("PRAGMA table_info(sends)")}
                for name, kind in ADDED_COLUMNS:
                    if name not in present:
                        connection.execute(f"ALTER TABLE sends ADD COLUMN {name} {kind}")
            if "promoted_at" not in {row[1] for row in connection.execute("PRAGMA table_info(sends)")}:
                self.promotable = False
            connection.row_factory = sqlite3.Row
            self._connection = connection
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @contextlib.contextmanager
    def tx(self):
        c = self.connection()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def revision(self, c) -> int:
        row = c.execute("SELECT COALESCE(MAX(seq), 0) AS seq, COALESCE(SUM(revision), 0) AS revisions FROM sends").fetchone()
        return int(row["seq"]) + int(row["revisions"])

    def rows(self, c, agent_id: str, statuses: Iterable[str]) -> list[dict[str, Any]]:
        statuses = tuple(statuses)
        marks = ",".join("?" for _ in statuses)
        return [dict(row) for row in c.execute(
            f"SELECT * FROM sends WHERE agent_id=? AND status IN ({marks}) ORDER BY {ORDERS[self.promotable]}", (agent_id, *statuses))]

    def batch_rows(self, c) -> Callable[[str], list[Mapping[str, Any]]]:
        return lambda batch: [dict(row) for row in c.execute(BATCH_QUERIES[self.promotable], (batch,))]

    def touch(self, c, ids: Iterable[str], **fields: Any) -> None:
        names = ", ".join(f"{name}=?" for name in fields)
        for item_id in ids:
            c.execute(f"UPDATE sends SET {names}, updated_at=?, revision=revision+1 WHERE id=?",
                      (*fields.values(), self.clock(), item_id))

    def reconcile(self, c, agent_id: str, states: Iterable[Mapping[str, Any]]) -> None:
        for batch, run_id in started_runs(states).items():
            c.execute("UPDATE sends SET status='started', run_id=?, updated_at=?, revision=revision+1 "
                      "WHERE agent_id=? AND batch_id=? AND status='dispatching'", (run_id, self.clock(), agent_id, batch))

    # -- commands ---------------------------------------------------------------
    def enqueue(self, agent_id: str, item: Mapping[str, Any]) -> dict[str, Any]:
        """Accept one input for the agent. The same `dispatchId` with the same content returns the first record."""
        require_agent(agent_id)
        dispatch_id = item.get("dispatchId")
        if not isinstance(dispatch_id, str) or not AGENT_ID.fullmatch(dispatch_id.removeprefix("dispatch-") or "-"):
            raise ContractError("invalid_dispatch_id", "an input needs a dispatchId of letters, digits, '.', '_' or '-'")
        if dispatch_id.startswith(DISPATCH_PREFIX):
            raise ContractError("invalid_dispatch_id", "dispatch-queue- ids name batches, not inputs")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ContractError("request_invalid", "an input needs its text")
        attachments = item.get("attachments") or []
        options = item.get("execution") or {}
        if not isinstance(attachments, list) or not isinstance(options, Mapping):
            raise ContractError("request_invalid", "attachments must be a list and execution an object")
        message_id = item.get("messageId")
        payload = canonical({"attachments": attachments, "execution": dict(options)})
        with self.tx() as c:
            found = c.execute("SELECT * FROM sends WHERE id=?", (dispatch_id,)).fetchone()
            if found:
                if (found["agent_id"], found["text"], found["payload"], found["message_id"]) != (agent_id, text, payload, message_id):
                    raise ContractError("dispatch_id_collision", "the dispatch id was accepted with different content")
                return {**entry(found), "deduplicated": True}
            now = self.clock()
            c.execute("INSERT INTO sends(id, agent_id, message_id, text, payload, status, accepted_at, updated_at, revision) "
                      "VALUES(?, ?, ?, ?, ?, 'queued', ?, ?, 1)", (dispatch_id, agent_id, message_id, text, payload, now, now))
            row = c.execute("SELECT * FROM sends WHERE id=?", (dispatch_id,)).fetchone()
        self.changed(agent_id)
        return {**entry(row), "deduplicated": False}

    def withdraw(self, agent_id: str, item_id: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        """Withdraw a waiting input, or dismiss a failed one (O3). Recorded, never deleted."""
        require_agent(agent_id)
        with self.tx() as c:
            row = c.execute("SELECT * FROM sends WHERE agent_id=? AND (id=? OR message_id=?) "
                            "ORDER BY status IN ('queued', 'failed') DESC, seq DESC LIMIT 1",
                            (agent_id, item_id, item_id)).fetchone()
            if row is None:
                raise ContractError("queue_item_missing", "no input with this id waits for the agent")
            if expected_revision is not None and row["revision"] != expected_revision:
                raise ContractError("queue_item_changed", "the input changed since the screen showed it")
            contract.require(withdraw_verdict(row))
            self.touch(c, [row["id"]], status="withdrawn")
            row = c.execute("SELECT * FROM sends WHERE id=?", (row["id"],)).fetchone()
        self.changed(agent_id)
        return entry(row)

    def promote(self, agent_id: str, item_id: str) -> dict[str, Any]:
        """Put a waiting input ahead of the agent's other waiting inputs (the Human's "send now"): it leaves with the next
        batch, first in it. Only a queued input moves; one a batch took is refused as a withdrawal would be."""
        require_agent(agent_id)
        with self.tx() as c:
            row = c.execute("SELECT * FROM sends WHERE agent_id=? AND (id=? OR message_id=?) "
                            "ORDER BY status='queued' DESC, seq DESC LIMIT 1", (agent_id, item_id, item_id)).fetchone()
            if row is None:
                raise ContractError("queue_item_missing", "no input with this id waits for the agent")
            if row["status"] == "failed":
                raise ContractError("queue_item_failed", "the input's start failed; it is sent again by an explicit retry")
            if row["status"] != "queued":
                contract.require(withdraw_verdict(row))
            self.touch(c, [row["id"]], promoted_at=self.clock())
            row = c.execute("SELECT * FROM sends WHERE id=?", (row["id"],)).fetchone()
        self.changed(agent_id)
        return entry(row)

    def take(self, agent_id: str, agent: run_actions.Agent, *, answer: bool = False) -> dict[str, Any]:
        """Freeze the batch that may leave now under one dispatch id, or say why the inputs wait."""
        require_agent(agent_id)
        exhausted = False
        with self.tx() as c:
            self.reconcile(c, agent_id, agent.states)
            now = self.clock()
            while True:
                rows = self.rows(c, agent_id, ("queued", "dispatching"))
                reason, batch = hold(agent, rows, self.batch_rows(c), answer=answer, now=now)
                recovered = bool(batch) and batch[0]["status"] == "dispatching"
                offers = int(batch[0].get("offers") or 0) + 1 if recovered else 1
                if not recovered or offers <= RETRY_LIMIT:
                    break
                # Offered RETRY_LIMIT times and never taken by a run nor refused on record: it fails, the rest goes on.
                self.touch(c, [row["id"] for row in batch], status="failed", code=RETRY_EXHAUSTED,
                           detail=f"the send did not reach a run after {RETRY_LIMIT} tries")
                exhausted = True
            dispatch_id = batch[0]["batch_id"] if recovered else (f"{DISPATCH_PREFIX}{uuid.uuid4().hex}" if batch else None)
            if batch and not recovered:
                self.touch(c, [row["id"] for row in batch], status="dispatching", batch_id=dispatch_id,
                           offers=offers, retry_at=None)
            elif batch:
                self.touch(c, [row["id"] for row in batch], offers=offers, retry_at=now + retry_delay(offers))
            taken = [entry(row) for row in c.execute(BATCH_QUERIES[self.promotable], (dispatch_id,))] if dispatch_id else []
        if (taken and not recovered) or exhausted:
            self.changed(agent_id)
        retry_at = next((row["retry_at"] for row in rows if row["status"] == "dispatching" and row.get("retry_at")), None)
        return {"agentId": agent_id, "dispatchId": dispatch_id, "items": taken, "recovered": recovered, "hold": reason,
                **({"retryAt": retry_at} if reason == "retry_wait" and retry_at else {})}

    def start_failed(self, agent_id: str, dispatch_id: str, code: str, message: str) -> dict[str, Any]:
        """Record that a batch's send was refused before any run took it (K2)."""
        require_agent(agent_id)
        if not isinstance(code, str) or not code:
            raise ContractError("request_invalid", "a start failure needs its error code")
        retained = code in RETAINED
        with self.tx() as c:
            rows = [dict(row) for row in c.execute(
                "SELECT * FROM sends WHERE agent_id=? AND batch_id=? AND status='dispatching' ORDER BY seq",
                (agent_id, dispatch_id))]
            if retained:
                self.touch(c, [row["id"] for row in rows], status="queued", batch_id=None, offers=0, retry_at=None)
            else:
                self.touch(c, [row["id"] for row in rows], status="failed", code=code, detail=str(message or "")[:2000])
            items = [entry(row) for row in c.execute(
                f"SELECT * FROM sends WHERE id IN ({','.join('?' for _ in rows)}) ORDER BY seq", [row["id"] for row in rows])]
        if items:
            self.changed(agent_id)
        return {"agentId": agent_id, "dispatchId": dispatch_id, "retained": retained, "items": items}

    def changed(self, agent_id: str) -> None:
        """Leave screen change marks for the agent and project snapshots; the entry point publishes them."""
        runtime_root = self.path.parent
        with contextlib.suppress(OSError, ValueError):
            screen_changes.mark(runtime_root, screen_changes.agent_mark(agent_id))
            screen_changes.mark(runtime_root, screen_changes.PROJECT)

    # -- readers ---------------------------------------------------------------
    def view(self, agent_id: str, agent: run_actions.Agent) -> dict[str, Any]:
        """The agent snapshot's `queue`: listed inputs with `canWithdraw`, why they wait and what leaves next."""
        c = self.connection()
        rows = reconciled(self.rows(c, agent_id, LISTED), agent.states)
        waiting = [row for row in rows if row["status"] in ("queued", "dispatching")]
        reason, batch = hold(agent, waiting, self.batch_rows(c), now=self.clock())
        items = []
        for row in rows:
            value = entry(row)
            value["actions"] = {"canWithdraw": withdraw_verdict(row)}
            items.append(value)
        return {"revision": self.revision(c), "hold": reason, "next": [row["id"] for row in batch],
                "items": [item for item in items if item["status"] != "started"]}

    def open_rows(self) -> tuple[list[dict[str, Any]], Callable[[str], list[Mapping[str, Any]]]]:
        c = self.connection()
        rows = [dict(row) for row in c.execute(
            "SELECT * FROM sends WHERE status IN ('queued', 'dispatching', 'failed', 'started') ORDER BY seq")]
        batches: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            if row["batch_id"]:
                batches.setdefault(row["batch_id"], []).append(row)
        return rows, lambda batch: batches.get(batch, [])


def require_agent(agent_id: str) -> None:
    if not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id):
        raise ContractError("invalid_agent_id", "agent id is invalid")


def reader(runtime_root: Path) -> Ledger | None:
    """A read-only ledger when the project's queue file exists and holds the table, else None."""
    path = Path(runtime_root) / FILE_NAME
    if not path.is_file():
        return None
    ledger = Ledger(path, read_only=True)
    try:
        ledger.connection().execute("SELECT 1 FROM sends LIMIT 1")
    except sqlite3.Error:
        ledger.close()
        return None
    return ledger


def agent_queue(runtime_root: Path, agent_id: str, agent: run_actions.Agent) -> dict[str, Any] | None:
    """The agent snapshot's optional `queue`, present when the ledger lists something for the agent."""
    ledger = reader(runtime_root)
    if ledger is None:
        return None
    try:
        view = ledger.view(agent_id, agent)
    except sqlite3.Error:
        return None
    finally:
        ledger.close()
    return view if view["items"] else None


# The request ledger (K31)


def stage(row: Mapping[str, Any], state: Mapping[str, Any] | None, held: str | None, agent: run_actions.Agent,
          now: float) -> dict[str, Any] | None:
    """One input's request stage, who acts next, why, and whether it stalled; None once the request ended."""
    status = row["status"]
    if status == "failed":
        return {"stage": "failed", "next": "user", "reason": "start-failed", "detail": row["detail"] or "",
                "code": row["code"], "stalled": False}
    if status == "dispatching" and state is None:
        live, updated = True, row["updated_at"]
        value = {"stage": "not-started", "next": "agent", "reason": "dispatching"}
    elif status == "queued":
        live, updated = held is None, row["updated_at"]
        reason = {None: "queued", "run_active": "run-active", "dispatch_pending": "dispatch-pending",
                  "goal_control_pending": "goal-control-pending", "decision_pending": "decision-pending",
                  "retry_wait": "retry-wait"}[held]
        value = {"stage": "not-started", "next": "user" if held == "decision_pending" else "agent", "reason": reason}
    else:
        if state is None:
            return None
        run_state = state.get("status")
        if run_state in run_status.RUN_ACTIVE:
            live, updated = True, seconds(state.get("updatedAt")) or row["updated_at"]
            value = {"stage": "running", "next": "agent", "reason": "run-active"}
        elif run_state == run_status.DECISION and run_actions.decision_open(state, agent):
            live, updated = False, row["updated_at"]
            value = {"stage": "needs-human-decision", "next": "user", "reason": "decision"}
        else:
            return None
        value["runId"] = state.get("runId")
    threshold = NOT_STARTED_STALL_SECONDS if value["stage"] == "not-started" else ACTIVE_STALL_SECONDS
    value["stalled"] = bool(live and now - updated > threshold)
    return value


def requests(runtime_root: Path, agents_root: Path, *, now: float | None = None) -> list[dict[str, Any]] | None:
    """The project snapshot's optional `requests`: every input whose request has not ended, with its stage."""
    ledger = reader(runtime_root)
    if ledger is None:
        return None
    try:
        rows, batch_rows = ledger.open_rows()
    except sqlite3.Error:
        return None
    finally:
        ledger.close()
    now = time.time() if now is None else now
    by_agent: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_agent.setdefault(row["agent_id"], []).append(row)
    tracked = []
    for agent_id, agent_rows in by_agent.items():
        agent = run_actions.load(agents_root, agent_id)
        states = {str(state.get("dispatchId")): state for state in agent.states if state.get("dispatchId")}
        agent_rows = reconciled(agent_rows, agent.states)
        held, _batch = hold(agent, [row for row in agent_rows if row["status"] in ("queued", "dispatching")], batch_rows,
                            now=now)
        for row in agent_rows:
            value = stage(row, states.get(str(row["batch_id"])) if row["batch_id"] else None, held, agent, now)
            if value is not None:
                tracked.append({"id": row["id"], "agentId": agent_id, "messageId": row["message_id"],
                                "acceptedAt": row["accepted_at"], "updatedAt": row["updated_at"], **value})
    return tracked or None


def record_start_failure(project_root, agent_id: str, dispatch_id: str, code: str, message: str) -> None:
    """`exec.py send` refused a queue batch: record it in the ledger. Never raises; the send's error stands."""
    if not str(dispatch_id or "").startswith(DISPATCH_PREFIX):
        return
    with contextlib.suppress(ContractError, OSError, ValueError, sqlite3.Error):
        ledger = Ledger.for_project(project_root)
        try:
            ledger.start_failed(agent_id, dispatch_id, code, message)
        finally:
            ledger.close()
