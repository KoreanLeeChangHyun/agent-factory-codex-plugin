"""Test settings, per-user dependencies and saved project environments.

Detection is read-only and probes an actual Chromium launch. Setup, and a browser
start that needs it, may download pinned dependencies through system/tools.py,
the tools tree's one writer; nothing installs into the target checkout.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from execution.testing import harness
from storage import paths
from storage.errors import ContractError
from system import tools

# The pinned versions live with the tools tree's writer; these names stay for existing callers.
NODE_VERSION = tools.NODE_VERSION
PLAYWRIGHT_VERSION = tools.PLAYWRIGHT_VERSION
PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")


def tools_home(home=None):
    return tools.testing_paths(tools.root(paths.home_path(home)))["testing"]


def environment(home=None):
    """One environment for detection, installation and the detached supervisor."""
    target = tools_home(home)
    env = dict(os.environ)
    node_dir = target / "node" / ("" if os.name == "nt" else "bin")
    if (node_dir / ("node.exe" if os.name == "nt" else "node")).is_file():
        env["PATH"] = str(node_dir) + os.pathsep + env.get("PATH", "")
    module = target / "node_modules" / "playwright"
    if (module / "package.json").is_file():
        env.setdefault("PLAYWRIGHT_MODULE", str(module))
    # Chromium goes to the recommended folder too, not the shared ~/.cache/ms-playwright other projects use.
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(tools.testing_paths(target.parent)["browsers"]))
    return env


def run(argv, env, timeout=45):
    try:
        result = subprocess.run(argv, cwd=Path.home(), env=env, capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise ContractError("dependency_failed", (result.stderr or result.stdout).strip()[-12000:] or f"{argv[0]} exited {result.returncode}")
        return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ContractError("dependency_failed", str(error)) from error


def node_probe(env):
    node = shutil.which("node", path=env.get("PATH"))
    if not node:
        raise ContractError("node_unavailable", "Node.js is missing")
    version = run([node, "--version"], env)
    match = re.match(r"v(\d+)\.", version)
    if not match or int(match[1]) < 20:
        raise ContractError("node_unsupported", "Playwright requires Node.js 20 or newer")
    return node, version


def doctor(args):
    env = environment(args.runtime_home)
    dependencies = []
    try:
        node, version = node_probe(env)
        dependencies.append({"id": "node", "available": True, "version": version, "path": node})
    except ContractError as error:
        node = None
        dependencies.append({"id": "node", "available": False, "error": str(error)})
    module = None
    try:
        # Only a chosen package or the recommended one counts; other projects' node_modules are never borrowed.
        module = env.get("PLAYWRIGHT_MODULE") or str(tools_home(args.runtime_home) / "node_modules" / "playwright")
        if not (Path(module) / "package.json").is_file():
            raise ContractError("playwright_unavailable", f"Playwright is not installed in the recommended folder {module}")
        package = json.loads((Path(module) / "package.json").read_text(encoding="utf-8"))
        dependencies.append({"id": "playwright", "available": True, "version": package["version"], "path": module})
    except (ContractError, OSError, ValueError, KeyError) as error:
        module = None
        dependencies.append({"id": "playwright", "available": False, "error": str(error)})
    try:
        if not node or not module:
            raise ContractError("browser_unavailable", "Node.js and Playwright are required")
        source = "const {chromium}=require(process.argv[1]); (async()=>{const b=await chromium.launch({executablePath:process.env.AGENT_FACTORY_CHROMIUM_PATH||undefined}); console.log(JSON.stringify({version:b.version(),path:process.env.AGENT_FACTORY_CHROMIUM_PATH||chromium.executablePath()})); await b.close()})().catch(e=>{console.error(String(e));process.exit(1)})"
        browser = json.loads(run([node, "-e", source, module], env))
        dependencies.append({"id": "chromium", "available": True, **browser})
    except (ContractError, ValueError) as error:
        dependencies.append({"id": "chromium", "available": False, "error": str(error)})
    return {"schemaVersion": 1, "kind": "test-dependencies", "ready": all(d["available"] for d in dependencies),
            "dependencies": dependencies, "managedPath": str(tools_home(args.runtime_home))}


def setup(args):
    """Install what is missing into the tools tree (written only by system/tools.py), then verify a real launch."""
    try:
        return _setup(args)
    except tools.ToolError as error:
        raise ContractError(error.code, str(error)) from error


def _setup(args):
    home = paths.home_path(args.runtime_home)
    with tools.testing_lock(tools.root(home)) as target:
        status = doctor(args)
        if status["ready"]:
            return status
        env = environment(args.runtime_home)
        try:
            node, _ = node_probe(env)
        except ContractError:
            tools.install_node(tools.root(home))
            env = environment(args.runtime_home)
            node, _ = node_probe(env)
        if not status["dependencies"][1]["available"]:
            # Prefer npm's JS entrypoint to .cmd shell execution on Windows.
            candidates = [Path(node).parent / "node_modules/npm/bin/npm-cli.js", Path(node).parent.parent / "lib/node_modules/npm/bin/npm-cli.js"]
            npm_cli = next((path for path in candidates if path.is_file()), None)
            npm = shutil.which("npm", path=env.get("PATH"))
            if not npm_cli and npm and os.name != "nt":
                resolved = Path(npm).resolve()
                npm_cli = resolved if resolved.name == "npm-cli.js" else None
            if not npm_cli and os.name == "nt":
                npm_cli = Path(npm).parent / "node_modules/npm/bin/npm-cli.js" if npm else None
            argv = [node, str(npm_cli)] if npm_cli and npm_cli.is_file() else [npm] if npm and os.name != "nt" else None
            if not argv:
                if (target / "node").exists():
                    raise ContractError("npm_unavailable", "Managed npm is damaged; configure a working npm path in Providers and retry")
                tools.install_node(tools.root(home))
                env = environment(args.runtime_home)
                node, _ = node_probe(env)
                npm_cli = target / "node" / ("node_modules/npm/bin/npm-cli.js" if os.name == "nt" else "lib/node_modules/npm/bin/npm-cli.js")
                argv = [node, str(npm_cli)]
            tools.install_playwright(tools.root(home), argv, env)
            env = environment(args.runtime_home)
        from system.browser import playwright_module
        module = env.get("PLAYWRIGHT_MODULE") or playwright_module(Path(args.project_root))
        tools.install_chromium(node, module, env)
        result = doctor(args)
        if not result["ready"]:
            raise ContractError("browser_launch_failed", next(d["error"] for d in result["dependencies"] if not d["available"]))
        return result


def start_setup(args, manifest):
    """The setup a start needs (K35): a browser session needs Playwright and Chromium; other drivers install nothing.

    Nothing installs when the recommended tools are ready, the manifest names its own Playwright, or the project
    already has a Playwright the browser driver uses. Returns the setup document when setup ran, else None.
    """
    driver = manifest.get("environment") if isinstance(manifest, dict) else None
    if not isinstance(driver, dict) or driver.get("kind") != "browser" or driver.get("playwrightModule"):
        return None
    if doctor(args)["ready"]:
        return None
    from system.browser import playwright_module
    managed = tools.testing_paths(tools.root(paths.home_path(args.runtime_home)))["playwright"]
    try:
        found = Path(playwright_module(Path(args.project_root)))
    except ContractError:
        found = None
    if found is not None and found != managed:
        return None
    return setup(args)


def profiles_directory(args):
    return Path(harness.root_binding(args)["runtimeRoot"]) / "test-environments"


def profile_path(args, profile):
    if not isinstance(profile, str) or not PROFILE_ID.fullmatch(profile) or profile in (".", ".."):
        raise ContractError("invalid_profile", "Invalid environment ID")
    path = profiles_directory(args) / (profile + ".json")
    paths.inspect(path, missing=True)
    return path


def configure(args, data):
    harness.validate(data, harness.MANIFEST_SCHEMA, "environment")
    harness.freeze_manifest(Path(args.project_root).resolve(), data)
    target = profile_path(args, args.profile)
    paths.mkdir(target.parent)
    paths.write(target, data)
    return snapshot(args)


def snapshot(args):
    binding = harness.root_binding(args)
    directory = profiles_directory(args)
    profiles = []
    if directory.exists():
        paths.inspect(directory)
        profiles = [{"id": p.stem, "manifest": paths.read(p)} for p in sorted(directory.glob("*.json"))]
    sessions = []
    session_root = Path(binding["runtimeRoot"]) / "test-sessions"
    if session_root.exists():
        paths.inspect(session_root)
        for path in session_root.glob("test-*/state.json"):
            state = paths.read(path)
            sessions.append({key: state.get(key) for key in ("session", "name", "executionStatus", "outcome", "automationVerdict", "humanVerdict", "startedAt")})
    return {"schemaVersion": 1, "kind": "test-settings", "profiles": profiles,
            "sessions": sorted(sessions, key=lambda x: x.get("startedAt") or "", reverse=True)}
