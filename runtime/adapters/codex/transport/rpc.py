"""JSONL RPC with the Codex app-server: frames, the bounded frame queue and replies (split from transport, unit P5)."""
from __future__ import annotations


from collections import deque
import json
import queue
import subprocess
import threading
import time

from adapters.codex.capabilities import NativeError, RpcError

# Defer JSON decoding until consumption; normal execution has no payload ceiling.
MAX_RPC_FRAME_BYTES = None
MAX_RPC_QUEUE_BYTES = None


class FrameQueue(queue.Queue):
    def __init__(self):
        super().__init__()
        self.wire_bytes = 0

    def put(self, value):
        size = len(value) if isinstance(value, bytes) else 0
        with self.not_full:
            while MAX_RPC_QUEUE_BYTES is not None and self.wire_bytes + size > MAX_RPC_QUEUE_BYTES:
                self.not_full.wait()
            self._put(value)
            self.wire_bytes += size
            self.unfinished_tasks += 1
            self.not_empty.notify()

    def _get(self):
        value = super()._get()
        self.wire_bytes -= len(value) if isinstance(value, bytes) else 0
        return value


class Rpc:
    """JSONL RPC; unsolicited events are retained while awaiting replies."""
    def __init__(self, process, observer=None, process_factory=None):
        self.process_factory = process_factory
        self.observer = observer
        self.process = process
        self.incoming = FrameQueue()
        self.pending = deque()
        self.pending_bytes = 0
        self.last_frame = b""
        self.serial = 0
        self.initialized = False
        self.server_request_handler = None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def restart_owned(self):
        """Replace only this adapter's child; never reuse a loaded thread config."""
        if self.process_factory is None:
            raise NativeError("Owned app-server reload is unavailable")
        old_pid = self.process.pid
        self.process.stdin.close()
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired as error:
            raise NativeError("Owned app-server did not stop; refusing competing thread owner") from error
        self.reader.join(timeout=1)
        if self.reader.is_alive():
            raise NativeError("Owned app-server reader did not stop")
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()
        factory, observer, server_request_handler = self.process_factory, self.observer, self.server_request_handler
        if observer:
            observer("owned-restart", {"stoppedPid": old_pid, "pendingCount": len(self.pending)})
        self.__init__(factory(), observer=observer, process_factory=factory)
        self.server_request_handler = server_request_handler
        self.call("initialize", {"clientInfo": {"name": "agent_factory", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
        self.write({"method": "initialized"})
        self.initialized = True

    def _read(self):
        try:
            while True:
                stream = getattr(self.process.stdout, "buffer", self.process.stdout)
                line = stream.readline() if MAX_RPC_FRAME_BYTES is None else stream.readline(MAX_RPC_FRAME_BYTES + 1)
                if not line:
                    raise NativeError("Codex app-server closed its event stream")
                if isinstance(line, str):
                    line = line.encode("utf-8")
                if MAX_RPC_FRAME_BYTES is not None and len(line) > MAX_RPC_FRAME_BYTES:
                    raise NativeError(f"Codex app-server frame exceeds {MAX_RPC_FRAME_BYTES} bytes "
                                      f"(received at least {len(line)} bytes)")
                self.incoming.put(line)
        except Exception as error:
            self.incoming.put(error)

    def write(self, value):
        if self.observer is not None:
            self.observer("send", value)
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def receive(self, timeout=0.2):
        while True:
            value = self.incoming.get(timeout=timeout)
            if isinstance(value, Exception):
                if self.observer is not None:
                    self.observer("read-error", {"message": str(value)})
                raise value
            self.last_frame = value
            try:
                value = json.loads(value)
            except (ValueError, UnicodeError):
                if self.observer is not None:
                    self.observer("receive-invalid", value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value)
                raise
            if self.observer is not None:
                self.observer("receive", value)
            if not isinstance(value, dict):
                raise NativeError("Invalid app-server message")
            if "method" not in value or "id" not in value:
                return value
            result = self.server_request_handler(value["method"], value.get("params")) if self.server_request_handler else None
            if result is None:
                # Interactive approvals cannot be silently granted by a background host.
                self.write({"id": value["id"], "error": {"code": -32601, "message": "Interactive request unsupported in managed run; use Human input"}})
                raise NativeError(f"Codex requested interactive input: {value['method']}")
            self.write({"id": value["id"], "result": result})

    def call(self, method, params, timeout=None):
        self.serial += 1
        request_id = self.serial
        self.write({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout if timeout else float("inf")
        next_observation = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                value = self.receive(min(0.2, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                if self.process.poll() is not None:
                    error = NativeError(f"{method}: app-server exited before acknowledgement; reconcile before replay")
                    error.code, error.stage, error.request_id = "rpc_disconnected", method, request_id
                    raise error from None
                if time.monotonic() >= next_observation:
                    next_observation = time.monotonic() + 30
                    emit({"type": "rpc.waiting", "requestId": request_id, "method": method,
                          "acceptance": "unknown", "processAlive": True,
                          "nextAction": "Observe or cancel this owned request; do not submit a duplicate"})
                continue
            if value.get("id") == request_id:
                self.last_frame = b""
                if "error" in value:
                    raise RpcError(method, value["error"])
                return value.get("result", {})
            if MAX_RPC_QUEUE_BYTES is not None and self.pending_bytes + len(self.last_frame) > MAX_RPC_QUEUE_BYTES:
                raise NativeError("Too many pending app-server notifications")
            self.pending.append(self.last_frame)
            self.pending_bytes += len(self.last_frame)
        raise NativeError(f"{method} timed out; do not replay an ambiguous operation")

    def event(self):
        if not self.pending:
            try:
                return self.receive()
            finally:
                self.last_frame = b""
        frame = self.pending.popleft()
        self.pending_bytes -= len(frame)
        return json.loads(frame)


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)
