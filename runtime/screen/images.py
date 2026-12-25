"""Generated images of one finished run, for the `history` snapshot (refactoring unit E4, feature T8).

The same rules the extension applied when it read run files itself (`generated-images.ts`): only provider-owned
image-generation items count, never user text or a read-image tool; an image is inline base64 data or a saved file
inside the run's working directory, the run directory or Codex's `generated_images`; anything else, and a generation
that never completed, is a visible failure. A ready image carries its data URL and SHA-256 digest.

The extension still reads live runs' images itself until unit E3 moves the live events to snapshots.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

FORMATS = ("image/png", "image/jpeg", "image/gif", "image/webp")
NATIVE_TYPES = ("imageGeneration", "image_generation", "image_generation_call")
CONNECTED_TOOL = re.compile(r"(?:^|[/_])(?:imagegen|image_gen|generate_image|image_generation)(?:$|[/_])")
DATA_PREFIX = re.compile(r"^data:image/(?:png|jpeg|gif|webp);base64,")
BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}\Z")


def _signature(content: bytes, media_type: str) -> bool:
    if media_type == "image/png":
        return content[:8] == bytes([137, 80, 78, 71, 13, 10, 26, 10])
    if media_type == "image/jpeg":
        return len(content) >= 3 and content[:3] == b"\xff\xd8\xff"
    if media_type == "image/gif":
        return content[:6] in (b"GIF87a", b"GIF89a")
    if media_type == "image/webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


def _from_bytes(image_id: str, content: bytes) -> dict[str, Any] | None:
    mime = next((media for media in FORMATS if _signature(content, media)), None)
    if mime is None:
        return None
    return {"id": image_id, "phase": "ready", "src": f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}",
            "digest": hashlib.sha256(content).hexdigest()}


def _decode(payload: str) -> bytes:
    # Node's Buffer.from(…, "base64") accepts missing padding and ignores an incomplete last character.
    body = payload.rstrip("=")
    if len(body) % 4 == 1:
        body = body[:-1]
    return base64.b64decode(body + "=" * (-len(body) % 4))


def _from_base64(image_id: str, value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value:
        return None
    payload = DATA_PREFIX.sub("", value, count=1)
    if not BASE64.match(payload):
        return None
    try:
        return _from_bytes(image_id, _decode(payload))
    except (binascii.Error, ValueError):
        return None


def _record(value: Any) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _saved_file(image_id: str, saved: str, root: Path, run_directory: Path) -> dict[str, Any]:
    try:
        target = Path(unquote(urlparse(saved).path)) if saved.startswith("file:") else root / saved
        path = Path(os.path.realpath(target, strict=True))
        codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "generated_images"
        for allowed in (root, run_directory, codex):
            try:
                canonical = Path(os.path.realpath(allowed, strict=True))
            except OSError:
                continue
            if path == canonical or canonical in path.parents:
                return _from_bytes(image_id, path.read_bytes()) or {"id": image_id, "phase": "failed"}
    except (OSError, ValueError):
        pass  # Missing or inaccessible output stays a visible failure.
    return {"id": image_id, "phase": "failed"}


def from_event(event: dict[str, Any], root: Path, run_directory: Path) -> list[dict[str, Any]]:
    """The images one provider event reports (`generatedImages` of the extension)."""
    if event.get("type") not in ("item.started", "item.completed"):
        return []
    item = _record(event.get("item"))
    if not item or not isinstance(item.get("id"), str) or not item["id"]:
        return []
    native = str(item.get("type")) in NATIVE_TYPES
    tool = "/".join(value for value in (item.get("server"), item.get("tool")) if isinstance(value, str))
    connected = item.get("type") == "mcp_tool_call" and bool(CONNECTED_TOOL.search(tool))
    if not native and not connected:
        return []
    image_id = item["id"]
    if event["type"] == "item.started":
        return [{"id": image_id, "phase": "generating"}]
    result = _record(item.get("result"))
    if item.get("status") in ("failed", "declined") or item.get("error") or (result or {}).get("isError") is True:
        return [{"id": image_id, "phase": "failed"}]
    inline = _from_base64(image_id, item.get("result")) or _from_base64(image_id, (result or {}).get("image_url"))
    if inline:
        return [inline]
    content = (result or {}).get("content")
    if isinstance(content, list):
        found = [value for value in content if (_record(value) or {}).get("type") == "image"]
        if found:
            return [_from_base64(f"{image_id}:{index}" if index else image_id, value.get("data"))
                    or {"id": f"{image_id}:{index}" if index else image_id, "phase": "failed"}
                    for index, value in enumerate(found)]
    if native and isinstance(item.get("savedPath"), str):
        return [_saved_file(image_id, item["savedPath"], root, run_directory)]
    return [{"id": image_id, "phase": "failed"}]


def of_run(lines: list[str], root: Path, run_directory: Path) -> list[dict[str, Any]]:
    """Every image of a finished run in first-seen order; a generation that never completed has failed."""
    images: dict[str, dict[str, Any]] = {}
    for line in lines:
        try:
            event = _record(json.loads(line))
        except ValueError:
            continue
        if not event:
            continue
        for image in from_event(event, root, run_directory):
            if image["phase"] != "generating" or image["id"] not in images:
                images[image["id"]] = image
    return [{**image, "phase": "failed"} if image["phase"] == "generating" else image for image in images.values()]
