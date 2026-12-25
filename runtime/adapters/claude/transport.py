"""Claude print adapter. The parent runtime owns persistence and process containment.

Execution policies map to the nearest Claude permission mode (see policy.PERMISSION_MODES);
Claude tool permissions are not an implementation of Codex's filesystem/network sandbox.
Launch arguments live in command.py and stream translation in events.py.
"""
from __future__ import annotations

import contextlib
import json
import re
import os
from pathlib import Path
import signal
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from adapters.claude.command import (  # noqa: F401 - re-exported for callers and tests
    EXECUTE_REQUEST, PLAN_MODES, PLAN_REQUEST, build_command, cli_command, planning_phases, setup_messages,
)
from adapters.claude import control as approvals
from adapters.claude.control import goal_record, publish_goal
from adapters.claude.events import Events, tool_output  # noqa: F401
from adapters.plan_progress import plan_progress
from adapters.claude.policy import validate
from execution.conversation import checkpoints, fork as conversation_fork
from execution.providers.permissions import Broker
from execution.prompts import PromptParts
from storage import paths as runtime_paths
from storage.errors import ContractError
from storage.files import now, safe_read_json
from storage import trace

# How long a session may take to exit by itself after its result before it is stopped.
RESULT_EXIT_GRACE_SECONDS = 3
# Claude Code 2.1.233+ offers its to-do tools (TaskCreate/TaskUpdate, or TodoWrite) only on older models unless a
# session opts in (code.claude.com/docs/en/agent-sdk/todo-tracking, checked 2026-11-11). Step progress wraps those
# tools (contract WC-cli-feature-parity F18), so every run opts in.
TODO_TOOLS_ENVIRONMENT = {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}
# Claude Code's own file checkpoints, restored later through its `rewind_files` control request (contract F14).
FILE_CHECKPOINT_ENVIRONMENT = {"CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING": "1"}
# The tools alone are not enough: current models seldom keep a list unprompted (observed 2026-11-11 on Haiku 5.5 and
# Opus 5.5, including a five-step request with this request present only as a hint), so ask for it plainly.
TASK_LIST_INSTRUCTION = ("\n\nStep progress: before you start a request with three or more distinct steps, call TaskCreate "
                         "once for each step (TaskCreate and TaskUpdate are deferred; load them with ToolSearch "
                         "\"select:TaskCreate,TaskUpdate\" first). Then mark each step in_progress when you start it and "
                         "completed when it is done with TaskUpdate. Agent Factory shows this list to the user as the "
                         "run's progress; without it the user sees none.")


# Step progress from Claude Code's own Task tools (contract WC-cli-feature-parity F18: wrap what the CLI offers).
# Current Claude models get TaskCreate/TaskUpdate instead of TodoWrite once a session opts in
# (`CLAUDE_CODE_ENABLE_TODO_TOOLS=1`). TaskCreate adds one task and its result names the assigned ID; TaskUpdate changes
# one task by ID. Only main-thread calls that succeeded and tasks created in this run are counted; an update to a task
# this run never saw is not guessed. Shapes were recorded from Claude Code 2.1.316.
TASK_TOOLS = ("TaskCreate", "TaskUpdate")
# TaskCreate's result text names the ID it assigned, e.g. "Task #3 created successfully: Build".
TASK_CREATED = re.compile(r"\ATask #(\S+) created\b")


class TaskProgress:
    """Follow one Claude session's Task tool calls and turn each change into a `plan.progress` event."""

    def __init__(self):
        self.calls = {}
        self.tasks = {}

    def observe(self, event):
        """`plan.progress` events for one raw stream-json event; subagent (Agent tool) calls are not counted."""
        if not isinstance(event, dict) or event.get("type") not in ("assistant", "user") or event.get("parent_tool_use_id"):
            return []
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return []
        results = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_result"]
        progress = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if event["type"] == "assistant" and block.get("type") == "tool_use" and block.get("name") in TASK_TOOLS:
                arguments = block.get("input")
                self.calls[block.get("id")] = (block["name"], arguments if isinstance(arguments, dict) else {})
            elif event["type"] == "user" and block.get("type") == "tool_result":
                call = self.calls.pop(block.get("tool_use_id"), None)
                if call is None or block.get("is_error"):
                    continue
                # The structured result belongs to the whole message, so it identifies a task only for a lone result.
                structured = event.get("tool_use_result") if len(results) == 1 else None
                change = self.apply(call, tool_output(block.get("content")), structured)
                if change:
                    progress.append(change)
        return progress

    def apply(self, call, output, structured):
        name, arguments = call
        if name == "TaskCreate":
            created = TASK_CREATED.match(output)
            task = structured.get("task") if isinstance(structured, dict) else None
            task_id = created.group(1) if created else task.get("id") if isinstance(task, dict) else None
            if not isinstance(task_id, str) or not task_id:
                return None
            self.tasks[task_id] = {"content": arguments.get("subject"), "activeForm": arguments.get("activeForm"),
                                   "status": "pending"}
        else:
            task_id = str(arguments.get("taskId", ""))
            task = self.tasks.get(task_id)
            if task is None:
                return None
            if arguments.get("status") == "deleted":
                del self.tasks[task_id]
            else:
                for field, key in (("subject", "content"), ("activeForm", "activeForm"), ("status", "status")):
                    if isinstance(arguments.get(field), str):
                        task[key] = arguments[field]
        return plan_progress(list(self.tasks.values()))


