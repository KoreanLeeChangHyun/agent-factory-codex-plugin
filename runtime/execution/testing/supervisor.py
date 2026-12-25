"""The test session supervisor: the browser worker, the session state machine and its local HTTP server (split from
`harness.py`, unit P5). `harness.serve` starts it; the CLI and the session records are unchanged.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from storage import paths
from storage.errors import ContractError
from storage.files import now
from system.browser import playwright_module
from system.containment import process_identity, terminate_verified_group
from execution.testing.harness import (DRIVERS, HERE, TOOLS, build_snapshot, compare, digest, pointer, public_state, read,
                                       seed_snapshot, validate, within, write)

class Browser:
    def __init__(self, session):
        env = session.manifest["environment"]
        module = env.get("playwrightModule") or playwright_module(session.root)
        self.log = (session.target / "browser-worker.log").open("a", encoding="utf-8")
        self.process = subprocess.Popen(["node", str(HERE / "browser.cjs")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.log, text=True, bufsize=1, start_new_session=os.name != "nt")
        session.own(self.process)
        self.replies = queue.Queue()
        def consume():
            for line in self.process.stdout:
                try:
                    self.replies.put(json.loads(line))
                except ValueError:
                    self.replies.put({"ok": False, "error": "Browser worker emitted invalid JSON"})
            self.replies.put({"ok": False, "error": "Browser worker stopped; see browser-worker.log"})
        threading.Thread(target=consume, daemon=True).start()
        self.timeout = env.get("timeoutSec", 30)
        self.call("start", {"module": module, "url": session.expand(env["url"]), "directory": str(session.target),
                            "headed": env.get("headed", False), "viewport": env.get("viewport", {"width": 1280, "height": 800}),
                            "timeoutMs": self.timeout * 1000})

    def call(self, op, data=None):
        if self.process.poll() is not None:
            raise ContractError("browser_unavailable", "Browser worker is not running")
        self.process.stdin.write(json.dumps({"op": op, "input": data or {}}) + "\n")
        self.process.stdin.flush()
        try:
            reply = self.replies.get(timeout=self.timeout + 10)
        except queue.Empty as error:
            # Never reuse a stream where a late reply could be mistaken for the next operation.
            self.process.kill()
            raise ContractError("browser_timeout", "Browser worker timed out and was stopped; reset before continuing") from error
        if not reply.get("ok"):
            raise ContractError("browser_operation_failed", reply.get("error", "Unknown browser failure"))
        return reply.get("result")

    def close(self):
        try:
            if self.process.poll() is None:
                self.call("stop")
        finally:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=5)
            self.log.close()


class Session:
    def __init__(self, target):
        self.target = target
        self.manifest = read(target / "manifest.json")
        self.state = read(target / "state.json")
        self.root = Path(self.state["projectRoot"])
        self.lock = threading.RLock()
        self.browser = None
        self.processes = []
        self.log_handles = []
        self.server = None
        self.review_token = secrets.token_urlsafe(32)
        self.token = secrets.token_urlsafe(32)
        self.operation = None
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            self.port = available.getsockname()[1]

    def save(self):
        self.state["updatedAt"] = now()
        write(self.target / "state.json", self.state)

    def event(self, event, **data):
        line = {"at": now(), "session": self.state["session"], "generation": self.state["generation"],
                "operation": self.operation, "event": event, **data}
        with (self.target / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line, ensure_ascii=False) + "\n")

    def expand(self, value):
        for key, item in {"projectRoot": self.root, "sessionDir": self.target, "dataDir": self.target / "data", "port": self.port}.items():
            value = value.replace("${" + key + "}", str(item))
        return value

    def own(self, process):
        self.processes.append(process)
        self.state["owned"].append(process_identity(process.pid))
        self.save()

    def environment(self):
        env = {**os.environ, "AGENT_FACTORY_HOME": str(self.target / "target-runtime"), "AF_TEST_DATA_DIR": str(self.target / "data"),
               "AF_TEST_SESSION": self.state["session"], "AF_TEST_PORT": str(self.port)}
        env.update({key: self.expand(value) for key, value in self.manifest["environment"].get("env", {}).items()})
        return env

    def command(self, argv, *, background=False):
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ContractError("invalid_command", "argv must be a nonempty array of argument tokens")
        cwd = within(self.root, self.expand(self.manifest["environment"].get("cwd", ".")))
        log_path = self.target / f"process-{secrets.token_hex(8)}.log"
        log = log_path.open("w", encoding="utf-8")
        self.log_handles.append(log)
        process = subprocess.Popen([self.expand(x) for x in argv], cwd=cwd, env=self.environment(),
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=os.name != "nt")
        self.own(process)
        self.event("process.started", pid=process.pid, log=str(log_path))
        if background:
            return process
        try:
            code = process.wait(timeout=self.manifest["environment"].get("timeoutSec", 30))
        except subprocess.TimeoutExpired as error:
            terminate_verified_group(process_identity(process.pid), process)
            raise ContractError("command_timeout", f"Command timed out; log={log_path}") from error
        self.event("process.completed", pid=process.pid, exitCode=code, log=str(log_path))
        return {"exitCode": code, "log": str(log_path), "output": log_path.read_text(encoding="utf-8", errors="replace")}

    def setup(self):
        data = self.target / "data"
        paths.mkdir(data)
        seed = self.manifest["environment"].get("seed")
        if seed:
            shutil.copytree(self.target / "seed", data, dirs_exist_ok=True)
        env = self.manifest["environment"]
        self.state["environment"] = {"kind": env["kind"], "dataDirectory": str(data),
                                     "ownership": "attached" if env["kind"] == "vscode" and not env.get("argv") else "session-owned",
                                     "url": self.expand(env["url"]) if env.get("url") else None}
        process = self.command(env["argv"], background=True) if env.get("argv") else None
        deadline = time.monotonic() + env.get("timeoutSec", 30)
        while True:
            if process and process.poll() is not None:
                raise ContractError("target_stopped", "Target process stopped before the environment became ready; inspect process logs")
            ready = True
            if env.get("readyFile"):
                ready = Path(self.expand(env["readyFile"])).is_file()
            if ready and env.get("readyUrl"):
                try:
                    with urlopen(self.expand(env["readyUrl"]), timeout=1) as response:
                        ready = response.status < 400
                except (OSError, URLError):
                    ready = False
            if ready:
                break
            if time.monotonic() >= deadline:
                raise ContractError("environment_not_ready", "Target did not become ready; inspect process logs")
            time.sleep(0.1)
        if env["kind"] == "browser":
            self.browser = Browser(self)
        if env["kind"] == "vscode":
            self.bridge("status")
        self.event("environment.ready", environment=self.state["environment"], build=self.state["build"]["id"])

    def bridge(self, action, *tokens):
        env = self.manifest["environment"]
        result = self.command([*env["bridgeCommand"], action, "--json", *(["--chat", env["chat"]] if env.get("chat") else []), *tokens])
        if result["exitCode"]:
            raise ContractError("bridge_failed", f"VS Code bridge failed; log={result['log']}")
        output = result["output"]
        # The bridge CLI emits progress before its final JSON document.
        for match in re.finditer(r"(?m)^\{", output):
            try:
                return json.loads(output[match.start():])
            except ValueError:
                continue
        raise ContractError("bridge_invalid_response", f"Bridge returned no JSON; log={result['log']}")

    def current(self):
        try:
            manifest_changed = digest(read(self.target / "manifest.json")) != self.state["manifestHash"]
            build_changed = build_snapshot(self.root, self.manifest) != self.state["build"]
            seed_changed = bool(self.state.get("seedHash")) and seed_snapshot(self.target / "seed") != self.state["seedHash"]
        except (OSError, ValueError, ContractError) as error:
            self.state.update(executionStatus="stale", outcome="unverified", humanReview={})
            self.save()
            raise ContractError("build_unavailable", "Frozen manifest/build can no longer be inspected; start a new session") from error
        if manifest_changed or build_changed or seed_changed:
            self.state.update(executionStatus="stale", outcome="unverified", humanReview={})
            self.save()
            raise ContractError("manifest_changed" if manifest_changed else "seed_changed" if seed_changed else "build_changed", "Frozen manifest/build/seed changed; start a new session")

    def evidence(self, kind, value):
        self.state["evidenceCount"] += 1
        path = self.target / f"evidence-{self.state['evidenceCount']:06d}.json"
        write(path, {"at": now(), "kind": kind, "generation": self.state["generation"], "operation": self.operation,
                     "build": self.state["build"]["id"], "value": value})
        return str(path)

    def observe(self):
        if self.browser:
            shot = self.target / f"screen-{secrets.token_hex(8)}.png"
            value = self.browser.call("observe", {"path": str(shot)})
            value["screenshot"] = str(shot)
            value["captureKind"] = "live-browser-viewport"
        elif self.state["driver"] == "vscode":
            value = {"snapshot": self.bridge("snapshot"), "captureKind": "bridge-snapshot", "nativeWindowCaptured": False}
        else:
            value = {"logs": [{"path": str(path), "text": path.read_text(encoding="utf-8", errors="replace")}
                              for path in sorted(self.target.glob("process-*.log"))]}
        value["evidence"] = self.evidence("observation", value)
        return value

    def probe(self, probe):
        kind = probe["kind"]
        if kind == "browser":
            if not self.browser:
                raise ContractError("unsupported_probe", "Browser probe requires a browser session")
            value = self.browser.call("inspect", probe)
        elif kind == "vscode":
            if self.state["driver"] != "vscode":
                raise ContractError("unsupported_probe", "VS Code probe requires a VS Code session")
            value = self.bridge("snapshot")
        elif kind in ("file", "sqlite"):
            name = self.expand(probe["path"])
            base = self.target if Path(name).is_absolute() and Path(name).resolve().is_relative_to(self.target) else self.root
            path = within(base, name, exists=False)
            if kind == "file":
                value = path.read_text(encoding="utf-8") if path.is_file() else None
                if "jsonPointer" in probe and value is not None:
                    value = json.loads(value)
            else:
                with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as database:
                    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
                    database.set_authorizer(lambda op, *args: sqlite3.SQLITE_OK if op in allowed else sqlite3.SQLITE_DENY)
                    value = [list(row) for row in database.execute(probe["query"], probe.get("parameters", []))]
        elif kind == "http":
            url = self.expand(probe["url"])
            if urlsplit(url).scheme not in ("http", "https"):
                raise ContractError("invalid_url", "HTTP probes require http(s) URLs")
            try:
                response = urlopen(url, timeout=self.manifest["environment"].get("timeoutSec", 30))
            except HTTPError as error:
                response = error
            with response:
                body = response.read().decode("utf-8")
                try:
                    body = json.loads(body)
                except ValueError:
                    pass
                value = {"status": response.code, "body": body}
        else:
            raise ContractError("unsupported_probe", f"Unsupported probe: {kind}")
        return pointer(value, probe.get("jsonPointer", "")) if value is not None else None

    def act(self, data, *, human=False):
        if self.state["executionStatus"] == "reviewing" and not human:
            raise ContractError("human_review_active", "Automation is paused for human review; resume before acting")
        # A partially failed interaction can also change the application. Old
        # checks for that scenario must not certify the newly changed state.
        self.state["checks"] = {key: value for key, value in self.state["checks"].items()
                                if value["scenario"] != data.get("scenario")}
        self.state["humanReview"] = {}
        if self.browser:
            result = self.browser.call("act", {**data, **({"url": self.expand(data["url"])} if "url" in data else {})})
        elif self.state["driver"] == "command" and data["action"] == "exec":
            result = self.command(data["argv"])
        elif self.state["driver"] == "vscode" and data["action"] in DRIVERS["vscode"]["actions"]:
            action = data["action"]
            result = self.bridge("capture", "--click", data["selector"], "--keep") if action == "click" else self.bridge(action, *([data["text"]] if action == "send" else []))
        else:
            raise ContractError("unsupported_action", f"Action {data['action']} is unavailable for {self.state['driver']}")
        item = {"at": now(), "scenario": data.get("scenario"), "action": data["action"], "source": "human-review" if human else "automation",
                "generation": self.state["generation"], "evidence": self.evidence("action", {"input": data, "result": result})}
        self.state["actions"].append(item)
        self.state["humanReview"] = {}
        return {"performed": True, **item, "result": result}

    def scenario(self, identifier):
        found = next((s for s in self.manifest["scenarios"] if s["id"] == identifier), None)
        if found is None:
            raise ContractError("scenario_not_found", f"Unknown scenario: {identifier}")
        return found

    def check(self, data):
        scenario = self.scenario(data["scenario"])
        check = next((c for c in scenario["checks"] if c["id"] == data["check"]), None)
        if check is None:
            raise ContractError("check_not_found", "Check is not in the frozen manifest")
        executed = any(a["scenario"] == scenario["id"] and a["generation"] == self.state["generation"] for a in self.state["actions"])
        result = {"scenario": scenario["id"], "check": check["id"], "generation": self.state["generation"], "at": now(),
                  "expected": check["expected"], "operator": check["operator"], "verdict": "unverified"}
        if not executed:
            result["reason"] = "No scenario action has executed in this reset generation"
        else:
            deadline = time.monotonic() + check.get("timeoutSec", 0)
            while True:
                try:
                    actual = self.probe(check["probe"])
                    result.pop("reason", None)
                    if actual is None and check["operator"] != "exists":
                        result.update(actual=None, verdict="unverified", reason="Probe source is missing")
                    else:
                        result.update(actual=actual, verdict="passed" if compare(actual, check["operator"], check["expected"]) else "failed")
                except (ContractError, OSError, ValueError, KeyError, IndexError, TypeError, sqlite3.Error) as error:
                    result.update(verdict="unverified", reason=str(error))
                if result["verdict"] == "passed" or time.monotonic() >= deadline:
                    break
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        result["evidence"] = self.evidence("check", result)
        self.state["checks"][scenario["id"] + "/" + check["id"]] = result
        return result

    def automation_outcome(self):
        verdicts = [self.state["checks"].get(s["id"] + "/" + c["id"], {}).get("verdict", "unverified")
                    for s in self.manifest["scenarios"] for c in s["checks"]]
        if self.state.get("executionStatus") in ("stale", "failed") or self.state.get("interrupted"):
            return "unverified"
        return "failed" if "failed" in verdicts else "unverified" if "unverified" in verdicts else "passed"

    def outcome(self):
        automation = self.automation_outcome()
        reviews = [self.state["humanReview"].get(s["id"], {}).get("verdict", "pending") for s in self.manifest["scenarios"]]
        human = "failed" if "failed" in reviews else "pending" if "pending" in reviews else "passed"
        self.state.update(automationVerdict=automation, humanVerdict=human)
        return "failed" if "failed" in (automation, human) else "passed" if automation == human == "passed" else "unverified"

    def stop(self):
        if self.browser:
            try:
                self.browser.close()
            except (ContractError, OSError) as error:
                self.event("browser.close.error", error=str(error))
            self.browser = None
        for identity, process in reversed(list(zip(self.state["owned"], self.processes, strict=False))):
            terminate_verified_group(identity, process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
        self.processes.clear()
        self.state["owned"] = []
        for log in self.log_handles:
            log.close()
        self.log_handles.clear()

    def dispatch(self, command, data):
        if command == "finish":
            try:
                self.current()
            except (ContractError, OSError):
                self.state.update(executionStatus="stale", outcome="unverified", humanReview={})
            self.state["outcome"] = self.outcome()
            self.stop()
            self.state.update(executionStatus="finished", finishedAt=now())
            self.save()
            report = public_state(self.target, self.state)
            report["report"] = str(self.target / "report.json")
            report["scenarios"] = [{"id": s["id"], "title": s["title"], "checks": [self.state["checks"].get(s["id"] + "/" + c["id"], {"check": c["id"], "verdict": "unverified"}) for c in s["checks"]],
                                    "humanReview": self.state["humanReview"].get(s["id"], {"verdict": "pending"})} for s in self.manifest["scenarios"]]
            report["artifacts"] = [str(path) for pattern in ("evidence-*.json", "screen-*.png", "trace-*.zip", "process-*.log", "browser-*.jsonl") for path in sorted(self.target.glob(pattern))]
            write(self.target / "report.json", report)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return report
        if self.state["executionStatus"] not in ("ready", "reviewing"):
            raise ContractError("session_not_ready", f"Session is {self.state['executionStatus']}")
        self.current()
        validate(data, TOOLS["test." + command][1])
        if command == "observe":
            return self.observe()
        if command == "inspect":
            value = self.probe(data["probe"])
            return {"value": value, "evidence": self.evidence("inspection", {"probe": data["probe"], "value": value})}
        if command == "act":
            self.scenario(data["scenario"])
            return self.act(data)
        if command == "check":
            return self.check(data)
        if command == "reset":
            if self.state["executionStatus"] == "reviewing":
                raise ContractError("human_review_active", "Resume before resetting the environment")
            if self.state["environment"]["ownership"] == "attached":
                raise ContractError("unsupported_reset", "Cannot reset an attached VS Code Host; provide an owned foreground launcher and isolated profile")
            self.stop()
            # Only this session's generated profile and data may be removed. Evidence stays.
            for name in ("data", "browser-profile", "target-runtime"):
                owned = self.target / name
                paths.inspect(owned, missing=True)
                if owned.exists():
                    shutil.rmtree(owned)
            self.state.update(generation=self.state["generation"] + 1, checks={}, humanReview={}, outcome="unverified")
            self.state["executionStatus"] = "starting"
            self.save()
            try:
                self.setup()
            except Exception:
                self.state["executionStatus"] = "failed"
                raise
            self.state["executionStatus"] = "ready"
            return {"reset": True, "generation": self.state["generation"]}
        if command == "review":
            if data.get("action", "open") == "resume":
                self.state["executionStatus"] = "ready"
                return {"resumed": True}
            self.state["executionStatus"] = "reviewing"
            return {"paused": True, "reviewUrl": self.review_url(), "driver": self.state["driver"],
                    "nativeTarget": self.manifest["environment"].get("chat") if self.state["driver"] == "vscode" else None}
        raise ContractError("unsupported_tool", f"Unknown test tool: {command}")

    def review_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/review/{self.review_token}/"

    def execute(self, operation, command, data):
        with self.lock:
            self.operation = operation
            self.event("operation.started", command=command)
            try:
                result = self.dispatch(command, data)
                result = {"session": self.state["session"], "operation": operation, **result}
            except Exception as error:
                result = {"session": self.state["session"], "operation": operation,
                          "error": {"code": error.code if isinstance(error, ContractError) else "operation_failed", "message": str(error)}}
                self.event("operation.failed", command=command, error=result["error"])
            self.state["outcome"] = self.outcome() if self.state["executionStatus"] != "finished" else self.state["outcome"]
            self.save()
            write(self.target / f"{operation}.json", result)
            self.event("operation.completed", command=command, result=str(self.target / f"{operation}.json"))
            self.operation = None
            return result

    def human(self, data):
        with self.lock:
            if self.state["executionStatus"] != "reviewing":
                raise ContractError("review_not_active", "Open human review first")
            self.current()
            action = data.get("action")
            if action == "observe":
                observed = self.observe()
                self.save()
                return observed
            if action == "act":
                if not self.browser:
                    raise ContractError("unsupported_action", "Use the native application for this driver")
                validate(data["input"], TOOLS["test.act"][1])
                self.scenario(data["input"]["scenario"])
                result = self.act(data["input"], human=True)
                self.state["outcome"] = self.outcome()
                self.event("human.action", action=data["input"]["action"], scenario=data["input"].get("scenario"))
                self.save()
                return result
            if action == "verdict":
                self.scenario(data.get("scenario"))
                if data.get("verdict") not in ("passed", "failed") or not isinstance(data.get("note", ""), str):
                    raise ContractError("invalid_review", "Review requires passed/failed and a text note")
                value = {"verdict": data["verdict"], "note": data.get("note", ""), "at": now(),
                         "generation": self.state["generation"], "build": self.state["build"]["id"], "source": "review-console"}
                self.state["humanReview"][data["scenario"]] = value
                self.state["outcome"] = self.outcome()
                self.evidence("human-review", {"scenario": data["scenario"], **value})
                self.event("human.reviewed", scenario=data["scenario"], **value)
                self.save()
                return value
            raise ContractError("invalid_review", "Unknown review action")


def handler(session):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status_code, payload, content_type="application/json"):
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def review_path(self):
            return f"/review/{session.review_token}/"

        def do_GET(self):
            path = urlsplit(self.path).path
            prefix = self.review_path()
            if not path.startswith(prefix):
                self.send(404, {"error": "not found"})
                return
            leaf = path[len(prefix):]
            with session.lock:
                if leaf == "":
                    self.send(200, (HERE / "review.html").read_bytes(), "text/html; charset=utf-8")
                elif leaf == "state":
                    self.send(200, {"state": session.state, "scenarios": session.manifest["scenarios"]})
                elif leaf.startswith("screen-") and re.fullmatch(r"screen-[a-f0-9]+\.png", leaf):
                    path = session.target / leaf
                    self.send(200, path.read_bytes(), "image/png") if path.is_file() else self.send(404, {})
                else:
                    self.send(404, {})

        def do_POST(self):
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                if self.path == "/command":
                    if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + session.token):
                        self.send(403, {"error": "forbidden"})
                        return
                    operation = data.get("id", "")
                    if not re.fullmatch(r"[a-f0-9]{32}", operation):
                        raise ContractError("invalid_operation", "Invalid operation ID")
                    saved = session.target / f"{operation}.json"
                    with session.lock:
                        result = read(saved) if saved.exists() else session.execute(operation, data["command"], data.get("input", {}))
                    self.send(200, result)
                elif self.path == self.review_path() + "action":
                    origin = self.headers.get("Origin")
                    if origin and origin != f"http://127.0.0.1:{session.server.server_port}":
                        self.send(403, {"error": "foreign origin"})
                        return
                    self.send(200, session.human(data))
                else:
                    self.send(404, {})
            except Exception as error:
                self.send(400, {"error": str(error)})
    return Handler


class SupervisorServer(ThreadingHTTPServer):
    """Handler threads are joined on close, so a reply in flight (the `finish` report) is written before the process ends.

    `finish` shuts the server down from its own request; with daemon handler threads a busy machine could end the process
    first and the caller read "Remote end closed connection without response" (2026-12-21, parallel test run).
    """
    daemon_threads = False


def serve(target):
    paths.inspect(target)
    session = Session(target)
    session.state["supervisor"] = process_identity(os.getpid())
    session.save()
    server = SupervisorServer(("127.0.0.1", 0), handler(session))
    session.server = server
    write(target / "connection.json", {"url": f"http://127.0.0.1:{server.server_port}", "token": session.token})
    try:
        session.setup()
        session.state["executionStatus"] = "ready"
        session.save()
        server.serve_forever(poll_interval=0.1)
        return 0
    except Exception as error:
        session.state.update(executionStatus="failed", outcome="unverified", error=str(error))
        session.event("environment.failed", error=str(error))
        session.save()
        return 1
    finally:
        session.stop()
        session.save()
        server.server_close()
