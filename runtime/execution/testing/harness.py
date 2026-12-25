"""Runtime-owned test sessions. The supervisor outlives each CLI invocation and the target Host.

Expected results are frozen before launch. Observations, failed operations, reset
generations and human reviews are retained independently from the final verdict.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

from storage import paths
from storage.errors import ContractError
from storage.files import file_lock, now
from system.containment import process_identity_status, terminate_verified_group

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "testing.py"
HERE = Path(__file__).parent
SESSION_ID = re.compile(r"test-[a-f0-9]{32}\Z")
ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
OPERATORS = ("equals", "contains", "exists", "count", "matches")
DRIVERS = {
    "browser": {"actions": ["click", "fill", "type", "press", "scroll", "navigate", "reload", "back", "select", "check", "tab"], "resetScope": "session browser profile and data; owned foreground process restarted",
                "observations": ["screenshot", "elements", "browser-log", "trace"],
                "review": "interactive live browser screenshot, mouse and keyboard in the same browser context"},
    "command": {"actions": ["exec"], "observations": ["process-log"], "review": "logs and per-scenario human verdicts", "resetScope": "session data; owned foreground process restarted"},
    "vscode": {"actions": ["send", "close", "reload", "click"], "observations": ["bridge-snapshot", "bridge-result"],
               "review": "open the designated native development Host; console records human verdicts",
               "limitations": ["Requires an explicit installed debug-chat bridge command and a development Host.",
                               "An attached pre-existing Host is not isolated or owned; reset is refused without an explicit foreground launcher.",
                               "Bridge capture is HTML replay, not a native-window screenshot.",
                               "Does not provide arbitrary Electron/desktop automation."]},
}


def obj(properties=None, required=()):
    return {"type": "object", "properties": properties or {}, "required": list(required), "additionalProperties": False}


STR = {"type": "string", "minLength": 1}
ARGV = {"type": "array", "items": STR, "minItems": 1}
PROBE = obj({"kind": {"enum": ["browser", "file", "http", "sqlite", "vscode"]},
             "path": STR, "url": STR, "query": STR, "parameters": {"type": "array"}, "jsonPointer": {"type": "string"},
             "selector": STR, "property": {"enum": ["text", "value", "visible", "count", "url", "title"]}}, ("kind",))
CHECK = obj({"id": STR, "probe": PROBE, "operator": {"enum": list(OPERATORS)}, "expected": {},
             "timeoutSec": {"type": "number", "minimum": 0}}, ("id", "probe", "operator", "expected"))
SCENARIO = obj({"id": STR, "title": STR, "checks": {"type": "array", "minItems": 1, "items": CHECK}}, ("id", "title", "checks"))
MANIFEST_SCHEMA = obj({
    "schemaVersion": {"const": 1}, "name": STR,
    "build": obj({"files": {"type": "array", "minItems": 1, "items": STR}}, ("files",)),
    "environment": obj({"kind": {"enum": list(DRIVERS)}, "url": STR, "argv": ARGV,
                        "cwd": STR, "env": {"type": "object", "additionalProperties": {"type": "string"}},
                        "readyUrl": STR, "readyFile": STR, "seed": STR, "timeoutSec": {"type": "number", "exclusiveMinimum": 0},
                        "headed": {"type": "boolean"}, "viewport": obj({"width": {"type": "integer", "minimum": 1}, "height": {"type": "integer", "minimum": 1}}, ("width", "height")),
                        "playwrightModule": STR, "bridgeCommand": ARGV, "chat": STR}, ("kind",)),
    "scenarios": {"type": "array", "minItems": 1, "items": SCENARIO},
}, ("schemaVersion", "name", "build", "environment", "scenarios"))
TOOLS = {
    "test.start": ("Launch an owned test environment; freeze build files, scenarios and expected results", MANIFEST_SCHEMA),
    "test.observe": ("Save screen/elements/logs from the current environment", obj()),
    "test.act": ("Operate a real entrypoint; a successful operation is not a feature pass", obj({
        "scenario": STR, "action": STR, "selector": STR, "text": {"type": "string"}, "key": STR, "url": STR,
        "x": {"type": "number"}, "y": {"type": "number"}, "value": {"type": ["string", "boolean"]},
        "index": {"type": "integer", "minimum": 0}, "argv": ARGV}, ("scenario", "action"))),
    "test.inspect": ("Read actual browser, file, HTTP, SQLite or development-Host state", obj({"probe": PROBE}, ("probe",))),
    "test.check": ("Evaluate a frozen check by ID; callers cannot supply actual or expected values", obj({"scenario": STR, "check": STR}, ("scenario", "check"))),
    "test.reset": ("Restart owned processes, clear browser state and restore session data; retain attempts", obj()),
    "test.review": ("Pause AI mutations and return the interactive review URL, or resume; no CLI human-pass flag", obj({"action": {"enum": ["open", "resume"]}})),
    "test.finish": ("Persist the final report and terminate owned processes without deleting evidence", obj()),
    "test.doctor": ("Detect Node.js, Playwright and an actual Chromium launch; no installation", obj()),
    "test.setup": ("Install missing per-user dependencies outside the checkout, then verify Chromium launch", obj()),
    "test.environments": ("List saved environment manifests and retained sessions for this project", obj()),
    "test.configure": ("Validate and save an environment manifest in project runtime storage", MANIFEST_SCHEMA),
}


def catalog(tool=None):
    selected = {tool: TOOLS[tool]} if tool else TOOLS
    return {"schemaVersion": 1, "kind": "test-tool-catalog", "transport": "python3 <plugin-root>/scripts/testing.py <command>",
            "tools": [{"name": name, "command": name.split(".")[1], "description": value[0], "inputSchema": value[1],
                       "invocation": {"argv": ["python3", "<plugin-root>/scripts/testing.py", name.split(".")[1], "--project-root", "<project-root>"],
                                      "sessionOption": "--session" if name in {"test.observe", "test.act", "test.inspect", "test.check", "test.reset", "test.review", "test.finish"} else None,
                                      "profileOption": "--profile" if name == "test.configure" else None,
                                      "inputOption": "--file" if name == "test.start" else "--input-json" if name in {"test.act", "test.inspect", "test.check", "test.review", "test.configure"} else None},
                       "output": {"session": "test-<32 hex>", "evidence": "private session-owned evidence paths", "verdicts": ["passed", "failed", "unverified"]}}
                      for name, value in selected.items()],
            "drivers": DRIVERS, "probeSchema": PROBE,
            "placeholders": ["${projectRoot}", "${sessionDir}", "${dataDir}", "${port}"],
            "preconditions": ["Registered Agent Factory project", "An installed Node.js and Playwright/browser for browser sessions",
                              "Build files identify the actual deployed executable/bundle; use setup explicitly for missing browser dependencies"],
            "limitations": ["A frozen expected result is still a specification, not proof that the product requirement is correct.",
                            "Local profiles/data isolate test state; target commands are not OS-sandboxed.",
                            "Managed commands must remain in the foreground; detached external services are not owned.",
                            "Review confirms the session build and reset generation only; human identity is not independently authenticated."]}


def validate(value, schema, label="input"):
    """Validate the same small JSON Schema vocabulary the catalog publishes."""
    if "const" in schema and (type(value) is not type(schema["const"]) or value != schema["const"]):
        raise ContractError("invalid_input", f"{label}: expected {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise ContractError("invalid_input", f"{label}: expected one of {schema['enum']}")
    types = schema.get("type")
    if types:
        types = types if isinstance(types, list) else [types]
        predicates = {"object": lambda: isinstance(value, dict), "array": lambda: isinstance(value, list),
                      "string": lambda: isinstance(value, str), "number": lambda: type(value) in (int, float),
                      "integer": lambda: type(value) is int, "boolean": lambda: type(value) is bool}
        if not any(predicates[kind]() for kind in types):
            raise ContractError("invalid_input", f"{label}: expected {types}")
    if isinstance(value, dict):
        missing = set(schema.get("required", [])) - value.keys()
        extra = value.keys() - schema.get("properties", {}).keys()
        if missing or (extra and schema.get("additionalProperties") is False):
            raise ContractError("invalid_input", f"{label}: missing {sorted(missing)}, unexpected {sorted(extra)}")
        for key, item in value.items():
            field = schema.get("properties", {}).get(key, schema.get("additionalProperties", {}))
            if isinstance(field, dict):
                validate(item, field, f"{label}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ContractError("invalid_input", f"{label}: requires at least {schema['minItems']} items")
        for index, item in enumerate(value):
            validate(item, schema.get("items", {}), f"{label}[{index}]")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        raise ContractError("invalid_input", f"{label}: must not be empty")
    if type(value) in (int, float):
        if not math.isfinite(value) or value < schema.get("minimum", value) or value <= schema.get("exclusiveMinimum", value - 1):
            raise ContractError("invalid_input", f"{label}: outside permitted range")


def read(path):
    return paths.read(path)


def write(path, value):
    paths.write(path, value)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def root_binding(args):
    binding = paths.resolve(args.project_root, home=args.runtime_home, project_id=args.project_id)
    if not binding["registered"]:
        raise ContractError("project_uninitialized", "Initialize this project with exec.py init first")
    return binding


def directory(args):
    if not SESSION_ID.fullmatch(args.session):
        raise ContractError("invalid_session", "Invalid test session ID")
    path = Path(root_binding(args)["runtimeRoot"]) / "test-sessions" / args.session
    paths.inspect(path)
    return path


def within(root, value, *, exists=True):
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    resolved = path.resolve(strict=exists)
    if not resolved.is_relative_to(root.resolve()):
        raise ContractError("path_outside_environment", f"Path must stay inside {root}")
    return resolved


def build_snapshot(root, manifest):
    files = {}
    for name in manifest["build"]["files"]:
        path = within(root, name)
        if not path.is_file():
            raise ContractError("invalid_build", f"Build entry is not a file: {name}")
        files[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"id": digest(files), "files": files}


def seed_snapshot(directory):
    paths.inspect(directory)
    if not directory.is_dir():
        raise ContractError("invalid_seed", "Frozen seed directory is missing")
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ContractError("invalid_seed", "Frozen seed contains a symlink")
        if path.is_file():
            files[str(path.relative_to(directory))] = hashlib.sha256(path.read_bytes()).hexdigest()
        elif path.is_dir():
            files[str(path.relative_to(directory)) + "/"] = None
    return digest(files)


def freeze_manifest(root, manifest):
    validate(manifest, MANIFEST_SCHEMA, "manifest")
    ids = set()
    for scenario in manifest["scenarios"]:
        if not ITEM_ID.fullmatch(scenario["id"]) or scenario["id"] in ids:
            raise ContractError("invalid_manifest", "Scenario IDs must be unique safe identifiers")
        ids.add(scenario["id"])
        checks = set()
        for check in scenario["checks"]:
            if not ITEM_ID.fullmatch(check["id"]) or check["id"] in checks:
                raise ContractError("invalid_manifest", "Check IDs must be unique safe identifiers within a scenario")
            checks.add(check["id"])
            if check["operator"] == "matches":
                if not isinstance(check["expected"], str):
                    raise ContractError("invalid_manifest", "matches requires a regular expression string")
                try:
                    re.compile(check["expected"])
                except re.error as error:
                    raise ContractError("invalid_manifest", f"Invalid check regular expression: {error}") from error
            if check["operator"] == "exists" and type(check["expected"]) is not bool:
                raise ContractError("invalid_manifest", "exists requires a boolean expected value")
            if check["operator"] == "count" and (type(check["expected"]) is not int or check["expected"] < 0):
                raise ContractError("invalid_manifest", "count requires a nonnegative integer expected value")
            probe = check["probe"]
            required = {"file": ["path"], "http": ["url"], "sqlite": ["path", "query"], "browser": ["property"], "vscode": []}[probe["kind"]]
            if any(not probe.get(field) for field in required):
                raise ContractError("invalid_manifest", f"{probe['kind']} probe requires {required}")
    env = manifest["environment"]
    if env["kind"] == "browser" and not env.get("url"):
        raise ContractError("invalid_manifest", "Browser sessions require environment.url")
    if env["kind"] == "vscode" and not env.get("bridgeCommand"):
        raise ContractError("invalid_manifest", "VS Code sessions require an explicit debug-chat bridgeCommand")
    if env.get("seed"):
        seed = within(root, env["seed"])
        if not seed.is_dir() or seed.is_symlink() or any(p.is_symlink() for p in seed.rglob("*")):
            raise ContractError("invalid_manifest", "Seed must be a project directory without symlinks")
    return build_snapshot(root, manifest)


def start(args):
    if args.wait_sec <= 0:
        raise ContractError("invalid_wait", "wait-sec must be positive")
    binding = root_binding(args)
    root = Path(binding["projectRoot"])
    manifest = json.loads(args.file.read_text(encoding="utf-8"))
    build = freeze_manifest(root, manifest)
    session = "test-" + secrets.token_hex(16)
    target = Path(binding["runtimeRoot"]) / "test-sessions" / session
    paths.mkdir(target)
    write(target / "manifest.json", manifest)
    seed = manifest["environment"].get("seed")
    if seed:
        shutil.copytree(within(root, seed), target / "seed")
    state = {"schemaVersion": 1, "session": session, "projectRoot": str(root), "manifestHash": digest(manifest),
             "build": build, "driver": manifest["environment"]["kind"], "name": manifest["name"],
             "executionStatus": "starting", "outcome": "unverified", "generation": 0, "startedAt": now(),
             "automationVerdict": "unverified", "humanVerdict": "pending",
             "seedHash": seed_snapshot(target / "seed") if seed else None,
             "humanReview": {}, "checks": {}, "actions": [], "owned": [], "evidenceCount": 0}
    write(target / "state.json", state)
    with (target / "supervisor.log").open("a", encoding="utf-8") as log:
        from execution.testing.environment import environment
        child = subprocess.Popen([sys.executable, str(SCRIPT), "_serve", "--directory", str(target)],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=os.name != "nt",
                                 env=environment(binding["home"]))
    deadline = time.monotonic() + args.wait_sec
    while time.monotonic() < deadline:
        state = read(target / "state.json")
        if state["executionStatus"] != "starting":
            return public_state(target, state)
        if child.poll() is not None:
            raise ContractError("startup_failed", f"Supervisor exited; session={session}; log={target / 'supervisor.log'}")
        time.sleep(0.05)
    raise ContractError("startup_pending", f"Startup is still pending; session={session}. Use status or finish; do not retry start")


def public_state(target, state):
    return {**state, "directory": str(target), "manifest": str(target / "manifest.json"),
            "scenarios": read(target / "manifest.json")["scenarios"],
            "report": str(target / "report.json") if (target / "report.json").exists() else None,
            "events": str(target / "events.jsonl"), "driverCapabilities": DRIVERS[state["driver"]]}


def status(args):
    target = directory(args)
    state = read(target / "state.json")
    if state["executionStatus"] not in ("finished", "failed") and state.get("supervisor"):
        if process_identity_status(state["supervisor"]) != "match":
            state = {**state, "executionStatus": "interrupted", "outcome": "unverified"}
    return public_state(target, state)


def request(args, data):
    if args.wait_sec <= 0:
        raise ContractError("invalid_wait", "wait-sec must be positive")
    target = directory(args)
    state = read(target / "state.json")
    if args.command == "finish" and state["executionStatus"] == "finished":
        return read(target / "report.json")
    if not state.get("supervisor") or process_identity_status(state["supervisor"]) != "match":
        if args.command != "finish":
            raise ContractError("supervisor_unavailable", "Session supervisor is unavailable; use finish to recover owned processes")
        with file_lock(target / "recovery.lock"):
            for identity in reversed(state.get("owned", [])):
                terminate_verified_group(identity)
            state.update(executionStatus="finished", outcome="unverified", interrupted=True, finishedAt=now())
            write(target / "state.json", state)
            write(target / "report.json", public_state(target, state))
        return public_state(target, state)
    connection = read(target / "connection.json")
    operation = secrets.token_hex(16)
    body = json.dumps({"id": operation, "command": args.command, "input": data}).encode()
    req = Request(connection["url"] + "/command", data=body,
                  headers={"Authorization": "Bearer " + connection["token"], "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=args.wait_sec) as response:
            reply = json.load(response)
    except (TimeoutError, URLError) as error:
        raise ContractError("operation_uncertain", f"Request {operation} may still be running; inspect status and {target / (operation + '.json')}; do not repeat a mutation blindly") from error
    if "error" in reply:
        raise ContractError(reply["error"]["code"], reply["error"]["message"])
    return reply


def pointer(value, path):
    if not path:
        return value
    if not path.startswith("/"):
        raise ContractError("invalid_pointer", "jsonPointer must be empty or begin with /")
    for component in path[1:].split("/"):
        key = component.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def compare(actual, operator, expected):
    if operator == "equals":
        return type(actual) is type(expected) and digest(actual) == digest(expected)
    if operator == "contains":
        return expected in actual
    if operator == "exists":
        return (actual is not None) == expected
    if operator == "count":
        return len(actual) == expected
    if operator == "matches":
        return isinstance(actual, str) and re.search(expected, actual) is not None
    raise ContractError("invalid_operator", "Unknown comparison operator")


def serve(target):
    """Run the session supervisor for `target` (testing.py serve)."""
    from execution.testing.supervisor import serve as run
    return run(target)