def descendants(pid):
    """Process IDs started under pid, found through /proc; empty where /proc is unavailable."""
    children = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="ascii", errors="replace")
            parent = int(stat[stat.rindex(")") + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
    found, pending = [], [pid]
    while pending:
        for child in children.get(pending.pop(), []):
            found.append(child)
            pending.append(child)
    return found


def stop_after_result(state, process, phase):
    """End the session once its result is in; True when it had to be stopped.

    Claude Code keeps a print session alive while background tasks it started still run and resumes the turn when they
    finish (observed 2026-10-18: a Worker reported that it had not written a file, wrote it 80 s later and reported
    again; only the first result was recorded). The first result ends the request, so the session and every process it
    started stop before anything can act unrecorded."""
    try:
        process.wait(timeout=RESULT_EXIT_GRACE_SECONDS)
        return False
    except subprocess.TimeoutExpired:
        pass
    stray = descendants(process.pid)
    trace.record(state, "provider.process.stopped_after_result", phase=phase, descendants=len(stray))
    process.terminate()
    for pid in stray:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    return True


def finish_planning(state, structured, *, execute_next):
    from tasks.plan_receipt import finish_planning as finish
    return finish(state, structured, execute_next=execute_next, provider="Claude", emit=emit)


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


class GoalTracker:
    """Record the Goal Claude confirmed for this run and its outcome."""
    def __init__(self, session, state):
        self.session, self.state = session, state
        self.objective = state.get("goalObjective")
        self.clearing = not self.objective and bool(session.get("goal"))
        self.confirmed = False
        self.session_id = None

    def publish(self, goal, error=None):
        publish_goal(self.state, self.session, goal, now(), error)
        emit({"type": "goal.updated", "thread_id": self.session_id, "goal": goal})
        if error:
            emit({"type": "goal.error", "message": error})

    def observe(self, events):
        """Publish once Claude answers the setup command, before the goal work streams."""
        if self.confirmed or not events.visible or not events.setup_ids:
            return
        self.confirmed, self.session_id = True, events.session
        reply = " ".join(events.setup_replies).strip()
        if self.objective and not reply.startswith("Goal set:"):
            self.objective = None
            self.publish(None, "Claude did not set the Goal: " + (reply or "no confirmation"))
        elif self.objective:
            self.publish(goal_record(self.session_id, self.objective, "active"))
        elif self.clearing:
            self.publish(None)

    def finish(self, events, *, succeeded):
        if not self.objective or not self.confirmed:
            return
        result = events.result_event or {}
        usage = result.get("usage", {})
        tokens = sum(value for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
                     if type(value := usage.get(key)) is int and value >= 0)
        seconds = result.get("duration_ms")
        seconds = seconds // 1000 if type(seconds) is int and seconds >= 0 else 0
        # Claude stops successfully only after its Stop hook judged the condition met.
        complete = succeeded and isinstance(events.structured, dict) and events.structured.get("status") == "completed"
        self.publish(goal_record(self.session_id, self.objective, "complete" if complete else "paused",
                                 tokens=tokens, seconds=seconds))


def relay(state, process, events, phase, *, resumed, goal, tasks, prompts):
    """Translate one Claude process's stream until its result; answer its permission requests (`prompts`)."""
    for line in process.stdout:
        trace.provider_message(state, "receive", line, phase=phase)
        raw = json.loads(line)
        if prompts and prompts.handle(raw, process.stdin):
            continue
        translated = events.translate(raw)
        # A resumed execution phase re-announces the same thread; the runtime saw it already.
        if resumed and translated and translated[0].get("type") == "thread.started":
            translated = translated[2:]
        if goal is not None:
            goal.observe(events)
        if events.visible and not events.finished:
            translated += tasks.observe(raw)
        for event in translated:
            emit(event)
        if events.finished:
            break
    if prompts:
        with contextlib.suppress(OSError):
            process.stdin.close()


def main():
    process = None
    state = {}
    goal = events = None
    try:
        state = safe_read_json(Path(sys.argv[1]))
        runtime_paths.bind(state["runtimeBinding"])
        session = safe_read_json(Path(sys.argv[2]))
        validate({**session, **state.get("executionOptions", {})})
        parts = PromptParts.decode(sys.stdin.read())
        parts = PromptParts(parts.fixed + TASK_LIST_INSTRUCTION, parts.dynamic)
        # The host's Codex thread and Claude Code nesting markers must not describe this child.
        environment = {key: value for key, value in os.environ.items()
                       if key not in ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        from hooks import orchestrator_guard
        environment.pop(orchestrator_guard.ENV, None)
        environment.update(TODO_TOOLS_ENVIRONMENT)
        environment.update(FILE_CHECKPOINT_ENVIRONMENT)
        if orchestrator_guard.orchestrating(state, session):
            environment.update(orchestrator_guard.environment(state))
        phases = planning_phases(state)
        session_id = session.get("sessionId")
        # A forked agent's first run continues the source session from the fork point in a new session
        # (contract WC-cli-feature-parity F04); without a recorded point it gets the earlier conversation as text.
        fork = conversation_fork.pending(session)
        if fork and not (fork.get("point") or {}).get("assistantUuid"):
            parts = PromptParts(parts.fixed, conversation_fork.history_prefix(session) + parts.dynamic)
        goal = None
        tasks = TaskProgress()  # One list across the plan and execute phases of this session.
        for index, phase in enumerate(phases):
            command, message = cli_command({**session, "sessionId": session_id}, state, parts, phase)
            if index == 0:
                # The request message is the restore point of everything this run changes (F14).
                checkpoints.record_native(state, "claude", message["uuid"])
            if session_id is None and fork and (fork.get("point") or {}).get("assistantUuid"):
                command += ["--resume", fork["sessionId"], "--fork-session",
                            "--resume-session-at", fork["point"]["assistantUuid"]]
            setup = setup_messages(session, state, phase) if goal is None else []
            if setup:
                goal = GoalTracker(session, state)
            reference = trace.snapshot(state, "provider.delivery.requested",
                lambda command=command, setup=setup, message=message: {"fixed": Path(command[command.index("--append-system-prompt-file") + 1]).read_text(encoding="utf-8"),
                 "messages": [*setup, message]}, phase=phase, sessionId=session_id)
            trace.record(state, "provider.process.launching", phase=phase, command=command,
                         workingDirectory=session.get("workingDirectory", session["projectRoot"]))
            # No new session/group: parent runtime containment must include all descendants.
            process = subprocess.Popen(command, cwd=session.get("workingDirectory", session["projectRoot"]),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None, text=True,
                                       encoding="utf-8", env=environment)
            for line in (*setup, message):
                trace.provider_message(state, "send", line, phase=phase)
                process.stdin.write(json.dumps(line, ensure_ascii=False) + "\n")
            # An interactive permission mode answers Claude's permission requests on stdin until the result.
            prompts = approvals.mode_for(state, phase) and approvals.Approvals(Broker(state, session, "claude", emit))
            if prompts:
                process.stdin.flush()
            else:
                process.stdin.close()
            trace.record(state, "provider.delivery.written", phase=phase, snapshot=reference)
            events = Events(session_id, terminal=phase != "plan", request_id=message["uuid"],
                            setup_ids=[line["uuid"] for line in setup])
            relay(state, process, events, phase, resumed=bool(index), goal=goal if setup else None, tasks=tasks,
                  prompts=prompts)
            stopped = events.finished and stop_after_result(state, process, phase)
            # Output written after the result, or before the stop, is kept for the trace; it changes nothing.
            for line in process.stdout:
                trace.provider_message(state, "receive", line, phase=phase)
            code = process.wait()
            trace.record(state, "provider.process.exited", phase=phase, returnCode=code)
            if not events.acknowledged:
                raise ContractError("start_ack_missing", f"Claude exited with {code} before acknowledging the current request")
            if (code != 0 and not stopped) or not events.finished:
                raise ContractError("native_backend_error" if code else "result_missing",
                                    f"Claude exited with {code}; terminal result received: {events.finished}")
            if setup:
                goal.finish(events, succeeded=True)
            session_id = events.session
            process.stdout.close()
            if phase == "plan" and not finish_planning(state, events.structured, execute_next=len(phases) > 1):
                return 0
        return 0
    except (OSError, ValueError, KeyError, ContractError) as error:
        trace.exception(state, "provider.adapter.failed", error)
        if goal is not None:
            with contextlib.suppress(Exception):
                goal.finish(events, succeeded=False)
        emit({"type": "error", "message": str(error),
              "code": getattr(error, "code", "result_invalid" if isinstance(error, (ValueError, KeyError)) else "native_backend_error"),
              "stage": "adapter", "requestId": getattr(events, "request_id", None),
              "acceptance": "started" if events and events.acknowledged else "unknown"})
        return 1
    finally:
        # The run's end state bounds what a later rewind restores (contract F14).
        checkpoints.capture_after(state)
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if process.stdout:
                process.stdout.close()


if __name__ == "__main__":
    raise SystemExit(main())
