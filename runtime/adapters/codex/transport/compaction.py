"""In-place compaction of a Codex thread and the standby fork of a settled Main thread (split from transport, unit P5).

Callers reach these functions as `adapters.codex.transport.<name>`; tests patch them there.
"""
from __future__ import annotations


import contextlib
import os
import queue
import subprocess

from adapters.codex.capabilities import NativeError
from adapters.codex import policy as codex_policy
from adapters.codex.transport.rpc import Rpc

def compact_fork(rpc, session, source_thread_id, last_turn_id):
    """Fork a settled Main thread through its completed turn and compact only the fork.

    The source thread is not resumed or changed, so it keeps answering while this
    runs. Completion waits for the provider's own compaction result; failure and
    an exited server are reported, never treated as ready.
    """
    rpc.call("initialize", {"clientInfo": {"name": "agent_factory", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
    rpc.write({"method": "initialized"})
    params = {"threadId": source_thread_id, "excludeTurns": True,
              "cwd": session.get("workingDirectory", session["projectRoot"])}
    if last_turn_id:
        params["lastTurnId"] = last_turn_id
    if session.get("model"):
        params["model"] = session["model"]
    fork = (rpc.call("thread/fork", params, timeout=None).get("thread") or {}).get("id")
    if not isinstance(fork, str) or not fork or fork == source_thread_id:
        raise NativeError("Codex did not create a distinct forked thread")
    rpc.call("thread/compact/start", {"threadId": fork}, timeout=None)
    return {"threadId": fork, "usage": await_compaction(rpc, fork, "fork compaction")["last"]}


def await_compaction(rpc, thread_id, label):
    """Wait for the provider's own compaction result on one thread.

    Returns the usage Codex reported before the compaction turn (`before`, from the resumed thread), during it
    (`after`) and the last one overall (`last`); each is None when not reported. Failure and an exited server are
    reported, never treated as done.
    """
    turn_started = compacted = False
    usage = before = after = None

    def observed():
        return {"before": before, "after": after, "last": usage}
    while True:
        try:
            message = rpc.event()
        except queue.Empty:
            if rpc.process.poll() is not None:
                raise NativeError(f"Codex app-server exited before the {label} finished") from None
            continue
        params = message.get("params") or {}
        if params.get("threadId") != thread_id:
            continue
        method = message.get("method")
        if method == "turn/started":
            turn_started = True
        elif method == "thread/compacted" or (method == "item/completed"
                                               and (params.get("item") or {}).get("type") == "contextCompaction"):
            compacted = True
            if not turn_started:
                return observed()
        elif method == "thread/tokenUsage/updated":
            token_usage = params.get("tokenUsage") or {}
            last, window = (token_usage.get("last") or {}).get("totalTokens"), token_usage.get("modelContextWindow")
            if type(last) is int and type(window) is int and window > 0:
                usage = {"usedTokens": last, "contextWindowTokens": window}
                if turn_started:
                    after = usage
                else:
                    before = usage
        elif method == "turn/completed":
            status = (params.get("turn") or {}).get("status")
            if not compacted or status not in (None, "completed"):
                label_text = label[0].upper() + label[1:]
                raise NativeError(f"{label_text} did not complete (turn status {status!r})")
            return observed()


def compact_thread(rpc, session, thread_id):
    """Compact the session's own current thread in place (Human request 2026-11-16, message cc65f550).

    The thread keeps its identity, so the next turn continues from the compacted conversation. Only an idle
    session is compacted; the caller holds the dispatch lock, so no run resumes the thread meanwhile.
    """
    rpc.call("initialize", {"clientInfo": {"name": "agent_factory", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
    rpc.write({"method": "initialized"})
    params = {"threadId": thread_id, "cwd": session.get("workingDirectory", session["projectRoot"])}
    if session.get("model"):
        params["model"] = session["model"]
    resumed = (rpc.call("thread/resume", params, timeout=None).get("thread") or {}).get("id")
    if resumed != thread_id:
        raise NativeError("Codex resumed a different session")
    rpc.call("thread/compact/start", {"threadId": thread_id}, timeout=None)
    usage = await_compaction(rpc, thread_id, "compaction")
    return {"threadId": thread_id, "before": usage["before"], "usage": usage["after"]}


def compact_thread_process(session):
    """Own one app-server for an in-place compaction. No turn runs tools, so no role guard is armed."""
    environment = dict(os.environ)
    environment.pop(codex_policy.orchestrator_guard.ENV, None)

    def factory():
        return subprocess.Popen([session["codex"], "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
                                env=environment)
    rpc = Rpc(factory(), process_factory=factory)
    try:
        return compact_thread(rpc, session, session["sessionId"])
    finally:
        with contextlib.suppress(Exception):
            rpc.process.stdin.close()
            rpc.process.terminate()
            rpc.process.wait(timeout=2)


def standby_continuity_text(continuity):
    """Original references for turns the previous native session answered after the fork point."""
    runs = (continuity or {}).get("deltaRuns") or []
    if not runs:
        return None
    lines = [
        "[Agent Factory conversation continuity] This same conversation now continues in a compacted copy of its "
        f"previous native session, taken through run {continuity.get('forkedThroughRunId')}. The previous session "
        "answered the later turns below after that copy. Before answering the request above, read each original "
        "request and result in order and treat them as part of this conversation. They are already handled: do not "
        "repeat, re-dispatch or re-approve their work; their tasks, approvals and cancellations keep their recorded owners.",
    ]
    lines.extend(f"- {run.get('runId')} ({run.get('status')}): request {run.get('requestPath')}; "
                 f"result {run.get('resultPath') or 'none'}; state {run.get('statePath')}" for run in runs)
    return "\n".join(lines)


def compact_fork_process(session, run, source_thread_id, last_turn_id):
    """Own one app-server for the standby fork; the source run's role/guard configuration applies."""
    def factory():
        command, environment = codex_policy.app_server(session, run)
        return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", bufsize=1, env=environment)
    rpc = Rpc(factory(), process_factory=factory)
    try:
        return compact_fork(rpc, session, source_thread_id, last_turn_id)
    finally:
        with contextlib.suppress(Exception):
            rpc.process.stdin.close()
            rpc.process.terminate()
            rpc.process.wait(timeout=2)
