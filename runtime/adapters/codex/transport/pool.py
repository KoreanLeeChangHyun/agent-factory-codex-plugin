"""The Codex connection pool: one host per extension, leased workers per agent (split from transport, unit P5).

Workers build `Rpc` and `Bridge` through the package (`native.<name>`), the names callers and tests patch.
"""
from __future__ import annotations


import contextlib
import os
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from adapters.codex import transport as native
from adapters.codex.capabilities import NativeError
from adapters.codex import policy as codex_policy
from execution.prompts import PromptParts

# Workers start through the transport's launch path, as the host itself was started.
LAUNCHER = Path(__file__).resolve().parent.with_suffix(".py")


# A pool is owned by the extension's stdin pipe, never by an individual run.
# Workers retain their own containment and are exclusively leased per agent.
def connection_worker():
    runtime = native.bridge_services()
    rpc = None
    current = {}
    try:
        for line in sys.stdin:
            request = json.loads(line)
            state = runtime.safe_read_json(Path(request["statePath"]))
            runtime.runtime_paths.bind(state["runtimeBinding"])
            session = runtime.safe_read_json(Path(state["nativeSessionPath"]))
            current.update(state=state, session=session)
            if rpc is not None:
                from storage.trace import bind_protocol_observer
                bind_protocol_observer(rpc, state)
            if rpc is None:
                def factory():
                    command, environment = codex_policy.app_server(current["session"], current["state"])
                    return subprocess.Popen(command,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr,
                        text=True, encoding="utf-8", bufsize=1, env=environment)
                rpc = native.Rpc(factory(), process_factory=factory)
                rpc.guard_signature = codex_policy.guard_signature(state, session)
            elif rpc.guard_signature != codex_policy.guard_signature(state, session):
                # The hook and its arming variable are process-wide; switch them with the run's mode.
                rpc.restart_owned()
                rpc.guard_signature = codex_policy.guard_signature(state, session)
            prompt = PromptParts.decode(request["prompt"]) if request["parts"] else request["prompt"]
            bridge = native.Bridge(runtime, session, state, rpc)
            bridge.run(prompt)
            rpc.retained_thread = bridge.thread_id
            # A cancelled turn must not continue in a retained server.
            if runtime.safe_read_json(Path(request["statePath"])).get("cancelRequested"):
                native.emit({"poolDone": True, "reusable": False})
                return 0
            native.emit({"poolDone": True, "reusable": True})
            # Complete the accepted request before preparing the next connection.
            # Only initialize a fresh server here: no thread, model call or tool.
            # A subsequent request remains serial and applies its own configuration.
            try:
                rpc.restart_owned()
                rpc.retained_thread = None
            except Exception as error:
                # The preceding terminal response has already been delivered.
                # Do not emit another result or replay a queued request on failure.
                print(f"Codex connection preparation failed: {error}", file=sys.stderr, flush=True)
                return 1
    except Exception as error:
        native.emit({"type": "error", "message": str(error)[:4000],
              "code": getattr(error, "code", "native_backend_error"),
              "stage": getattr(error, "stage", "adapter"), "turnId": getattr(error, "turn_id", None),
              "requestId": getattr(error, "request_id", None),
              "acceptance": "started"})
        native.emit({"poolDone": True, "reusable": False, "failed": True})
        return 1
    finally:
        if rpc is not None:
            with contextlib.suppress(Exception):
                rpc.process.stdin.close()
                rpc.process.terminate()
                rpc.process.wait(timeout=2)
    return 0


def pool_identity(state, session):
    # Include effective policy/configuration and runtime binding; never reuse a
    # loaded thread after privilege, provider, model, working directory or role changes.
    fields = ("codex", "projectRoot", "workingDirectory", "executionPolicy", "model",
              "reasoningEffort", "fast", "role", "taskMode", "nativeCapabilities", "goalMode")
    values = {key: session.get(key) for key in fields}
    return json.dumps([state["runtimeBinding"], state["agentId"], values], sort_keys=True)


