"""The screen snapshot contract (refactoring unit P8): what the plugin writes for the extension to draw.

docs/skills/design-plugin-extension-boundary, "화면 스냅숏 계약". Only the plugin writes the files, under the
project's runtime directory (`~/.agent-factory/projects/<id>/screen/`); the extension reads them and draws.

- Six kinds, each with its file and schema version (`KINDS`, `SCHEMA_VERSIONS`, `relative_path`). Unit 30 (마무리
  플러그인) adds `tasks`, the project's task list the extension built from loop and run records until then.
- Every snapshot starts with the common header (`HEADER`). `revision` grows by one on every write of the same
  file; `freshUntil` is when the content should have been rewritten if anything changed (null: nothing can change
  without a command, and every changing command rewrites it).
- The append-only `events` file carries the header on its first line (`seq` 0); each later line is one normalized
  event with the next `seq`. Its progress is the last `seq`, which the agent snapshot reports as its event cursor.
- Versions: adding an optional field keeps `schemaVersion`; removing, renaming or changing the meaning of a field
  raises it. A reader accepts the current and the previous version (`compatibility`) and refuses any other.
- Features (helper-ux HP, 2026-12-04): a snapshot names the optional contract parts its writer always provides
  (`features`, from `FEATURES`). A reader that needs one treats a snapshot without it as written by an older plugin:
  `store.stale` rebuilds it, and an extension whose plugin cannot provide it says the versions do not match instead of
  drawing nothing. `workflowParent`: every project workflow carries `parent` (the Main run, or null when none).
- Performance D1 (2026-12-08): the `tasks` list is rewritten only when more than its runs' changing fields
  (`screen.tasks.VOLATILE`, a heartbeat's `updatedAt`) changed. Their newer values and the list's freshness are in
  `tasks-live.json` beside it (kind `tasks-live`, `base`: the `tasks.json` revision they apply to, `fields`, `runs`:
  `{"<agent>/<run>": {field: value}}` for the runs that changed since). A reader merges them (`screen.tasks.merged`,
  the extension's `mergeTasks`); a live file of another base is not merged. It is a companion file, not a kind.
- Performance H (2026-12-08): a rebuild keeps a project-wide snapshot whose body and header apart from `revision`,
  `generatedAt` and `pluginVersion` are what it would write (`screen.store.SAME_HEADER`): writers of two plugin versions
  that run side by side after a release no longer rewrite each other's equal snapshot. The project snapshot's
  `background` (the background jobs' last outcomes) is not rewritten for by itself (`screen.store.COMPANION_FIELDS`);
  each job publishes it in the companion file `project-background.json` (kind `project-background`, `jobs`, the header
  with its own `revision`, `freshUntil` null). A reader takes, per job, the newer of the two (`lastRunAt`).
- Judgement values come from `contracts.status` (`judgement`), the same functions the commands use.
- Reading without asking (unit E4): an agent's snapshots are behind while its change mark `.changes/agent.<id>` exists
  (every session or run state write leaves one until a publish takes it). Otherwise a current agent snapshot is read
  as it is, and a conversation page under its `historyBasis` (`history_page_path`) is current. Pages a screen read
  are rewritten under a new basis when the agent snapshot is published.

Example files of every kind live in tests/contracts/screen_examples/ and are checked against `validate`.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable, Mapping

from contracts import status as run_status

DIRECTORY = "screen"
KINDS = ("agent", "events", "history", "project", "catalog", "tasks")
SCHEMA_VERSIONS = {"agent": 1, "events": 1, "history": 1, "project": 1, "catalog": 1, "tasks": 1}
HEADER = ("kind", "schemaVersion", "revision", "generatedAt", "freshUntil", "pluginVersion", "projectId")
# Optional contract parts this plugin always writes, per kind (header field `features`, same schemaVersion). Readers check
# the ones they need (`missing_features`); one listed here is never removed without raising the kind's schemaVersion.
FEATURES = {"project": ("orphanQuestions", "taskRestart", "workflowParent"), "tasks": ("runJudgement",)}
# Seconds a snapshot stays fresh after it is written while its content can change without a command (a running
# worker, a loop driver). An agent with nothing running and the history page have no such source: freshUntil null.
FRESH_SECONDS = {"agent": 120, "project": 300, "catalog": 3600, "tasks": 300}
# Fields every snapshot body of a kind carries in this schema version (optional fields are not listed).
REQUIRED = {
    "agent": ("agentId", "runs", "decisions", "latestRun", "eventCursor"),
    "events": ("agentId", "runId"),
    "history": ("agentId", "entries", "page"),
    "project": ("workingOwners", "workflows"),
    "catalog": ("providers",),
    "tasks": ("briefs", "origins"),
}
# One normalized event line of the `events` file.
EVENT_FIELDS = ("seq", "type")
EVENT_TYPES = ("connected", "turn", "delta", "commentary", "activity", "goal", "interviewQuestion", "plan",
               "context", "accountLimits", "model",
               # Unit E3: what the live run display read from the run's own log until then.
               "goalContinuing", "error", "image",
               # Approval and plan cards of the chat's permission mode (design-main-chat 26.4).
               "permissionRequest", "permissionResolved", "permissionMode")
ACTIVITY_PHASES = ("started", run_status.COMPLETED, run_status.FAILED)
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\Z")


def relative_path(kind: str, agent_id: str | None = None, run_id: str | None = None) -> str:
    """The snapshot's path below `screen/`."""
    if kind not in KINDS:
        raise ValueError(f"unknown screen snapshot kind: {kind}")
    if kind in {"agent", "history", "events"} and not (agent_id and SAFE_ID.fullmatch(agent_id)):
        raise ValueError("a valid agent id is required")
    if kind == "agent":
        return f"agents/{agent_id}.json"
    if kind == "history":
        return f"history/{agent_id}.json"
    if kind == "events":
        if not (run_id and SAFE_ID.fullmatch(run_id)):
            raise ValueError("a valid run id is required")
        return f"events/{agent_id}/{run_id}.jsonl"
    return f"{kind}.json"


