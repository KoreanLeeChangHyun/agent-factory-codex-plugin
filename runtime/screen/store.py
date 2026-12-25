"""Atomic, revision-checked writes of one screen snapshot file.

A snapshot is replaced through a temporary file and a rename (`storage.files.atomic_write_json`), so a reader sees
the old or the new document, never a part. The write is not synced to the disk first (performance D1): a snapshot is
derived, and one a crash left unreadable is rebuilt (`read` gives None, `stale` is then true). Each file has a lock; a
writer builds and writes under it, so the last writer has read the newest state, and `revision` grows by one per write.
A writer that read the file at an older revision (`expected_revision`) is refused with `screen_revision_stale` and the
file is left as it is. A project-wide snapshot a rebuild finds unchanged is not written again (`unchanged`).

The record indexes at the end (`RecordIndex`) keep facts read from run and session records for the list commands.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from contracts import screen as contract
from runs import trace
from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import atomic_write, atomic_write_json, ensure_directory, file_lock, find_project_anchor, reject_symlink


@dataclass(frozen=True)
class Location:
    """One registered project's runtime directories."""
    project_root: Path
    runtime_root: Path
    agents_root: Path
    project_id: str
    home: Path

    @property
    def screen_root(self) -> Path:
        return self.runtime_root / contract.DIRECTORY

    def path(self, kind: str, agent_id: str | None = None, run_id: str | None = None) -> Path:
        return self.screen_root / contract.relative_path(kind, agent_id, run_id)


def locate(project_root) -> Location:
    binding = runtime_paths.resolve(project_root)
    runtime_paths.require_ready(binding)
    if not binding.get("registered"):
        raise ContractError("project_uninitialized", "project has no registered runtime; use exec.py init")
    return Location(Path(binding["projectRoot"]), Path(binding["runtimeRoot"]), Path(binding["agentsRoot"]),
                    binding["projectId"], Path(binding["home"]))


def timestamp(value: datetime | None = None) -> str:
    value = value or datetime.now(timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def plugin_version() -> str | None:
    return trace.resource().get("serviceVersion")


def header(location: Location, kind: str, revision: int, *, fresh: bool, generated: datetime | None = None) -> dict[str, Any]:
    generated = generated or datetime.now(timezone.utc)
    seconds = contract.FRESH_SECONDS.get(kind)
    return {"kind": kind, "schemaVersion": contract.SCHEMA_VERSIONS[kind], "revision": revision,
            "generatedAt": timestamp(generated),
            "freshUntil": timestamp(generated + timedelta(seconds=seconds)) if fresh and seconds else None,
            "pluginVersion": plugin_version(), "projectId": location.project_id,
            **({"features": list(contract.FEATURES[kind])} if kind in contract.FEATURES else {})}


def read(path: Path) -> dict[str, Any] | None:
    """The current snapshot, or None when it is missing or unreadable (it is then rebuilt)."""
    try:
        reject_symlink(path)
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, ContractError):
        return None
    return value if isinstance(value, dict) else None


def revision_of(document: dict[str, Any] | None) -> int:
    value = (document or {}).get("revision")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def lock_path(location: Location, path: Path) -> Path:
    relative = path.relative_to(location.screen_root).as_posix().replace("/", "__")
    return location.screen_root / ".locks" / f"{relative}.lock"


@contextlib.contextmanager
def locked(location: Location, path: Path) -> Iterator[None]:
    lock = lock_path(location, path)
    ensure_directory(lock.parent, find_project_anchor(lock.parent))
    with file_lock(lock):
        yield


