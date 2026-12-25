"""The run-log screens' records (unit 30 마무리, lane 1): the plugin reads the run files, the extension draws them.

Until now the extension's run-log screens (`runtime/runs/logs.ts`, `usage-analysis.ts`, `log-steps.ts`) opened every
run's files themselves. The plugin now reads them and hands over what those screens draw; the extension keeps the
presentation (titles, summaries, steps, filters, paging) and never names a run file.

- `catalog`: every run of the project with its state, receipt, request and result documents, in directory order. A
  document is `{source, status: recorded|missing|error}`; a recorded one carries its `text` and a `stamp` (file
  identity and times) the extension keys its derived excerpts by; an error carries `error`. With `analysis`, each run
  also has `analysis`: the skills and documents its completed tool calls read (`resources`), counted per name, kind and
  action, and whether some event lines could not be read (`partial`).
- `records`: the selected runs' log sources in the screen's order (`rank`), each with its `record` kind, whether the
  screen reports it missing (`expected`: always, when-finished or never) and its content. A line source has its
  non-blank `lines` (number, text, the trace's arrival time of a provider event as `observed`, and `tail` for a last
  line without its newline) and, for the provider events, the IDs of completed items (`completed`). The filters are
  only a pre-selection: a line the screen would show is never left out, and the screen applies its own filters again.
  Lines of a low-level source (the provider wire transcript) are left out unless asked for (`low_level`), except lines
  that are not JSON, which the screen reports.
- `requests`: the runs whose request names a chat message reference.

Reads only. A run directory or file that is a link, or a file that is not a regular file, is an error, as in the
extension's managed reads (`managed-files.ts`).
"""
from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from screen import store
from storage.errors import ContractError
from storage.files import atomic_write, reject_symlink

MANAGED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")  # runtime-records.ts MANAGED_ID
# (source, record kind, expected): the screen's source order. `expected`: when the screen reports a missing source.
SOURCES = (
    ("request.md", "request", "always"),
    ("state.json", "state", "always"),
    ("events.jsonl", "events", "always"),
    ("trace.jsonl", "trace", "never"),
    ("provider.jsonl", "provider", "never"),
    ("receipt.json", "receipt", "when-finished"),
    ("result.md", "result", "when-finished"),
    ("trace-error.json", "trace-error", "never"),
)
SOURCE_NAMES = {kind: name for name, kind, _ in SOURCES}
SNAPSHOT = re.compile(r"(?:prompt|evidence)-[a-f0-9]{32}\.json\Z")
LOW_LEVEL = frozenset({"provider"})
# What the plugin derived per run file, kept beside the snapshots so an unchanged file is not read again: the read
# resources of each events file and, per line source, the lines that are not JSON.
CACHE = ".run-logs-cache.json"
UNSAFE = "Unsafe link or file type in an Agent Factory managed path"
# JavaScript's whitespace (String.prototype.trim, RegExp \s).
_JS_SPACE = "\t\n\v\f\r              " \
            "    　﻿"
_S = re.escape(_JS_SPACE)
_ERROR_HINT = re.compile(r"fail|error|reject|severity|exit_code", re.IGNORECASE)
_EVENT_VALUES = re.compile(r'"(?:event|type|stage)"[ \t\r\n]*:[ \t\r\n]*"((?:[^"\\]|\\.)*)"')


class Unsafe(Exception):
    """A managed path that is a link or of the wrong file type."""


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string(value: Any) -> str | None:
    """`typeof value === "string" ? value : undefined` (an empty string stays a string)."""
    return value if isinstance(value, str) else None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _js_trim(value: str) -> str:
    return value.strip(_JS_SPACE)


