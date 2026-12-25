"""The periodic documents check (unit P16, K26): schedule, due time, request text and records.

The plugin decides when a check is due, what the check asks for and which checks were requested; the extension
keeps the timer, offers a due check to an idle Main chat and shows the records. The records hold only message
and run identities: a check's status and report stay in its run.

`docs-audit.json` in the project's runtime storage:
`{schemaVersion, kind: "docs-audit", schedule: {interval, time?, weekday?, hours?}, lastRunAt?, records: [...]}`;
a record is `{messageId, requestedAt, agentId, runId?, submissionFailed?}`. Times are epoch milliseconds.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from pathlib import Path
import re
import time

from storage import paths
from storage.files import AGENT_ID, file_lock

FILE = "docs-audit.json"
LOCK = ".docs-audit.lock"
DAY_MS = 24 * 60 * 60 * 1000
# Elapsed periods; calendar schedules (daily/weekly with a time) and `custom` hours compute their own.
INTERVALS = {"off": 0, "daily": DAY_MS, "weekly": 7 * DAY_MS, "custom": 0}
# How often the extension's timer asks whether a check is due.
CHECK_INTERVAL_MS = 60 * 1000
MAX_SAFE_INTEGER = 2 ** 53 - 1
TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
MESSAGE_ID = re.compile(r"[^\x00-\x1f\x7f]{1,256}")
REQUEST = {
    "en": "[Periodic documents check] Sent automatically at the interval set in General settings. Dispatch the explore "
          "profile to check docs/ and report only: broken links, the same content in more than one place (single-source "
          "violations), documents that no longer match the code, and recurring docs/lessons-learned records worth "
          "consolidating into Skill rules. Change no files. List the items to fix so I can approve which ones the Scribe "
          "should draft.",
    "ko": "[정기 문서 점검] 일반 설정의 주기에 따라 자동으로 보낸 요청입니다. 보조자 · 탐색(explore)에게 docs/ 점검을 맡겨 "
          "결과만 보고해 주세요. 깨진 링크, 같은 내용이 여러 곳에 있는 문서(단일 출처 위반), 코드와 맞지 않게 된 문서, "
          "스킬 규칙으로 정리할 만한 반복 교훈(docs/lessons-learned)을 확인합니다. 파일은 바꾸지 말고, 고칠 항목을 목록으로 "
          "정리해 주시면 보조자 · 문서에게 맡길 항목을 제가 승인하겠습니다.",
}


def _integer(value) -> int | None:
    """A JSON number with an integral value (JavaScript has one number type), never a boolean."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return int(value)


