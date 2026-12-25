"""Connect to one MCP server the way a provider would and list its tools (design-main-chat 30.2).

Used for the chat's `/mcp` where the provider has no status command of its own (Antigravity) and for the tool lists
Claude reports only inside a run. stdio servers are started with their configured command, arguments and environment and
stopped right after `tools/list`; Streamable HTTP servers get `initialize`, `notifications/initialized` and `tools/list`.
An HTTP 401/403 answer means the server needs the Human to sign in.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import http.client
import urllib.parse
from pathlib import Path
from typing import Any

TIMEOUT_SECONDS = 10.0
MAX_TOOLS = 500
MAX_PAGES = 10
PROTOCOL_VERSION = "2025-06-18"
CLIENT = {"name": "agent-factory", "version": "1.0"}
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand(value: Any, environment: dict[str, str] | None = None) -> Any:
    """`${VAR}` and `${VAR:-default}` in strings, lists and mappings, as Claude Code expands MCP configuration."""
    source = os.environ if environment is None else environment
    if isinstance(value, str):
        return _VARIABLE.sub(lambda match: source.get(match.group(1), match.group(2) if match.group(2) is not None else match.group(0)), value)
    if isinstance(value, list):
        return [expand(item, source) for item in value]
    if isinstance(value, dict):
        return {key: expand(item, source) for key, item in value.items()}
    return value


def _tools(result: Any) -> list[dict[str, str]]:
    tools = result.get("tools") if isinstance(result, dict) else None
    return [{"name": str(tool["name"]), **({"description": str(tool["description"])[:500]} if tool.get("description") else {})}
            for tool in tools or [] if isinstance(tool, dict) and tool.get("name")]


def _initialize(identity: int) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": identity, "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT}}


class _Stdio:
    def __init__(self, command: list[str], environment: dict[str, str], cwd: Path):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                        cwd=str(cwd), env=environment, text=True, encoding="utf-8", errors="replace")
        self.lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:  # type: ignore[union-attr]
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message: dict[str, Any]) -> None:
        self.process.stdin.write(json.dumps(message) + "\n")  # type: ignore[union-attr]
        self.process.stdin.flush()  # type: ignore[union-attr]

    def call(self, message: dict[str, Any], deadline: float) -> dict[str, Any]:
        self.send(message)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("no answer within the time limit")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty as error:
                raise TimeoutError("no answer within the time limit") from error
            if line is None:
                raise ConnectionError(f"the server exited (code {self.process.poll()})")
            try:
                answer = json.loads(line)
            except ValueError:
                continue  # Servers may log to stdout before their first frame.
            if isinstance(answer, dict) and answer.get("id") == message["id"]:
                if answer.get("error"):
                    raise ConnectionError(str(answer["error"].get("message") or answer["error"])[:300])
                return answer.get("result") or {}

    def close(self) -> None:
        try:
            self.process.stdin.close()  # type: ignore[union-attr]
        except OSError:
            pass
        self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()


class HttpStatusError(ConnectionError):
    def __init__(self, code: int):
        super().__init__(f"HTTP {code}")
        self.code = code


class _Http:
    """Streamable HTTP over http.client: only http and https URLs, never local files."""

    def __init__(self, url: str, headers: dict[str, str]):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("only http and https MCP URLs are checked")
        self.parts, self.headers, self.session = parts, headers, None

    def _post(self, message: dict[str, Any], deadline: float) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        timeout = max(0.5, deadline - time.monotonic())
        kind = http.client.HTTPSConnection if self.parts.scheme == "https" else http.client.HTTPConnection
        connection = kind(self.parts.hostname, self.parts.port, timeout=timeout)
        try:
            path = self.parts.path or "/"
            connection.request("POST", path + ("?" + self.parts.query if self.parts.query else ""), body=json.dumps(message).encode("utf-8"), headers=headers)
            response = connection.getresponse()
            if response.status >= 400:
                raise HttpStatusError(response.status)
            self.session = response.getheader("Mcp-Session-Id") or self.session
            if "id" not in message:
                return None
            body = response.read(4 * 1024 * 1024).decode("utf-8", "replace")
            if "text/event-stream" in (response.getheader("Content-Type") or ""):
                for line in body.splitlines():
                    if line.startswith("data:"):
                        try:
                            frame = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if isinstance(frame, dict) and frame.get("id") == message["id"]:
                            return frame
                raise ConnectionError("the event stream carried no answer")
            return json.loads(body) if body.strip() else {}
        finally:
            connection.close()

    def call(self, message: dict[str, Any], deadline: float) -> dict[str, Any]:
        answer = self._post(message, deadline) or {}
        if answer.get("error"):
            raise ConnectionError(str(answer["error"].get("message") or answer["error"])[:300])
        return answer.get("result") or {}

    def send(self, message: dict[str, Any], deadline: float) -> None:
        self._post(message, deadline)

    def close(self) -> None:
        pass


def probe(server: dict[str, Any], cwd: Path, timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    """`{status, tools?, toolCount?, detail?}` for one server definition `{transport, command, args, env, url, headers}`."""
    deadline = time.monotonic() + timeout
    transport = server.get("transport")
    connection: Any = None
    try:
        if transport == "stdio":
            command = [str(part) for part in expand([server.get("command") or "", *(server.get("args") or [])])]
            if not command[0]:
                return {"status": "failed", "detail": "no command is configured"}
            environment = {**os.environ, **{str(key): str(value) for key, value in expand(server.get("env") or {}).items()}}
            connection = _Stdio(command, environment, cwd)
            connection.call(_initialize(1), deadline)
            connection.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        elif transport == "http":
            if not server.get("url"):
                return {"status": "failed", "detail": "no URL is configured"}
            connection = _Http(str(expand(server["url"])), {str(key): str(value) for key, value in expand(server.get("headers") or {}).items()})
            connection.call(_initialize(1), deadline)
            connection.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, deadline)
        else:
            return {"status": "unknown", "detail": f"the {transport or 'unknown'} transport is not checked here"}
        tools: list[dict[str, str]] = []
        cursor = None
        for page in range(MAX_PAGES):
            result = connection.call({"jsonrpc": "2.0", "id": 2 + page, "method": "tools/list",
                                      "params": {"cursor": cursor} if cursor else {}}, deadline)
            tools += _tools(result)
            cursor = result.get("nextCursor") if isinstance(result, dict) else None
            if not cursor or len(tools) >= MAX_TOOLS:
                break
        return {"status": "connected", "toolCount": len(tools), "tools": tools[:MAX_TOOLS]}
    except HttpStatusError as error:
        return {"status": "needs-auth" if error.code in (401, 403) else "failed", "detail": f"HTTP {error.code}"}
    except (OSError, ValueError, TimeoutError, ConnectionError, http.client.HTTPException) as error:
        return {"status": "failed", "detail": str(error)[:300] or type(error).__name__}
    finally:
        if connection is not None:
            connection.close()


def probe_all(servers: list[dict[str, Any]], cwd: Path, timeout: float = TIMEOUT_SECONDS) -> None:
    """Probe the enabled, checkable servers in parallel and merge each result into its entry."""
    def run(entry: dict[str, Any]) -> None:
        entry.update(probe(entry.pop("definition"), cwd, timeout))
    threads = []
    for entry in servers:
        if entry.get("definition") is None:
            continue
        if entry.get("enabled") is False:
            entry.pop("definition")
            continue
        thread = threading.Thread(target=run, args=(entry,), daemon=True)
        thread.start()
        threads.append((thread, entry))
    for thread, entry in threads:
        thread.join(timeout + 3)
        if thread.is_alive():
            entry.pop("definition", None)
            entry.update({"status": "failed", "detail": "no answer within the time limit"})