def same_json(left: Any, right: Any) -> bool:
    """Equal as JSON text: `==` alone takes `1` for `true` and `1` for `1.0`."""
    return left == right and json.dumps(left, ensure_ascii=False, sort_keys=True, separators=(",", ":")) \
        == json.dumps(right, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# The header fields a kept snapshot must share with a rewrite. `pluginVersion` is not one (performance H, 2026-12-08): it
# names the writer, not the content. After a release is applied, workers and loop drivers of the earlier plugin keep
# publishing beside the new one, and a writer that rewrote whatever another version wrote last rewrote the whole
# 9 MB task list and 0.9 MB project snapshot at every turn. A snapshot whose kind, schema, project, contract parts
# (`features`) and body are what this plugin would write stays as it is, still naming the plugin that wrote it.
SAME_HEADER = ("kind", "schemaVersion", "projectId", "features")
# Body fields a rebuild does not rewrite a snapshot for (performance H): the background jobs' last outcomes change at
# every job (several times a minute) and are published in the project snapshot's companion file
# (`screen/project-background.json`, `screen.project.publish_background`). The project snapshot still carries them as
# of its last write, for a reader that does not read the companion.
COMPANION_FIELDS = {"project": ("background",)}


def comparable(kind: str, body: dict[str, Any]) -> dict[str, Any]:
    """The body without the fields a rebuild is not written for (`COMPANION_FIELDS`)."""
    skipped = COMPANION_FIELDS.get(kind, ())
    return {name: value for name, value in body.items() if name not in skipped} if skipped else body


def same_header(location: Location, kind: str, shown: dict[str, Any]) -> bool:
    expected = header(location, kind, revision_of(shown), fresh=False)
    return all(shown.get(name) == expected.get(name) for name in SAME_HEADER)


def unchanged(location: Location, kind: str, shown: dict[str, Any] | None, body: dict[str, Any], fresh: bool,
              now: datetime | None = None) -> bool:
    """Whether the published snapshot already says what a rewrite would (performance D1, 2026-12-08): same body apart
    from its companion fields (`COMPANION_FIELDS`), same header apart from `revision`, `generatedAt` and the writer's
    `pluginVersion` (`SAME_HEADER`), current, and, when its content can change by itself, at least half its fresh window
    left. The project-wide snapshots are rebuilt after every followed state write (several per second while runs work),
    so only a changed list is written and the extension reads it again."""
    if kind not in KEEP_UNCHANGED or shown is None or stale(shown, now):
        return False
    if not same_header(location, kind, shown):
        return False
    seconds = contract.FRESH_SECONDS.get(kind)
    until = parse_timestamp(shown.get("freshUntil"))
    if fresh and seconds:
        if until is None or until - (now or datetime.now(timezone.utc)) < timedelta(seconds=seconds / 2):
            return False
    elif shown.get("freshUntil") is not None:
        return False
    published = {name: value for name, value in shown.items() if name not in contract.HEADER and name != "features"}
    return same_json(comparable(kind, published), comparable(kind, body))


# The project-wide snapshots kept as they are when a rebuild finds the same content (`unchanged`). An agent snapshot is
# always rewritten: its revision tells the extension that what `screen.py runs` printed about the agent is still current.
# The task list keeps its own rule (`screen.tasks.publish`: its runs' changing fields go to `tasks-live.json`).
KEEP_UNCHANGED = frozenset({"project", "tasks", "catalog"})


def write(location: Location, kind: str, path: Path, build: Callable[[], tuple[dict[str, Any], bool]], *,
          expected_revision: int | None = None) -> dict[str, Any]:
    """Build and write one snapshot under its lock; `build` returns the body and whether it can change by itself.

    A project-wide snapshot whose content a rebuild leaves as it is (`unchanged`) is not written again: the published
    document is returned with `unchanged` set on the returned copy only."""
    with locked(location, path):
        shown = read(path) if kind in KEEP_UNCHANGED else None
        current = revision_of(shown if kind in KEEP_UNCHANGED else read(path))
        if expected_revision is not None and expected_revision != current:
            raise ContractError("screen_revision_stale",
                                f"snapshot is at revision {current}, not the expected {expected_revision}")
        body, fresh = build()
        if unchanged(location, kind, shown, body, fresh):
            return {**shown, "unchanged": True}
        return put(location, kind, path, body, fresh, current + 1)


def put(location: Location, kind: str, path: Path, body: dict[str, Any], fresh: bool, revision: int) -> dict[str, Any]:
    """Check and write one snapshot document at `revision`; the caller holds the file's lock (`locked`)."""
    document = {**body, **header(location, kind, revision, fresh=fresh)}
    errors = contract.validate(document)
    if errors:
        raise ContractError("screen_contract_invalid", "; ".join(errors))
    ensure_directory(path.parent, find_project_anchor(path.parent))
    atomic_write_json(path, document, durable=False)  # Derived: rebuilt when unreadable (`read`).
    return document


def stale(document: dict[str, Any] | None, now: datetime | None = None) -> bool:
    """Missing, of another schema version, without a feature this plugin writes (an older plugin wrote it), or past
    its freshUntil."""
    if document is None or contract.compatibility(document) != "current" or contract.missing_features(document):
        return True
    until = parse_timestamp(document.get("freshUntil"))
    return until is not None and (now or datetime.now(timezone.utc)) > until


# ------------------------------------------------------------------------------------------------- record indexes
# Change-keyed indexes of facts read from run and session records (performance D1, 2026-12-08).
#
# `screen.py sessions` and `screen.py find-runs` read the same records on every call: every agent's `session.json` (to find
# the Main sessions), the first run states of each Main conversation, and every run's request and state while a message
# reference is searched. The extension calls them every few seconds, so the facts they derive are kept beside the screen
# snapshots (`screen/.sessions-index.json`, `screen/.request-index.json`, like `.run-logs-cache.json`) with the identity of
# each file they were read from, and only records that changed are read again.
#
# An index is a hint, never state:
# - An entry is used only when every file it was derived from has the same `file_stamp` (type, inode, size, modification and
#   change times) as when it was read, and was last changed well before that read (`RACY_NS`): a change within the same
#   file-time tick as the read cannot leave an unchanged stamp behind.
# - The whole index is dropped when what the readers depend on besides the files changes (`index_context`: the project binding
#   and the migration and relocation records `storage.paths.project_json` applies to every read).
# - A missing, unreadable or foreign index is rebuilt; one that cannot be written is derived again on the next call.

INDEX_SCHEMA_VERSION = 1
# A file changed less than this before its facts were read is read again next time (file times are coarser than the
# clock that dates the read).
RACY_NS = 2_000_000_000


def file_stamp(path: Path) -> list[int] | None:
    """The file's identity as `lstat` gives it; None when it does not exist. Other errors propagate."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def settled(found: list[int] | None, at: int) -> bool:
    """Whether a file with this stamp was last changed well before `at` (or did not exist)."""
    return found is None or max(found[4], found[5]) < at - RACY_NS


def listing(names: Iterable[str]) -> str:
    """A digest of a directory listing, so an index entry knows the run folders it was derived from."""
    return hashlib.sha256("\n".join(names).encode("utf-8", errors="surrogatepass")).hexdigest()


def run_folders(runs: Path) -> list[str]:
    """The run folder names of one agent, sorted (no link, no file): `Path.iterdir` with `is_dir() and not
    is_symlink()`, without two `stat` calls per run."""
    with os.scandir(runs) as entries:
        return sorted(entry.name for entry in entries if entry.is_dir(follow_symlinks=False))


def index_context(location: Location) -> str:
    """What every indexed fact depends on besides its own files."""
    runtime = location.runtime_root
    stamps = {name: file_stamp(runtime / name) for name in ("migration.json", "migration-pending.json", "relocation.json")}
    binding = runtime_paths.resolve(location.project_root)
    return json.dumps({"binding": binding, "records": stamps, "agentsRoot": str(location.agents_root)},
                      sort_keys=True, default=str)


def index_chain_safe(location: Location) -> bool:
    """No link from the filesystem root to the agents folder: the stamps below it name the files the readers open."""
    try:
        runtime_paths.inspect(location.agents_root)
    except (OSError, ValueError):
        return False
    return True


class RecordIndex:
    """One named index for one call: `load` the known entries, `keep` the ones this call derived or confirmed, `save`."""

    def __init__(self, location: Location, name: str):
        self.location, self.path = location, location.screen_root / name
        self.at = time.time_ns()
        try:
            self.context = index_context(location)
        except (OSError, ValueError, ContractError):
            self.context = None
        self.known: dict[str, Any] = {}
        if self.context is not None:
            try:
                reject_symlink(self.path)
                value = json.loads(self.path.read_bytes().decode("utf-8"))
            except (ContractError, OSError, ValueError):
                value = None
            if isinstance(value, dict) and value.get("schemaVersion") == INDEX_SCHEMA_VERSION \
                    and value.get("context") == self.context and isinstance(value.get("entries"), dict):
                self.known = value["entries"]
        self.kept: dict[str, Any] = {}

    @property
    def usable(self) -> bool:
        return self.context is not None

    def entry(self, key: str) -> dict[str, Any] | None:
        found = self.known.get(key)
        return found if isinstance(found, dict) else None

    def keep(self, key: str, entry: dict[str, Any], stamps: Iterable[list[int] | None]) -> None:
        """Keep an entry for the next call when every file it came from had settled before it was read."""
        at = entry.get("at")
        if isinstance(at, int) and all(settled(found, at) for found in stamps):
            self.kept[key] = entry

    def save(self, *, prune: bool = True) -> None:
        """Write the index when it changed; without `prune` the entries this call did not look at stay."""
        if self.context is None:
            return
        entries = self.kept if prune else {**self.known, **self.kept}
        if entries == self.known:
            return
        try:
            with locked(self.location, self.path):
                atomic_write(self.path, json.dumps({"schemaVersion": INDEX_SCHEMA_VERSION, "context": self.context,
                                                    "entries": entries}, ensure_ascii=False,
                                                   separators=(",", ":")).encode("utf-8"), durable=False)
        except (ContractError, OSError, ValueError):
            pass  # The read itself succeeded; the next call derives the facts again.


# ------------------------------------------------------------------------------------------------ snapshot headers
# `screen.py refresh` decides from each snapshot's header (kind, schema version, features, freshUntil) whether to
# rebuild it. Reading that header meant parsing the whole file: the task list is about 10 MB and the project snapshot
# about 1 MB on a long-lived project, so a refresh that rebuilt nothing spent most of its time parsing them. The header
# fields are kept in `screen/.snapshot-headers.json`, a `RecordIndex` keyed by each snapshot's `file_stamp`, and a
# snapshot is parsed again only when its file changed. Rebuilds still read and write the whole documents.

HEADER_INDEX = ".snapshot-headers.json"
HEADER_FIELDS = ("kind", "schemaVersion", "revision", "generatedAt", "freshUntil", "pluginVersion", "projectId",
                 "features")


class SnapshotHeaders:
    """The header fields of snapshot files for one call; `read(path)` gives what `read(path)` would give for them."""

    def __init__(self, location: Location):
        self.location = location
        self.index = RecordIndex(location, HEADER_INDEX)

    def read(self, path: Path) -> dict[str, Any] | None:
        """The snapshot's header fields, or None when `read` gives None (missing, unreadable, link)."""
        if not self.index.usable:
            return _header(read(path))
        key = path.relative_to(self.location.screen_root).as_posix()
        before = file_stamp(path)
        if before is None:
            return None
        entry = self.index.entry(key)
        if entry is not None and entry.get("stamp") == before and "header" in entry:
            header = entry["header"]
            if header is None or isinstance(header, dict):
                self.index.keep(key, entry, [before])
                return header
        at = time.time_ns()
        header = _header(read(path))
        if file_stamp(path) == before:
            self.index.keep(key, {"at": at, "stamp": before, "header": header}, [before])
        return header

    def save(self) -> None:
        """Write the index; entries of snapshots this call did not look at stay while their file exists."""
        for key, entry in self.index.known.items():
            if key not in self.index.kept and isinstance(entry, dict) \
                    and file_stamp(self.location.screen_root / key) is not None:
                self.index.kept[key] = entry
        self.index.save()


def _header(document: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if document is None else {name: document[name] for name in HEADER_FIELDS if name in document}