# A conversation page (unit E4) is kept per request under its agent's history basis: `history/<agent>/<basis>/<key>.json`.
# The basis (the agent snapshot's `historyBasis`) changes whenever the agent's session or run states change, so a page
# under the current basis is current and the extension reads it without asking the plugin. The key names the request.
PAGE_TOKEN = re.compile(r"[0-9a-f]{16,64}\Z")


def page_key(conversation: str, before: str | None, limit: int | None) -> str:
    """The file name of one conversation page request (the extension computes the same)."""
    text = f"{conversation}\n{before or ''}\n{'all' if limit is None else limit}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def history_page_path(agent_id: str, basis: str, key: str) -> str:
    """A conversation page's path below `screen/`."""
    if not (agent_id and SAFE_ID.fullmatch(agent_id)) or not PAGE_TOKEN.fullmatch(basis) or not PAGE_TOKEN.fullmatch(key):
        raise ValueError("a valid agent id, history basis and page key are required")
    return f"history/{agent_id}/{basis}/{key}.json"


def compatibility(document: Mapping[str, Any]) -> str:
    """`current`, `previous` (still drawn) or `unsupported` (not drawn; changes are blocked)."""
    kind, version = document.get("kind"), document.get("schemaVersion")
    if kind not in SCHEMA_VERSIONS or isinstance(version, bool) or not isinstance(version, int):
        return "unsupported"
    if version == SCHEMA_VERSIONS[kind]:
        return "current"
    if version == SCHEMA_VERSIONS[kind] - 1 and version >= 1:
        return "previous"
    return "unsupported"


def missing_features(document: Mapping[str, Any], needed: Iterable[str] | None = None) -> list[str]:
    """The features (`FEATURES`, or `needed`) a snapshot does not name: an older plugin wrote it without them."""
    named = document.get("features")
    named = set(named) if isinstance(named, list) else set()
    wanted = FEATURES.get(str(document.get("kind")), ()) if needed is None else needed
    return [name for name in wanted if name not in named]


def judgement(run: Mapping[str, Any], loops: Iterable[Mapping[str, Any]] = (), *,
              superseded: bool = False) -> dict[str, bool]:
    """The judgement values a screen shows for one run, as the commands judge them (K4).

    `superseded`: a later message or a new conversation already answered this conversation decision
    (`runs.actions.superseded`, unit P9), so it is no longer open.
    """
    loops = list(loops)
    status = run.get("status")
    released = run_status.decision_released(run, loops)
    return {"active": status in run_status.RUN_ACTIVE,
            "ended": run_status.run_ended(run, loops),
            "decisionOpen": status == run_status.DECISION and not released and not superseded}


def loop_judgement(loop: Mapping[str, Any]) -> dict[str, bool]:
    status = loop.get("status")
    return {"active": status == "active", "ended": status in run_status.ENDED,
            "decisionOpen": status == run_status.DECISION}


def validate(document: Mapping[str, Any]) -> list[str]:
    """Contract errors of one snapshot document (for `events`, its header line); empty when it conforms."""
    errors = [f"missing header field: {name}" for name in HEADER if name not in document]
    kind = document.get("kind")
    if kind not in KINDS:
        return errors + [f"unknown kind: {kind!r}"]
    if document.get("schemaVersion") != SCHEMA_VERSIONS[kind]:
        errors.append(f"schemaVersion {document.get('schemaVersion')!r} is not {SCHEMA_VERSIONS[kind]}")
    revision = document.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < (0 if kind == "events" else 1):
        errors.append("revision must be a positive integer")
    for name in ("generatedAt",):
        if not (isinstance(document.get(name), str) and TIMESTAMP.fullmatch(document[name])):
            errors.append(f"{name} must be a UTC timestamp")
    fresh = document.get("freshUntil")
    if fresh is not None and not (isinstance(fresh, str) and TIMESTAMP.fullmatch(fresh)):
        errors.append("freshUntil must be a UTC timestamp or null")
    if not isinstance(document.get("projectId"), str):
        errors.append("projectId must be a string")
    if document.get("pluginVersion") is not None and not isinstance(document.get("pluginVersion"), str):
        errors.append("pluginVersion must be a string or null")
    features = document.get("features")
    if features is not None and not (isinstance(features, list) and all(isinstance(name, str) for name in features)):
        errors.append("features must be a list of names")
    errors += [f"missing {kind} field: {name}" for name in REQUIRED[kind] if name not in document]
    if kind == "events" and document.get("seq") != 0:
        errors.append("the events header line must have seq 0")
    return errors


def validate_event(line: Mapping[str, Any], previous_seq: int) -> list[str]:
    errors = [f"missing event field: {name}" for name in EVENT_FIELDS if name not in line]
    if line.get("seq") != previous_seq + 1:
        errors.append(f"seq {line.get('seq')!r} does not follow {previous_seq}")
    if line.get("type") not in EVENT_TYPES:
        errors.append(f"unknown event type: {line.get('type')!r}")
    if line.get("type") == "activity" and line.get("phase") not in ACTIVITY_PHASES:
        errors.append(f"unknown activity phase: {line.get('phase')!r}")
    return errors