def connection_host():
    import secrets
    import socket
    from system.containment import spawn_contained_process, release_contained_process, terminate_attempt_group
    token = secrets.token_hex(32)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    workers, lock = {}, threading.RLock()
    closing = threading.Event()

    def stop(worker):
        terminate_attempt_group(worker["process"], worker["identity"])
        for stream in (worker["process"].stdin, worker["process"].stdout):
            with contextlib.suppress(Exception):
                stream.close()

    def shutdown():
        # EOF is the extension lifetime signal, including crashes and reloads.
        sys.stdin.buffer.read()
        closing.set()
        # Closing a UI host must not cancel accepted background work. Drain
        # active leases; their run proxies still own cancellation and completion.
        while True:
            with lock:
                idle = [(key, worker) for key, worker in workers.items() if not worker["busy"]]
                for key, _ in idle:
                    del workers[key]
                active = bool(workers)
            for _, worker in idle:
                with contextlib.suppress(Exception):
                    stop(worker)
            if not active:
                break
            time.sleep(0.1)
        os._exit(0)

    def serve(connection):
        worker = None
        leased = False
        finished = threading.Event()
        disconnected = threading.Event()
        wire = connection.makefile("rwb")
        try:
            request = json.loads(wire.readline())
            if not secrets.compare_digest(str(request.pop("token", "")), token):
                raise NativeError("Invalid connection pool credential")
            runtime = native.bridge_services()
            state = runtime.safe_read_json(Path(request["statePath"]))
            session = runtime.safe_read_json(Path(state["nativeSessionPath"]))
            key = json.dumps([state["runtimeBinding"], state["agentId"]], sort_keys=True)
            fingerprint = pool_identity(state, session)
            with lock:
                if closing.is_set():
                    raise NativeError("Connection host is closing")
                worker = workers.get(key)
                if worker and worker["busy"]:
                    worker = None
                    raise NativeError("Agent connection already has an active request")
                if worker and (worker["fingerprint"] != fingerprint or worker["process"].poll() is not None):
                    stop(worker)
                    del workers[key]
                    worker = None
                if worker is None:
                    environment = {**os.environ, "AGENT_FACTORY_EXECUTION_POLICY": json.dumps(runtime.execution_policy.session_policy(session))}
                    environment.pop("AGENT_FACTORY_CODEX_POOL", None)
                    process, identity, barrier = spawn_contained_process(
                        [sys.executable, str(LAUNCHER), "--connection-worker"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr,
                        text=True, encoding="utf-8", env=environment,
                        cwd=session.get("workingDirectory", session["projectRoot"]))
                    worker = {"process": process, "identity": identity, "fingerprint": fingerprint, "busy": True}
                    workers[key] = worker
                    release_contained_process(process, identity, barrier)
                worker["busy"] = True
                leased = True

            def watch_disconnect():
                # The client sends nothing after its request. EOF during a turn
                # kills the worker's entire containment, not just the proxy.
                try:
                    connection.recv(1)
                except OSError:
                    pass
                disconnected.set()
                if not finished.is_set():
                    with contextlib.suppress(Exception):
                        stop(worker)
            threading.Thread(target=watch_disconnect, daemon=True).start()
            worker["process"].stdin.write(json.dumps(request) + "\n")
            worker["process"].stdin.flush()
            reusable = False
            for output in worker["process"].stdout:
                event = json.loads(output)
                if event.get("poolDone"):
                    reusable = event.get("reusable") is True and not disconnected.is_set() and not closing.is_set()
                    # Cleanup must complete before acknowledging a cancelled turn.
                    if not reusable:
                        stop(worker)
                    finished.set()
                    with lock:
                        wire.write(output.encode("utf-8"))
                        wire.flush()
                        if reusable:
                            worker["busy"] = False
                        elif workers.get(key) is worker:
                            del workers[key]
                    break
                wire.write(output.encode("utf-8"))
                wire.flush()
            else:
                raise NativeError("Retained Codex worker closed before completion; request was not replayed")
        except Exception as error:
            if leased:
                with contextlib.suppress(Exception):
                    stop(worker)
                with lock:
                    if workers.get(key) is worker:
                        del workers[key]
            finished.set()
            with contextlib.suppress(Exception):
                wire.write((json.dumps({"type": "error", "message": str(error)}) + "\n").encode())
                wire.flush()
        finally:
            finished.set()
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            wire.close()
            connection.close()

    threading.Thread(target=shutdown, daemon=True).start()
    native.emit({"port": listener.getsockname()[1], "token": token})
    while not closing.is_set():
        connection, _ = listener.accept()
        threading.Thread(target=serve, args=(connection,), daemon=True).start()
    return 0


def pooled_request():
    import socket
    endpoint = json.loads(os.environ["AGENT_FACTORY_CODEX_POOL"])
    request = {"statePath": str(Path(sys.argv[1]).resolve()), "prompt": sys.stdin.read(),
               "parts": sys.argv[2:] == ["--prompt-parts"], "token": endpoint["token"]}
    # No automatic replay: a disconnected request may already have started work.
    with socket.create_connection(("127.0.0.1", endpoint["port"])) as connection:
        with connection.makefile("rwb") as wire:
            wire.write((json.dumps(request) + "\n").encode())
            wire.flush()
            for line in wire:
                event = json.loads(line)
                if event.get("poolDone"):
                    return 1 if event.get("failed") else 0
                sys.stdout.write(line.decode("utf-8"))
                sys.stdout.flush()
    raise NativeError("Connection host closed before completion; request was not replayed")
