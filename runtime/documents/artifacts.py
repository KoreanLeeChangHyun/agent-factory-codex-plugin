"""Artifact records: versioned standalone deliverables under docs/artifact with their history in runtime storage.

Each version is its own file `docs/artifact/<domain>/<topic>__v<N>.<ext>`; an existing file is never replaced. The
record (title, type, versions with their authors, the source conversation, comments) lives in the project runtime
at `<runtime-root>/artifacts/<id>.json`, never in `docs/artifact/index.json`, which stays the migration catalog.
Files written straight into docs/artifact without a record are listed too, grouped by their `__vN` names.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from storage.artifacts import DOMAINS, artifact_output
from storage.errors import ContractError
from storage.files import atomic_write_json, ensure_directory, file_lock, find_project_anchor, reject_symlink, safe_read_json
from storage.team_messages import SCHEMA_VERSION, latest_state, new_id
from system.containment import now

ARTIFACT_ID = re.compile(r"art-[0-9]{8}T[0-9]{12}Z-[a-f0-9]{8}\Z")
COMMENT_ID = re.compile(r"cmt-[0-9]{8}T[0-9]{12}Z-[a-f0-9]{8}\Z")
FILE_ID = re.compile(r"file:(?P<domain>[a-z]+)/(?P<name>[^/\\]+)\Z")
VERSIONED = re.compile(r"(?P<topic>.+)__v(?P<number>[0-9]+)(?P<ext>\.[A-Za-z0-9]+)\Z")
CODE_EXTENSIONS = (".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".sh", ".css", ".go", ".rs", ".java", ".c", ".h",
                   ".cpp", ".rb", ".yaml", ".yml", ".toml", ".sql", ".kt", ".swift", ".php", ".lua", ".xml")
EXTENSIONS = {"html": (".html", ".htm"), "markdown": (".md",), "svg": (".svg",),
              "image": (".png", ".jpg", ".jpeg", ".gif", ".webp"), "diagram": (".json",),
              "data": (".csv", ".tsv", ".json"), "code": CODE_EXTENSIONS, "text": (".txt", ".log")}
TYPES = tuple(EXTENSIONS)
TEXT_TYPES = ("html", "markdown", "svg", "diagram", "data", "code", "text")
DEFAULT_DOMAIN = {"html": "interactive", "markdown": "output", "svg": "media", "image": "media", "diagram": "diagram",
                  "data": "data", "code": "software", "text": "output"}
DEFAULT_EXTENSION = {"html": ".html", "markdown": ".md", "svg": ".svg", "image": ".png", "diagram": ".json",
                     "data": ".csv", "text": ".txt"}
MAX_TITLE_CHARS = 200
MAX_COMMENT_CHARS = 8_000
MAX_EXCERPT_CHARS = 4_000
# Text content returned by `show --content`; larger text is opened from its file.
MAX_SHOWN_BYTES = 2 * 1024 * 1024


def directory(runtime_root: Path) -> Path:
    return runtime_root / "artifacts"


def artifact_root(project_root: Path) -> Path:
    return project_root / "docs" / "artifact"


def type_of(path: Path) -> str:
    """The display type of a file from its extension and domain; `file` when no viewer applies."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "diagram" if path.parent.name == "diagram" else "data"
    return next((kind for kind, suffixes in EXTENSIONS.items() if suffix in suffixes), "file")


def slug(value: str) -> str:
    text = re.sub(r"[^\w.-]+", "-", (value or "").strip().lower(), flags=re.UNICODE).strip("-._")
    text = re.sub(r"__+", "_", text)[:80].strip("-._")
    return text or "artifact"


def _stamp(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _relative(project_root: Path, path: Path) -> str:
    return path.relative_to(project_root).as_posix()


def _write_new(path: Path, content: bytes) -> None:
    """Write a new file; fail rather than replace one that exists (a link is atomic and refuses an existing name)."""
    reject_symlink(path.parent)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o644)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    except FileExistsError as error:
        raise ContractError("artifact_file_exists", f"{path.name} already exists; versions are never overwritten") from error
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


# --- identity -----------------------------------------------------------------------------------------------------