def _finite(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def parse_schedule(value) -> dict | None:
    """The schedule, or None when malformed. Fields that do not apply to the interval are dropped."""
    if not isinstance(value, dict):
        return None
    interval, clock, weekday, hours = (value.get(key) for key in ("interval", "time", "weekday", "hours"))
    if not isinstance(interval, str) or interval not in INTERVALS:
        return None
    if clock is not None and (not isinstance(clock, str) or not TIME.fullmatch(clock)):
        return None
    if weekday is not None:
        weekday = _integer(weekday)
        if weekday is None or not 0 <= weekday <= 6:
            return None
    if hours is not None:
        hours = _integer(hours)
        if hours is None or hours < 1 or hours * 3_600_000 > MAX_SAFE_INTEGER:
            return None
    if interval == "custom" and hours is None:
        return None
    return {"interval": interval,
            **({"time": clock} if interval in ("daily", "weekly") and clock is not None else {}),
            **({"weekday": weekday} if interval == "weekly" and weekday is not None else {}),
            **({"hours": hours} if interval == "custom" else {})}


def due(setting, now) -> bool:
    """Whether a check is due at `now`. Calendar occurrences and elapsed intervals catch up once after `lastRunAt`
    (the last request or the enabling time). Calendar times use this machine's local clock; a time a daylight-saving
    gap skips moves forward and a repeated hour counts once."""
    schedule = parse_schedule(setting)
    last = setting.get("lastRunAt") if isinstance(setting, dict) else None
    if not schedule or schedule["interval"] == "off" or not _finite(now) or not _finite(last) or last > now:
        return False
    if "time" in schedule:
        hour, minute = map(int, schedule["time"].split(":"))
        today = datetime.fromtimestamp(now / 1000).date()
        weekly = schedule["interval"] == "weekly"
        # Python's weekday() counts from Monday; the schedule counts from Sunday (0) like JavaScript.
        back = (today.weekday() + 1 - schedule.get("weekday", 1)) % 7 if weekly else 0
        day = today - timedelta(days=back)

        def occurrence(on):
            # A naive local time: fold 0 reads a skipped time with the earlier offset and a repeated one as the first.
            return datetime(on.year, on.month, on.day, hour, minute).timestamp() * 1000
        found = occurrence(day)
        if found > now:
            found = occurrence(day - timedelta(days=7 if weekly else 1))
        return found > last
    period = schedule["hours"] * 3_600_000 if schedule["interval"] == "custom" else INTERVALS[schedule["interval"]]
    return period > 0 and now - last >= period


def request(language=None) -> str:
    """The check's request text in the chat's language (English otherwise)."""
    return REQUEST.get(language, REQUEST["en"])


def _id(value, label: str) -> str:
    if not isinstance(value, str) or not AGENT_ID.fullmatch(value):
        raise ValueError(f"Invalid documents check {label}")
    return value


def _record(value) -> dict:
    """One stored request record; anything else is rejected rather than dropped."""
    if not isinstance(value, dict):
        raise ValueError("Invalid documents check record")
    message, requested, agent = value.get("messageId"), value.get("requestedAt"), value.get("agentId")
    if not isinstance(message, str) or not MESSAGE_ID.fullmatch(message) or not _finite(requested):
        raise ValueError("Invalid documents check record")
    _id(agent, "agent id")
    run = value.get("runId")
    if run is not None:
        _id(run, "run id")
    if value.get("submissionFailed") not in (None, True):
        raise ValueError("Invalid documents check record")
    return {"messageId": message, "requestedAt": requested, "agentId": agent,
            **({"runId": run} if run is not None else {}),
            **({"submissionFailed": True} if value.get("submissionFailed") else {})}


def _read(runtime_root: Path | None) -> dict:
    path = Path(runtime_root) / FILE if runtime_root else None
    if not path or not path.is_file():
        return {"schedule": {"interval": "off"}, "records": []}
    stored = paths.read(path)
    if not isinstance(stored, dict) or stored.get("kind") != "docs-audit" or not isinstance(stored.get("records"), list):
        raise ValueError("Invalid documents check storage")
    return {"schedule": parse_schedule(stored.get("schedule")) or {"interval": "off"},
            **({"lastRunAt": stored["lastRunAt"]} if _finite(stored.get("lastRunAt")) else {}),
            "records": [_record(item) for item in stored["records"]]}


def _write(runtime_root: Path, state: dict) -> None:
    paths.write(Path(runtime_root) / FILE, {"schemaVersion": 1, "kind": "docs-audit", **state})


def _change(runtime_root, change):
    """Read, change and write under the project's audit lock. `change` returns the value to report; False means
    nothing changed and nothing is written."""
    if not runtime_root:
        raise ValueError("The project has no runtime storage yet; register it first")
    runtime_root = Path(runtime_root)
    with file_lock(runtime_root / LOCK):
        state = _read(runtime_root)
        result = change(state)
        if result is not False:
            _write(runtime_root, state)
        return result


def _now() -> int:
    return int(time.time() * 1000)


def view(runtime_root, *, now=None, language=None) -> dict:
    """Everything the extension shows and times: schedule, due, the request text and the records."""
    state = _read(runtime_root)
    now = _now() if now is None else now
    setting = {**state["schedule"], **({"lastRunAt": state["lastRunAt"]} if "lastRunAt" in state else {})}
    return {"schedule": state["schedule"], **({"lastRunAt": state["lastRunAt"]} if "lastRunAt" in state else {}),
            "due": due(setting, now), "checkIntervalMs": CHECK_INTERVAL_MS, "intervals": list(INTERVALS),
            "request": request(language), "records": state["records"]}


def set_schedule(runtime_root, value, *, now=None) -> dict:
    """Store a schedule; enabling one starts its period now, turning it off clears the start time."""
    schedule = parse_schedule(value)
    if schedule is None:
        raise ValueError("Invalid documents check schedule")
    now = _now() if now is None else now

    def change(state):
        state["schedule"] = schedule
        state.pop("lastRunAt", None)
        if schedule["interval"] != "off":
            state["lastRunAt"] = now
    _change(runtime_root, change)
    return view(runtime_root, now=now)


def record(runtime_root, message_id, agent_id, *, now=None) -> dict:
    """Record a check the extension sent. Accepted when already recorded, or when due now (which starts the next
    period); refused otherwise, so a check is never recorded twice or early."""
    now = _now() if now is None else now
    entry = _record({"messageId": message_id, "requestedAt": now, "agentId": agent_id})

    def change(state):
        if any(item["messageId"] == message_id for item in state["records"]):
            return True
        if not due({**state["schedule"], "lastRunAt": state.get("lastRunAt")}, now):
            return False
        state["records"].append(entry)
        state["lastRunAt"] = now
        return True
    accepted = _change(runtime_root, change)
    return {"accepted": accepted, **view(runtime_root, now=now)}


def _update(runtime_root, message_id, fields) -> dict:
    def change(state):
        state["records"] = [{**item, **fields} if item["messageId"] == message_id else item for item in state["records"]]
    _change(runtime_root, change)
    return view(runtime_root)


def fail(runtime_root, message_id) -> dict:
    """The check's submission failed before the runtime accepted a run (distinct from the run's status)."""
    return _update(runtime_root, message_id, {"submissionFailed": True})


def accept(runtime_root, message_id, agent_id, run_id) -> dict:
    """Keep the durable acceptance identity (the run may belong to a performer session)."""
    _id(agent_id, "agent id")
    _id(run_id, "run id")
    return _update(runtime_root, message_id, {"agentId": agent_id, "runId": run_id})


def import_extension(runtime_root, value) -> dict:
    """Take over the extension's stored schedule and records once; later imports change nothing."""
    if not isinstance(value, dict) or not isinstance(value.get("records", []), list):
        raise ValueError("Invalid documents check import")
    stored = value.get("schedule") if isinstance(value.get("schedule"), dict) else {}
    records = [_record({key: item.get(key) for key in ("messageId", "requestedAt", "agentId", "runId", "submissionFailed")}
                       if isinstance(item, dict) else item) for item in value.get("records", [])]
    schedule = parse_schedule(stored) or {"interval": "off"}
    last = stored.get("lastRunAt")

    def change(state):
        if (Path(runtime_root) / FILE).is_file():
            return False
        state.update(schedule=schedule, records=records)
        if _finite(last) and schedule["interval"] != "off":
            state["lastRunAt"] = last
        return True
    imported = _change(runtime_root, change)
    return {"imported": imported, **view(runtime_root)}


def operate(runtime_root, action, payload) -> dict:
    """The `experience.py docs-audit*` actions."""
    if not isinstance(payload, dict):
        raise ValueError("Expected an object payload")
    if action == "docs-audit":
        if set(payload) - {"language"} or not isinstance(payload.get("language", ""), str):
            raise ValueError("Invalid documents check request")
        return view(runtime_root, language=payload.get("language"))
    if action == "docs-audit-set":
        return set_schedule(runtime_root, payload)
    if action == "docs-audit-import":
        return import_extension(runtime_root, payload)
    fields = {"docs-audit-record": {"messageId", "agentId"}, "docs-audit-fail": {"messageId"},
              "docs-audit-accept": {"messageId", "agentId", "runId"}}.get(action)
    if fields is None:
        raise ValueError(f"Unknown documents check action: {action}")
    if set(payload) != fields:
        raise ValueError(f"{action} needs exactly: {', '.join(sorted(fields))}")
    if action == "docs-audit-record":
        return record(runtime_root, payload["messageId"], payload["agentId"])
    if action == "docs-audit-fail":
        return fail(runtime_root, payload["messageId"])
    return accept(runtime_root, payload["messageId"], payload["agentId"], payload["runId"])