def _no_constants(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def _json(text: str) -> Any:
    """`JSON.parse`: NaN and Infinity are not JSON."""
    return json.loads(text, parse_constant=_no_constants)


def _stamp(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _iso(nanoseconds: int) -> str:
    """Node's file time as `Date#toISOString`: `fs.Stats` rounds the time to the nearest millisecond."""
    milliseconds = (nanoseconds + 500_000) // 1_000_000
    moment = datetime.fromtimestamp(milliseconds // 1000, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{milliseconds % 1000:03d}Z"


def _error_text(error: BaseException) -> str:
    if isinstance(error, Unsafe):
        return UNSAFE
    if isinstance(error, OSError):
        return f"{error.strerror or type(error).__name__}: {error.filename}" if error.filename else str(error)
    return str(error)


# --------------------------------------------------------------------------------------------------------- reading

def _directories(path: Path) -> list[str]:
    """Managed child directories in directory order; a missing directory has none, a linked one is unsafe."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return []
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise Unsafe(str(path))
    with os.scandir(path) as entries:
        return [entry.name for entry in entries if entry.is_dir(follow_symlinks=False) and MANAGED_ID.match(entry.name)]


def _read(path: Path) -> tuple[bytes, os.stat_result]:
    """A file's bytes, opened without following a link; its directories were checked by the caller."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        if error.errno == 40:  # ELOOP: the file is a link
            raise Unsafe(str(path)) from error
        raise
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise Unsafe(str(path))
        parts, size = [], 0
        while True:
            chunk = os.read(descriptor, max(info.st_size - size, 0) + 65536)
            if not chunk:
                break
            parts.append(chunk)
            size += len(chunk)
        return b"".join(parts), info
    finally:
        os.close(descriptor)


def document(directory: Path, source: str) -> dict[str, Any]:
    """One run file as `{source, status}`: recorded with its `text`, `stamp` and `modifiedAt`, missing, or error."""
    try:
        data, info = _read(directory / source)
    except FileNotFoundError:
        return {"source": source, "status": "missing"}
    except (OSError, Unsafe) as error:
        return {"source": source, "status": "error", "error": _error_text(error)}
    return {"source": source, "status": "recorded", "text": data.decode("utf-8", errors="replace"),
            "stamp": _stamp(info), "modifiedAt": _iso(info.st_mtime_ns)}


def _runs(location: store.Location) -> Iterator[tuple[str, list[str] | str]]:
    """(agent, run IDs) per agent in directory order, or (agent, error) when its runs cannot be listed."""
    for agent_id in _directories(location.agents_root):
        try:
            yield agent_id, _directories(location.agents_root / agent_id / "runs")
        except (OSError, Unsafe) as error:
            yield agent_id, _error_text(error)


def _run_directory(location: store.Location, agent_id: str, run_id: str) -> Path:
    if not MANAGED_ID.match(agent_id) or not MANAGED_ID.match(run_id):
        raise ValueError("invalid run identity")
    directory = location.agents_root / agent_id / "runs" / run_id
    for path in (location.agents_root / agent_id, location.agents_root / agent_id / "runs", directory):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return directory
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise Unsafe(str(path))
    return directory


def _checked_root(location: store.Location) -> None:
    root = os.path.abspath(location.agents_root)
    if os.path.lexists(root) and os.path.realpath(root) != root:
        raise Unsafe(root)


# --------------------------------------------------------------------------------------------------------- catalog

def catalog(location: store.Location, *, analysis: bool = False, cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """Every run with its state, receipt, request and result documents (and its read resources with `analysis`)."""
    _checked_root(location)
    runs: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    for agent_id, ids in _runs(location):
        if isinstance(ids, str):
            issues.append({"agentId": agent_id, "source": "runs", "status": "error", "error": ids})
            continue
        for run_id in ids:
            directory = location.agents_root / agent_id / "runs" / run_id
            entry: dict[str, Any] = {"agentId": agent_id, "runId": run_id}
            for kind in ("state", "receipt", "request", "result"):
                entry[kind] = document(directory, SOURCE_NAMES[kind])
            if analysis:
                entry["analysis"] = resources(directory, cache)
            runs.append(entry)
    return {"runs": runs, "issues": issues}


def _load_cache(location: store.Location, section: str) -> dict[str, Any]:
    path = location.screen_root / CACHE
    try:
        reject_symlink(path)
        value = json.loads(path.read_text(encoding="utf-8"))
    except (ContractError, OSError, ValueError):
        return {}
    found = value.get(section) if isinstance(value, dict) and value.get("schemaVersion") == 1 else None
    return found if isinstance(found, dict) else {}


def _save_cache(location: store.Location, section: str, known: dict[str, Any], entries: dict[str, Any],
                present: set[str] | None = None) -> None:
    """Rewrite one section when it changed; `present` drops the runs that no longer exist."""
    kept = {key: value for key, value in entries.items() if present is None or key in present}
    if kept == known:
        return
    path = location.screen_root / CACHE
    try:
        with store.locked(location, path):
            current: dict[str, Any] = {"schemaVersion": 1}
            for name in ("resources", "lines"):
                current[name] = kept if name == section else _load_cache(location, name)
            atomic_write(path, json.dumps(current, ensure_ascii=False).encode("utf-8"))
    except (ContractError, OSError, ValueError):
        pass  # A cache that cannot be written is derived again on the next read; the read itself succeeded.


def logs_catalog(location: store.Location, *, analysis: bool = False) -> dict[str, Any]:
    """`catalog`; with `analysis`, unchanged events files reuse the cached resources and the cache is rewritten."""
    if not analysis:
        return catalog(location)
    known = _load_cache(location, "resources")
    cache: dict[str, Any] = dict(known)
    result = catalog(location, analysis=True, cache=cache)
    _save_cache(location, "resources", known, cache, {f"{run['agentId']}/{run['runId']}" for run in result["runs"]})
    return result


def logs_records(location: store.Location, runs: Iterable[tuple[str, str]], selection: Selection) -> dict[str, Any]:
    """`records`; a line source read before is not parsed again, and a provider transcript whose lines are left out
    is read only when it changed or has lines that are not JSON."""
    known = _load_cache(location, "lines")
    cache: dict[str, Any] = dict(known)
    result = records(location, runs, selection, cache)
    _save_cache(location, "lines", known, cache)
    return result


# ------------------------------------------------------------------------------- read resources (usage-analysis.ts)

_DOCUMENT = re.compile(r"\.(?:md|mdx|txt|rst|adoc|pdf|docx)\Z", re.IGNORECASE)
_READER = re.compile(r"(?:[^\n\r  ]*/)?(?:cat|head|tail|sed|awk)\Z")
_TOKEN = re.compile(r"\"([^\"\n]*)\"|'([^'\n]*)'|([^" + _S + r";|&]+)|([;|&\n]+)")
_SHELL_PREFIX = re.compile(r"\A(?:/[^" + _S + r"]+/)?(?:zsh|bash|sh)[" + _S + r"]+-lc[" + _S + r"]+")
_ENV_PREFIX = re.compile(r"\A/usr/bin/env[" + _S + r"]+")
_READ_WORD = re.compile(r"(?<![A-Za-z0-9_])(?:cat|head|tail|sed|awk)(?![A-Za-z0-9_])")
_CACHED_SKILL = re.compile(r"plugins/cache/[^/" + _S + r"'\"]+/([^/" + _S + r"'\"]+)/[^/" + _S + r"'\"]+/skills/([^/" + _S + r"'\"]+)/SKILL\.md")
_SYSTEM_SKILL = re.compile(r"skills/\.system/([^/" + _S + r"'\"]+)/SKILL\.md")
_GENERIC_SKILL = re.compile(r"skills/([^/." + _S + r"'\"]+)/SKILL\.md")
_RUN_DOCUMENT = re.compile(r"(?:\.agent-factory/agent|projects/project-[a-f0-9]{32}/agents)/[^/" + _S + r"'\"]+/runs/"
                           r"[^/" + _S + r"'\"]+/(request|result)\.md(?![A-Za-z0-9_])")


def summarize_command(value: Any) -> str | None:
    """`events.ts` `summarizeCommand`: the command without its shell wrapper and quotes."""
    if not isinstance(value, str):
        return None
    summary = _js_trim(_SHELL_PREFIX.sub("", _ENV_PREFIX.sub("", value, count=1), count=1))
    if (summary.startswith('"') and summary.endswith('"')) or (summary.startswith("'") and summary.endswith("'")):
        summary = summary[1:-1]
    return _js_trim(summary) or None


def summarize_read_activity(value: Any) -> str | None:
    """`events.ts` `summarizeReadActivity`: the skills a read command opens, or the run document it reads."""
    if not isinstance(value, str) or not _READ_WORD.search(value):
        return None
    skills: list[str] = []
    for match in _CACHED_SKILL.finditer(value):
        name = f"{match.group(1)}:{match.group(2)}"
        if name not in skills:
            skills.append(name)
    for match in _SYSTEM_SKILL.finditer(value):
        if match.group(1) not in skills:
            skills.append(match.group(1))
    for match in _GENERIC_SKILL.finditer(value):
        name = match.group(1)
        if not any(skill == name or skill.endswith(f":{name}") for skill in skills):
            skills.append(name)
    if skills:
        return "Read Skill · " + ", ".join(skills)
    document_match = _RUN_DOCUMENT.search(value)
    if document_match:
        return "Read run request" if document_match.group(1) == "request" else "Read run result"
    return None


def document_operands(command: str) -> list[str]:
    """The document paths a shell command reads with cat, head, tail, sed or awk (observable reads, not use)."""
    command = summarize_command(command) or command
    if "<<" in command:
        return []
    paths: list[str] = []
    reading = False
    for token in _TOKEN.finditer(command):
        if token.group(4):
            reading = False
            continue
        value = next((group for group in token.group(1, 2, 3) if group is not None), "")
        if _READER.match(value):
            reading = True
            continue
        if reading and not value.startswith("-") and not re.search(r"[<>$`]", value) and _DOCUMENT.search(value):
            if value not in paths:
                paths.append(value)
    return paths


def _node_basename(path: str) -> str:
    stripped = path.rstrip("/")
    if not stripped:
        return ""
    return stripped.rsplit("/", 1)[-1]


def _node_dirname(path: str) -> str:
    if not path:
        return "."
    stripped = path.rstrip("/") or "/"
    if stripped == "/":
        return "/"
    head = stripped.rsplit("/", 1)[0] if "/" in stripped else "."
    if head == "" and stripped.startswith("/"):
        return "/"
    return head.rstrip("/") or ("/" if head.startswith("/") else head)


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            return _record(_json(value))
        except ValueError:
            return {}
    return _record(value)


def resource_events(content: str) -> tuple[list[dict[str, Any]], bool]:
    """`usage-analysis.ts` `resourceEvents`: the read skills and documents of the completed tool calls."""
    counted: dict[tuple[str, str, str], dict[str, Any]] = {}
    seen: set[str] = set()
    partial = False

    def add(name: str, kind: str, action: str) -> None:
        entry = counted.setdefault((kind, action, name), {"name": name, "kind": kind, "action": action, "count": 0})
        entry["count"] += 1

    def read(path: str) -> None:
        if _node_basename(path) == "SKILL.md":
            summary = summarize_read_activity("cat " + path)
            name = summary[len("Read Skill · "):] if summary and summary.startswith("Read Skill · ") else summary
            add(name or _node_basename(_node_dirname(path)), "skill", "read")
        elif _DOCUMENT.search(path):
            add(path, "document", "read")

    for line in re.split(r"\r?\n", content):
        if not _js_trim(line):
            continue
        try:
            event = _record(_json(line))
        except ValueError:
            partial = True
            continue
        item = _record(event.get("item"))
        status = item.get("status")
        exit_code = item.get("exit_code")
        if (event.get("type") != "item.completed" or (isinstance(status, str) and status in ("failed", "error"))
                or _record(item.get("result")).get("isError") is True or (_number(exit_code) and exit_code != 0)):
            continue
        item_id = _string(item.get("id"))
        if item_id:
            identity = json.dumps([item_id, item.get("type"), item.get("command"), item.get("tool"), item.get("arguments")],
                                  ensure_ascii=False)
            if identity in seen:
                continue
            seen.add(identity)
        if item.get("type") == "command_execution":
            for path in document_operands(_string(item.get("command")) or ""):
                read(path)
        elif item.get("type") == "mcp_tool_call":
            tool = re.split(r"[./]", _string(item.get("tool")) or "")[-1].lower()
            args = _arguments(item.get("arguments"))
            if tool == "skill" and _string(args.get("skill")):
                add(args["skill"], "skill", "invoke")
            elif tool in ("read", "read_file"):
                path = _string(args.get("file_path")) or _string(args.get("path"))
                if path:
                    read(path)
            elif tool in ("bash", "exec_command", "run_command"):
                for path in document_operands(_string(args.get("command")) or _string(args.get("cmd")) or ""):
                    read(path)
    return list(counted.values()), partial


def resources(directory: Path, cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """A run's read resources from its provider events; `cache` (stamp-keyed) skips unchanged files."""
    source = SOURCE_NAMES["events"]
    path = directory / source
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return {"source": source, "status": "missing"}
    except OSError as error:
        return {"source": source, "status": "error", "error": _error_text(error)}
    if not stat.S_ISREG(info.st_mode):
        return {"source": source, "status": "error", "error": UNSAFE}
    key, identity = f"{directory.parent.parent.name}/{directory.name}", _stamp(info)
    known = (cache or {}).get(key)
    if isinstance(known, dict) and known.get("stamp") == identity:
        return {"source": source, "status": "recorded", "resources": known["resources"], "partial": known["partial"]}
    try:
        data, info = _read(path)
    except FileNotFoundError:
        return {"source": source, "status": "missing"}
    except (OSError, Unsafe) as error:
        return {"source": source, "status": "error", "error": _error_text(error)}
    found, partial = resource_events(data.decode("utf-8", errors="replace"))
    if cache is not None:
        cache[key] = {"stamp": _stamp(info), "resources": found, "partial": partial}
    return {"source": source, "status": "recorded", "resources": found, "partial": partial}


# --------------------------------------------------------------------------------------------------------- records

class Selection:
    """The screen's filters as a pre-selection: keeps every line the screen's own filters could keep."""

    def __init__(self, *, search: str | None = None, event: str | None = None, errors_only: bool = False,
                 low_level: bool = False) -> None:
        self.search = search.lower() if search else None
        self.event = event.lower() if event else None
        self.errors_only = errors_only
        self.low_level = low_level

    @property
    def active(self) -> bool:
        """Whether a filter can leave a line out."""
        return bool(self.search or self.event or self.errors_only)

    def keeps(self, body: str, source: str, agent_id: str, run_id: str) -> bool:
        """Whether the screen's filters could show this record, from its text alone (no JSON parse).

        The screen matches the search against the record text, its event (the record's `event`, `type` or `stage`,
        else the source name) and the run's IDs, and the event filter against the event. An event written without
        escapes appears in the text as it is, so the text and the source name decide; a record whose event-like
        values hold escapes, or a search with a space (it could span two parts) or a sigma (its lower case depends
        on the next letter), is kept.
        """
        if self.errors_only and source != SOURCE_NAMES["trace-error"] and not _ERROR_HINT.search(body):
            return False
        if not (self.event or self.search):
            return True
        values = _EVENT_VALUES.findall(body)
        if any("\\" in value for value in values):
            return True
        if self.event and not any(self.event in value.lower() for value in [*values, source]):
            return False
        if self.search and not (any(mark in self.search for mark in (" ", "σ", "ς"))
                                or any(self.search in part.lower() for part in (body, source, agent_id, run_id))):
            return False
        return True


def _observations(trace: str) -> dict[int, dict[str, Any]]:
    """When each provider event arrived, by its byte offset in the events file (the trace's `provider.event`)."""
    found: dict[int, dict[str, Any]] = {}
    suffix = "/" + SOURCE_NAMES["events"]
    for line in trace.split("\n"):
        try:
            item = _record(_json(line))
        except ValueError:
            continue
        data = _record(item.get("data"))
        origin = _record(data.get("source"))
        path, offset = origin.get("path"), origin.get("offsetBytes")
        if item.get("event") != "provider.event" or not (isinstance(path, str) and path.endswith(suffix)) or not _number(offset):
            continue
        observed: dict[str, Any] = {}
        if isinstance(item.get("observedAt"), str):
            observed["at"] = item["observedAt"]
        if _number(data.get("observedItemDurationMs")):
            observed["durationMs"] = data["observedItemDurationMs"]
        found[offset] = observed
    return found


def _lines(entry: dict[str, Any], kind: str, content: str, selection: Selection, agent_id: str, run_id: str,
           observations: dict[int, dict[str, Any]], invalid: set[int] | None) -> list[list[Any]] | None:
    """The non-blank lines the screen can show. A line that is not JSON is always kept (the screen reports it), so
    leaving lines out needs to know which are not JSON: `invalid` when the cache knows the file, else every line is
    parsed once and the found ones are returned for the cache (None when no line could be left out)."""
    lines = content.split("\n")
    kept: list[dict[str, Any]] = []
    omit = kind in LOW_LEVEL and not selection.low_level
    filtered = selection.active
    found: list[list[Any]] | None = [] if (omit or filtered) and invalid is None else None
    offset = 0
    for index, line in enumerate(lines):
        start = offset
        offset += len(line.encode("utf-8", errors="surrogatepass")) + 1
        if not _js_trim(line):
            continue
        tail = index == len(lines) - 1 and not content.endswith("\n")
        valid: bool | None = None
        if found is not None:
            try:
                _json(line)
                valid = True
            except ValueError:
                valid = False
                found.append([index + 1, tail])
        elif invalid is not None:
            valid = index + 1 not in invalid
        if valid and (omit or (filtered and not selection.keeps(line, entry["source"], agent_id, run_id))):
            continue
        row: dict[str, Any] = {"line": index + 1, "text": line}
        if kind == "events" and start in observations:
            row["observed"] = observations[start]
        if tail:
            row["tail"] = True
        kept.append(row)
    entry["lines"] = kept
    if kind == "events":
        entry["completed"] = _completed(lines) if kept else []
    return found


def _completed(lines: list[str]) -> list[str]:
    """The IDs of the completed provider items (the screen shows their started events as low-level records)."""
    completed: list[str] = []
    for line in lines:
        if "completed" not in line and "\\u" not in line:
            continue
        try:
            item = _record(_json(line))
        except ValueError:
            continue
        inner = _record(item.get("item"))
        if item.get("type") == "item.completed" and isinstance(inner.get("id"), str):
            completed.append(inner["id"])
    return completed


def _omitted_wire(entry: dict[str, Any], directory: Path, cache: dict[str, Any], key: str) -> bool:
    """A provider transcript whose lines are left out, from the cache: only its non-JSON lines are read again.
    False when the cache does not know this file as it is (the caller then reads it)."""
    try:
        info = os.lstat(directory / entry["source"])
    except OSError:
        return False
    known = cache.get(key)
    if not stat.S_ISREG(info.st_mode) or not isinstance(known, dict) or known.get("stamp") != _stamp(info):
        return False
    invalid = known.get("invalid") or []
    lines: list[dict[str, Any]] = []
    if invalid:
        found = document(directory, entry["source"])
        if found["status"] != "recorded" or found["stamp"] != known["stamp"]:
            return False
        content = found["text"].split("\n")
        for number, tail in invalid:
            lines.append({"line": number, "text": content[number - 1], **({"tail": True} if tail else {})})
    entry.update({"status": "recorded", "modifiedAt": _iso(info.st_mtime_ns), "lines": lines})
    return True


def run_records(location: store.Location, agent_id: str, run_id: str, selection: Selection,
                cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """One run's log sources in the screen's order, pre-selected by `selection`."""
    result: dict[str, Any] = {"agentId": agent_id, "runId": run_id, "sources": []}
    try:
        directory = _run_directory(location, agent_id, run_id)
    except (OSError, Unsafe) as error:
        directory = None
        failure = _error_text(error)
    snapshots: list[str] = []
    if directory is not None:
        try:
            with os.scandir(directory) as entries:
                snapshots = [entry.name for entry in entries if SNAPSHOT.match(entry.name)]
        except FileNotFoundError:
            pass
        except OSError as error:
            result["snapshots"] = {"status": "error", "error": _error_text(error)}
    else:
        result["snapshots"] = {"status": "error", "error": failure}
    plan = [(name, kind, expected, rank) for rank, (name, kind, expected) in enumerate(SOURCES)]
    plan += [(name, "snapshot", "always", len(SOURCES)) for name in snapshots]
    # The trace is read once: for the arrival times of the provider events and as a source of its own.
    traced = document(directory, SOURCE_NAMES["trace"]) if directory is not None else None
    observations = _observations(traced["text"]) if traced and traced["status"] == "recorded" else {}
    for name, kind, expected, rank in plan:
        entry: dict[str, Any] = {"source": name, "record": kind, "rank": rank, "expected": expected}
        omit = kind in LOW_LEVEL and not selection.low_level
        key = f"{agent_id}/{run_id}/{name}"
        if omit and directory is not None and cache is not None and _omitted_wire(entry, directory, cache, key):
            result["sources"].append(entry)
            continue
        if directory is None:
            found = {"status": "error", "error": failure}
        else:
            found = traced if kind == "trace" and traced is not None else document(directory, name)
        entry["status"] = found["status"]
        if found["status"] != "recorded":
            if "error" in found:
                entry["error"] = found["error"]
            result["sources"].append(entry)
            continue
        content = found["text"]
        entry["modifiedAt"] = found["modifiedAt"]
        if name.endswith(".jsonl"):
            known = (cache or {}).get(key)
            invalid = ({number for number, _ in known["invalid"]}
                       if isinstance(known, dict) and known.get("stamp") == found["stamp"] else None)
            learned = _lines(entry, kind, content, selection, agent_id, run_id,
                             observations if kind == "events" else {}, invalid)
            if learned is not None and cache is not None:
                cache[key] = {"stamp": found["stamp"], "invalid": learned}
        else:
            value: Any = {}
            if name.endswith(".json"):
                try:
                    value = _json(content)
                except ValueError:
                    value = None
            if content and value is not None and not selection.keeps(content, name, agent_id, run_id):
                entry["omitted"] = True
            else:
                entry["text"] = content
        result["sources"].append(entry)
    return result


def records(location: store.Location, runs: Iterable[tuple[str, str]], selection: Selection,
            cache: dict[str, Any] | None = None) -> dict[str, Any]:
    _checked_root(location)
    return {"runs": [run_records(location, agent_id, run_id, selection, cache) for agent_id, run_id in runs]}


# -------------------------------------------------------------------------------------------------------- requests

def requests(location: store.Location, reference: str) -> dict[str, Any]:
    """The runs whose request records `Message reference: <reference>;` (a chat message's owner run)."""
    if not MANAGED_ID.match(reference):
        raise ValueError("invalid message reference")
    _checked_root(location)
    needle = f"Message reference: {reference};".encode("utf-8")
    found: list[dict[str, str]] = []
    for agent_id, ids in _runs(location):
        if isinstance(ids, str):
            continue
        for run_id in ids:
            try:
                data, _info = _read(location.agents_root / agent_id / "runs" / run_id / SOURCE_NAMES["request"])
            except (OSError, Unsafe):
                continue
            if needle in data:
                found.append({"agentId": agent_id, "runId": run_id})
    return {"runs": found}


__all__ = ["SOURCES", "Selection", "catalog", "logs_catalog", "logs_records", "document", "document_operands", "records", "requests", "resource_events",
           "resources", "summarize_command", "summarize_read_activity"]