def author(identity: dict[str, Any] | None, agents_root: Path) -> dict[str, Any]:
    """Who writes: the calling run (owner = a Main session, helper = any other role) or the user outside a run."""
    if identity is None:
        return {"kind": "user"}
    kind = "owner" if identity.get("role") == "main" else "helper"
    return {"kind": kind, "agentId": identity.get("agentId"), "runId": identity.get("runId"),
            "provider": identity.get("provider"), "role": identity.get("role"), "ownerAgentId": owner_of(identity, agents_root)}


def owner_of(identity: dict[str, Any], agents_root: Path) -> str | None:
    """The owner chat a run belongs to: itself for a Main session, otherwise the nearest Main ancestor."""
    agent, role, parent = identity.get("agentId"), identity.get("role"), identity.get("parentAgentId")
    for _ in range(8):
        if role == "main" or not parent:
            return agent if role == "main" else (parent or None)
        directory_path = agents_root / parent
        state = latest_state(directory_path) if directory_path.is_dir() else None
        if state is None:
            return parent
        agent, role, parent = parent, state.get("role"), state.get("parentAgentId")
    return agent


# --- records ------------------------------------------------------------------------------------------------------

def _path(runtime_root: Path, artifact_id: str) -> Path:
    if not ARTIFACT_ID.fullmatch(artifact_id or ""):
        raise ContractError("artifact_id_invalid", "artifact id is invalid")
    return directory(runtime_root) / f"{artifact_id}.json"


def read_all(runtime_root: Path) -> list[dict[str, Any]]:
    root = directory(runtime_root)
    if not root.is_dir():
        return []
    reject_symlink(root)
    values = []
    for path in sorted(root.glob("art-*.json")):
        with contextlib.suppress(ContractError, OSError, ValueError):
            values.append(safe_read_json(path))
    return values


def find(runtime_root: Path, artifact_id: str) -> dict[str, Any]:
    path = _path(runtime_root, artifact_id)
    if not path.is_file():
        raise ContractError("artifact_not_found", f"no artifact {artifact_id}")
    return safe_read_json(path)


def _save(runtime_root: Path, value: dict[str, Any]) -> dict[str, Any]:
    value["updatedAt"] = now()
    atomic_write_json(_path(runtime_root, value["id"]), value)
    return value


@contextlib.contextmanager
def _locked(runtime_root: Path):
    root = directory(runtime_root)
    ensure_directory(root, find_project_anchor(root))
    with file_lock(root / ".lock"):
        yield


def _domain_directory(project_root: Path, domain: str) -> Path:
    if domain not in DOMAINS:
        raise ContractError("artifact_domain_invalid", f"domain is one of {', '.join(DOMAINS)}")
    folder = artifact_root(project_root) / domain
    if not folder.is_dir() or folder.is_symlink():
        raise ContractError("artifact_domain_missing", f"docs/artifact/{domain} does not exist; domains are never created here")
    return folder


def _claimed(runtime_root: Path) -> set[str]:
    return {version["path"] for record in read_all(runtime_root) for version in record.get("versions") or []}


def _free_topic(folder: Path, topic: str, extension: str, taken: set[str]) -> str:
    """A topic whose v1 file does not exist and that no other record or file series uses in this domain."""
    used = {match["topic"] for path in folder.iterdir() if (match := VERSIONED.fullmatch(path.name))}
    used |= {Path(path).name.rsplit("__v", 1)[0] for path in taken if Path(path).parent.name == folder.name}
    candidate, number = topic, 1
    while candidate in used or (folder / f"{candidate}__v1{extension}").exists():
        number += 1
        candidate = f"{topic}-{number}"
    return candidate


def _extension(kind: str, extension: str | None, source: Path | None, content: bytes | None) -> str:
    if extension:
        value = extension if extension.startswith(".") else f".{extension}"
    elif source is not None and source.suffix:
        value = source.suffix
    elif kind == "data" and content is not None and content.lstrip()[:1] in (b"{", b"["):
        value = ".json"
    elif kind in DEFAULT_EXTENSION:
        value = DEFAULT_EXTENSION[kind]
    else:
        raise ContractError("artifact_extension_required", f"--ext is required for a {kind} artifact")
    value = value.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", value):
        raise ContractError("artifact_extension_invalid", "extension is a dot and 1-10 letters or digits")
    if kind != "code" and value not in EXTENSIONS[kind]:
        raise ContractError("artifact_extension_invalid", f"a {kind} artifact uses {', '.join(EXTENSIONS[kind])}")
    return value


