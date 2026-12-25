"""Worker liveness: the heartbeat file a running worker rewrites at a fixed interval.

The host script binds `runtime` (itself) as the first argument, so its compatibility name
`runtime.Heartbeat(path, state_path, interval)` keeps the original signature and host patches of
`now` and the process identity probes apply.

The worker also follows its run's event log (unit E3): new provider events reach the run's `events` screen snapshot
at once, because the live display reads only that snapshot. Where the OS can watch the run directory
(`system.watch`) a write to `events.jsonl` wakes the follower; elsewhere it stats the log every `EVENTS_INTERVAL`.
A tick publishes the screen snapshots only when a state write left a change mark since the last publish.
"""
from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from typing import Any

from storage import screen_changes
from system import watch as file_watch

# How often the worker looks for new provider events to append to the `events` snapshot (a stat when none arrived)
# when the OS gives no file watch.
EVENTS_INTERVAL = 0.025
# With a watch, a write wakes the follower at once; this only bounds how long a lost notification goes unseen.
EVENTS_WATCH_FALLBACK = 1.0


class Heartbeat:
    def __init__(self, runtime, path: Path, state_path: Path, interval: float) -> None:
        self.runtime = runtime
        self.path = path
        self.state_path = state_path
        self.interval = interval
        self.stop_event = threading.Event()
        self.sequence = 0
        self.status = "queued"
        self.attempt = 0
        self.codex_pid: int | None = None
        self.codex_identity: dict[str, Any] | None = None
        self.worker_identity = self.runtime.process_identity(os.getpid())
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.events_thread = threading.Thread(target=self._follow_events, daemon=True)
        self.events_sync: Any = None
        self.events_watch: file_watch.Watch | None = None

    def start(self) -> None:
        self._write()
        self.thread.start()
        self.events_thread.start()

    def update(
        self,
        *,
        status: str,
        attempt: int,
        codex_pid: int | None,
        codex_identity: dict[str, Any] | None = None,
    ) -> None:
        with self.lock:
            self.status = status
            self.attempt = attempt
            self.codex_pid = codex_pid
            self.codex_identity = codex_identity
        self._write()
        self._sync_events()  # A finished run's last events are in its snapshot before its end is published.
        self._publish()

    def close(self) -> None:
        self.stop_event.set()
        if self.events_watch is not None:
            self.events_watch.wake()
        self.thread.join(timeout=max(1.0, self.interval * 2))
        self.events_thread.join(timeout=1.0)
        self._sync_events()  # The run's last events, written just before it ended.
        self._write()

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval):
            with contextlib.suppress(Exception):
                self._write()
            self._tick_publish()

    def _follow_events(self) -> None:
        events = self.state_path.parent / "events.jsonl"
        watch = file_watch.open_watch()
        if watch is not None and not watch.add(events.parent, ("events.jsonl",)):
            watch.close()
            watch = None
        self.events_watch = watch
        seen = -1
        try:
            while not self.stop_event.is_set():
                try:
                    size = events.stat().st_size
                except OSError:
                    size = None
                if size is not None and size != seen:
                    seen = size
                    self._sync_events()
                if watch is None:
                    self.stop_event.wait(EVENTS_INTERVAL)
                else:
                    watch.wait(EVENTS_WATCH_FALLBACK)
        finally:
            if watch is not None:
                self.events_watch = None
                watch.close()

    def _sync_events(self) -> None:
        with contextlib.suppress(Exception):
            if self.events_sync is None:
                self.events_sync = self.runtime.screen_publish.run_events(self.state_path) or False
            if self.events_sync:
                self.events_sync()

    def _publish(self) -> None:
        """Rewrite the screen snapshots the worker's state writes marked (P8): at each status update, which follows
        the state write of its transition (unit E3), and at each tick for the writes between them."""
        with contextlib.suppress(Exception):
            self.runtime.screen_publish.publish_quietly(path=self.state_path)

    def _tick_publish(self) -> None:
        """A tick's publish when a change mark is waiting; with no mark the publish would find nothing to write."""
        if self._marked():
            self._publish()

    def _marked(self) -> bool:
        # <runtime root>/agents/<agent>/runs/<run>/state.json; the marks folder is the one `screen_changes.mark` writes.
        try:
            folder = self.state_path.parents[4] / screen_changes.DIRECTORY / screen_changes.CHANGES
        except IndexError:
            return True  # Not a runtime run path: publish as before.
        try:
            with os.scandir(folder) as entries:
                return any(True for _ in entries)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True  # Unknown: publish as before.

    def _write(self) -> None:
        with self.lock:
            self.sequence += 1
            value = {
                "schemaVersion": self.runtime.SCHEMA_VERSION,
                "runId": self.state_path.parent.name,
                "attempt": self.attempt,
                "sequence": self.sequence,
                "status": self.status,
                "workerPid": os.getpid(),
                "workerIdentity": self.worker_identity,
                "codexPid": self.codex_pid,
                "codexIdentity": self.codex_identity,
                "observedAt": self.runtime.now(),
            }
        self.runtime.atomic_write_json(self.path, value)
        self.runtime.process_identity_status(value.get("codexIdentity"))  # result unused, but the identity probe stays: it can raise and tests patch it
