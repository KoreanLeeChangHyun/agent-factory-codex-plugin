"""The `catalog` snapshot: what the plugin knows of each provider (K10).

P8 publishes the provider capabilities the runtime has already probed and cached (Fast among them); it never
probes a provider CLI itself. P11 adds optional fields from the plugin's model settings (`tasks.models.settings`):
`models` (the host-observed models with their provider and vendor), `roleFallback` and `fallbackCandidates` (the one
fallback table), `accountUsage`, `providerSwitch` (95% rule, used-up providers, each role's fallback per provider and
the latest switch notice) and `settings` (role models, session models, Work isolation, hiring defaults; `revision`).
"""
from __future__ import annotations

from typing import Any

from screen import store
from storage.errors import ContractError
from storage import paths as runtime_paths

CAPABILITY_CACHE = ("cache", "native-capabilities")


def build(location: store.Location) -> tuple[dict[str, Any], bool]:
    providers: dict[str, Any] = {}
    folder = location.home.joinpath(*CAPABILITY_CACHE)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        try:
            cached = runtime_paths.read(path)
        except (OSError, ValueError):
            continue
        capabilities = cached.get("capabilities") if isinstance(cached, dict) else None
        if isinstance(capabilities, dict):
            providers[path.stem] = {"capabilities": capabilities, "probedAt": cached.get("created")}
    from tasks.models import settings
    try:
        overview = settings.overview(location.runtime_root, location.home)
    except (ContractError, OSError, ValueError):
        # Unreadable settings leave the P8 content; the next settings change or refresh writes them again.
        return {"providers": providers}, True
    settings_body = {**overview.pop("settings"), "revision": overview.pop("revision"), "updatedAt": overview.pop("updatedAt")}
    overview.pop("imports")
    return {"providers": providers, **overview, "settings": settings_body}, True


def publish(location: store.Location, *, expected_revision: int | None = None) -> dict[str, Any]:
    return store.write(location, "catalog", location.path("catalog"), lambda: build(location),
                       expected_revision=expected_revision)