def _adoptable(project_root: Path, source: Path) -> Path | None:
    """An existing flat docs/artifact file that can become v1 as it is (no copy)."""
    try:
        resolved = source.resolve(strict=True)
        relative = resolved.relative_to(artifact_root(project_root).resolve())
    except (OSError, ValueError):
        return None
    if len(relative.parts) != 2 or relative.parts[0] not in DOMAINS or source.is_symlink() or not resolved.is_file():
        return None
    return resolved


def _version(project_root: Path, path: Path, content: bytes, writer: dict[str, Any], number: int,
             note: str | None, resolves: list[str]) -> dict[str, Any]:
    return {"version": number, "path": _relative(project_root, path), "author": writer, "createdAt": now(),
            "size": len(content), "sha256": _digest(content), **({"note": note} if note else {}),
            **({"resolves": resolves} if resolves else {})}


def create(runtime_root: Path, project_root: Path, writer: dict[str, Any], *, title: str, kind: str | None,
           domain: str | None, topic: str | None, extension: str | None, content: bytes | None,
           source: Path | None, note: str | None) -> dict[str, Any]:
    title = " ".join((title or "").split())
    if not title or len(title) > MAX_TITLE_CHARS:
        raise ContractError("artifact_title_invalid", f"title is one nonempty line of at most {MAX_TITLE_CHARS} characters")
    adopt = _adoptable(project_root, source) if source is not None else None
    if source is not None and content is None:
        try:
            content = source.read_bytes()
        except OSError as error:
            raise ContractError("artifact_source_unreadable", f"cannot read {source}") from error
    if content is None:
        raise ContractError("artifact_content_required", "give --content, --content-file or --from-file")
    kind = kind or (type_of(adopt or source) if (adopt or source) is not None else None)
    if kind not in TYPES:
        raise ContractError("artifact_type_required", f"--type is one of {', '.join(TYPES)}")
    with _locked(runtime_root):
        claimed = _claimed(runtime_root)
        if adopt is not None:
            relative = _relative(project_root, adopt)
            if relative in claimed:
                existing = next(r for r in read_all(runtime_root) if any(v["path"] == relative for v in r["versions"]))
                return {**existing, "adopted": False, "existing": True}
            path, number = adopt, int(m["number"]) if (m := VERSIONED.fullmatch(adopt.name)) else 1
            domain, topic_name = adopt.parent.name, m["topic"] if m else adopt.stem
        else:
            domain = domain or DEFAULT_DOMAIN[kind]
            folder = _domain_directory(project_root, domain)
            suffix = _extension(kind, extension, source, content)
            topic_name = _free_topic(folder, slug(topic or title), suffix, claimed)
            path, number = folder / f"{topic_name}__v1{suffix}", 1
            artifact_output(path, project_root, required=True)
            _write_new(path, content)
        stamp = now()
        record = {"schemaVersion": SCHEMA_VERSION, "kind": "artifact", "id": new_id("art"), "title": title, "type": kind,
                  "domain": domain, "topic": topic_name, "createdAt": stamp, "updatedAt": stamp,
                  "source": {key: writer.get(key) for key in ("kind", "agentId", "runId", "provider", "role", "ownerAgentId")
                             if writer.get(key)},
                  "versions": [_version(project_root, path, content, writer, number, note, [])], "comments": []}
        return _save(runtime_root, record)


def update(runtime_root: Path, project_root: Path, writer: dict[str, Any], artifact_id: str, *, content: bytes | None,
           source: Path | None, note: str | None, resolves: list[str]) -> dict[str, Any]:
    if source is not None and content is None:
        try:
            content = source.read_bytes()
        except OSError as error:
            raise ContractError("artifact_source_unreadable", f"cannot read {source}") from error
    if content is None:
        raise ContractError("artifact_content_required", "give --content, --content-file or --from-file")
    with _locked(runtime_root):
        record = find(runtime_root, artifact_id)
        comments = {comment["id"]: comment for comment in record.get("comments") or []}
        unknown = [item for item in resolves if item not in comments]
        if unknown:
            raise ContractError("artifact_comment_not_found", f"no comment {', '.join(unknown)} on {artifact_id}")
        latest = record["versions"][-1]
        if latest.get("sha256") == _digest(content) and not resolves:
            return {**record, "unchanged": True}
        folder = _domain_directory(project_root, record["domain"])
        suffix = Path(latest["path"]).suffix
        if record["type"] == "image" and source is not None and source.suffix.lower() in EXTENSIONS["image"]:
            suffix = source.suffix.lower()
        number = max(int(v["version"]) for v in record["versions"]) + 1
        while any((folder / f"{record['topic']}__v{number}{ext}").exists() for ext in {suffix, Path(latest["path"]).suffix}):
            number += 1
        path = folder / f"{record['topic']}__v{number}{suffix}"
        artifact_output(path, project_root, required=True)
        _write_new(path, content)
        version = _version(project_root, path, content, writer, number, note, resolves)
        record["versions"].append(version)
        for item in resolves:
            comments[item].update(status="resolved", resolvedAt=version["createdAt"],
                                  resolvedBy={"version": number, "author": writer})
        return _save(runtime_root, record)


def comment(runtime_root: Path, writer: dict[str, Any], artifact_id: str, *, version: int | None, text: str,
            excerpt: str | None, selector: str | None) -> dict[str, Any]:
    text = (text or "").strip()
    if not text or len(text) > MAX_COMMENT_CHARS:
        raise ContractError("artifact_comment_invalid", f"comment text is required and at most {MAX_COMMENT_CHARS} characters")
    with _locked(runtime_root):
        record = find(runtime_root, artifact_id)
        numbers = [int(v["version"]) for v in record["versions"]]
        chosen = numbers[-1] if version is None else version
        if chosen not in numbers:
            raise ContractError("artifact_version_not_found", f"{artifact_id} has versions {numbers}")
        value = {"id": new_id("cmt"), "version": chosen, "text": text, "author": writer, "createdAt": now(), "status": "open",
                 **({"excerpt": excerpt.strip()[:MAX_EXCERPT_CHARS]} if excerpt and excerpt.strip() else {}),
                 **({"selector": selector[:500]} if selector else {})}
        record.setdefault("comments", []).append(value)
        _save(runtime_root, record)
    return {"artifact": record, "comment": value, "ownerAgentId": (record.get("source") or {}).get("ownerAgentId"),
            "request": request_text(record, value)}


def resolve(runtime_root: Path, writer: dict[str, Any], artifact_id: str, comment_id: str, reopen: bool = False) -> dict[str, Any]:
    if not COMMENT_ID.fullmatch(comment_id or ""):
        raise ContractError("artifact_comment_id_invalid", "comment id is invalid")
    with _locked(runtime_root):
        record = find(runtime_root, artifact_id)
        target = next((c for c in record.get("comments") or [] if c["id"] == comment_id), None)
        if target is None:
            raise ContractError("artifact_comment_not_found", f"no comment {comment_id} on {artifact_id}")
        if reopen:
            target.update(status="open")
            target.pop("resolvedAt", None)
            target.pop("resolvedBy", None)
        else:
            target.update(status="resolved", resolvedAt=now(), resolvedBy={"author": writer})
        return _save(runtime_root, record)


def request_text(record: dict[str, Any], value: dict[str, Any]) -> str:
    """The request the owner of the source conversation receives for one comment."""
    lines = [f"아티팩트 의견: {record['title']} (`{record['id']}`, v{value['version']})"]
    if value.get("excerpt"):
        lines += ["", "고른 부분:", *[f"> {line}" for line in value["excerpt"].splitlines()[:40]]]
    lines += ["", f"의견: {value['text']}", "",
              f"이 의견을 반영해 `artifact_update`로 새 버전을 만들어 주세요 (id `{record['id']}`, "
              f"resolves `{value['id']}`). 명령: `artifact.py update --id {record['id']} --resolves {value['id']} ...`"]
    return "\n".join(lines)


# --- plain files and listing --------------------------------------------------------------------------------------

def _plain_entries(project_root: Path, claimed: set[str]) -> list[dict[str, Any]]:
    """docs/artifact files no record owns, one entry per `<topic>__vN.<ext>` series or single file."""
    root, series = artifact_root(project_root), {}
    if not root.is_dir() or root.is_symlink():
        return []
    for domain in DOMAINS:
        folder = root / domain
        if not folder.is_dir() or folder.is_symlink():
            continue
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
                    continue
                relative = f"docs/artifact/{domain}/{entry.name}"
                if relative in claimed:
                    continue
                match = VERSIONED.fullmatch(entry.name)
                key = (domain, f"{match['topic']}{match['ext']}" if match else entry.name)
                stat = entry.stat(follow_symlinks=False)
                series.setdefault(key, []).append({"version": int(match["number"]) if match else 1, "path": relative,
                                                   "size": stat.st_size, "mtime": stat.st_mtime})
    values = []
    for (domain, name), versions in series.items():
        versions.sort(key=lambda item: item["version"])
        latest = max(versions, key=lambda item: item["mtime"])
        stamp = datetime.fromtimestamp(latest["mtime"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        path = Path(versions[-1]["path"])
        values.append({"id": f"file:{domain}/{name}", "kind": "file", "title": name, "type": type_of(path),
                       "domain": domain, "updatedAt": stamp, "source": {},
                       "versions": [{"version": item["version"], "path": item["path"], "size": item["size"],
                                     "createdAt": datetime.fromtimestamp(item["mtime"], timezone.utc).strftime(
                                         "%Y-%m-%dT%H:%M:%S.%fZ"), "author": {"kind": "file"}} for item in versions],
                       "comments": []})
    return values


def summary(value: dict[str, Any]) -> dict[str, Any]:
    latest = value["versions"][-1]
    return {"id": value["id"], "kind": value.get("kind", "artifact"), "title": value["title"], "type": value["type"],
            "domain": value["domain"], "updatedAt": value.get("updatedAt"), "createdAt": value.get("createdAt"),
            "source": value.get("source") or {}, "versionCount": len(value["versions"]),
            "latest": {"version": latest["version"], "path": latest["path"], "author": latest.get("author") or {}},
            "openComments": sum(1 for c in value.get("comments") or [] if c.get("status") == "open")}


def listing(runtime_root: Path, project_root: Path, *, query: str | None = None, kind: str | None = None,
            domain: str | None = None, agent: str | None = None, records_only: bool = False,
            limit: int | None = None) -> dict[str, Any]:
    records = read_all(runtime_root)
    claimed = {version["path"] for record in records for version in record.get("versions") or []}
    values = [summary(record) for record in records if record.get("versions")]
    if not records_only:
        values += [summary(entry) for entry in _plain_entries(project_root, claimed)]
    words = [word for word in (query or "").lower().split() if word]

    def keep(item: dict[str, Any]) -> bool:
        if kind and item["type"] != kind or domain and item["domain"] != domain:
            return False
        if agent and agent not in (item["source"].get("agentId"), item["source"].get("ownerAgentId")):
            return False
        haystack = " ".join([item["title"], item["id"], item["latest"]["path"], item["type"], item["domain"]]).lower()
        return all(word in haystack for word in words)

    values = sorted((item for item in values if keep(item)), key=lambda item: item.get("updatedAt") or "", reverse=True)
    total = len(values)
    return {"artifacts": values if limit is None else values[:max(0, limit)], "total": total,
            "records": sum(1 for item in values if item["kind"] == "artifact")}


def entry(runtime_root: Path, project_root: Path, artifact_id: str) -> dict[str, Any]:
    """A record, or a plain docs/artifact file series addressed as `file:<domain>/<name>`."""
    match = FILE_ID.fullmatch(artifact_id or "")
    if match is None:
        return find(runtime_root, artifact_id)
    if match["domain"] not in DOMAINS:
        raise ContractError("artifact_domain_invalid", f"domain is one of {', '.join(DOMAINS)}")
    claimed = _claimed(runtime_root)
    for value in _plain_entries(project_root, claimed):
        if value["id"] == artifact_id:
            return value
    raise ContractError("artifact_not_found", f"no artifact file {artifact_id}")


def version_of(value: dict[str, Any], number: int | None) -> dict[str, Any]:
    if number is None:
        return value["versions"][-1]
    chosen = next((v for v in value["versions"] if int(v["version"]) == number), None)
    if chosen is None:
        raise ContractError("artifact_version_not_found", f"{value['id']} has versions {[v['version'] for v in value['versions']]}")
    return chosen


def read_version(project_root: Path, version: dict[str, Any]) -> Path:
    path = project_root / version["path"]
    try:
        relative = path.resolve(strict=True).relative_to(artifact_root(project_root).resolve())
    except (OSError, ValueError) as error:
        raise ContractError("artifact_file_missing", f"{version['path']} is missing") from error
    if len(relative.parts) != 2 or path.is_symlink():
        raise ContractError("artifact_file_invalid", f"{version['path']} is not a flat artifact file")
    return path


def adopt(runtime_root: Path, project_root: Path, writer: dict[str, Any], artifact_id: str) -> str:
    """The record id for an artifact id; a plain file series gets a record first, keeping every file as a version."""
    if FILE_ID.fullmatch(artifact_id or "") is None:
        return artifact_id
    plain = entry(runtime_root, project_root, artifact_id)
    with _locked(runtime_root):
        claimed = _claimed(runtime_root)
        if any(version["path"] in claimed for version in plain["versions"]):
            raise ContractError("artifact_adopt_conflict", f"{artifact_id} changed while it was being recorded; list again")
        first = Path(plain["versions"][0]["path"])
        match = VERSIONED.fullmatch(first.name)
        versions = []
        for item in plain["versions"]:
            content = read_version(project_root, item).read_bytes()
            versions.append({"version": item["version"], "path": item["path"], "author": {"kind": "file"},
                             "createdAt": item["createdAt"], "size": len(content), "sha256": _digest(content)})
        stamp = now()
        record = {"schemaVersion": SCHEMA_VERSION, "kind": "artifact", "id": new_id("art"), "title": plain["title"],
                  "type": plain["type"], "domain": plain["domain"], "topic": match["topic"] if match else first.stem,
                  "createdAt": stamp, "updatedAt": stamp, "source": {key: writer.get(key) for key in
                  ("kind", "agentId", "runId", "provider", "role", "ownerAgentId") if writer.get(key)},
                  "adoptedFrom": artifact_id, "versions": versions, "comments": []}
        if record["type"] == "file":
            raise ContractError("artifact_type_unsupported", f"{first.suffix or first.name} files have no viewer or editor")
        return _save(runtime_root, record)["id"]


def show(runtime_root: Path, project_root: Path, artifact_id: str, number: int | None, with_content: bool) -> dict[str, Any]:
    value = entry(runtime_root, project_root, artifact_id)
    version = version_of(value, number)
    path = read_version(project_root, version)
    result = {"artifact": value, "version": version, "absolutePath": str(path)}
    if with_content and value["type"] in TEXT_TYPES:
        content = path.read_bytes()
        result["truncated"] = len(content) > MAX_SHOWN_BYTES
        result["content"] = content[:MAX_SHOWN_BYTES].decode("utf-8", errors="replace")
    return result


def export(runtime_root: Path, project_root: Path, artifact_id: str, number: int | None, output: Path) -> dict[str, Any]:
    value = entry(runtime_root, project_root, artifact_id)
    version = version_of(value, number)
    content = read_version(project_root, version).read_bytes()
    target = output if output.is_absolute() else project_root / output
    target = artifact_output(target, project_root)
    if not target.parent.is_dir():
        raise ContractError("artifact_export_parent_missing", f"{target.parent} does not exist")
    _write_new(target, content)
    return {"artifactId": value["id"], "version": version["version"], "output": str(target), "size": len(content)}
