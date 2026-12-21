"""Long tool calls as MCP tasks (`io.modelcontextprotocol/tasks`).

A call from a client that declared the extension runs at once on its own
thread. One that outlasts `GRACE_SECONDS` is answered with a task, which the
client polls with `tasks/get`. Faster calls are answered as ever.

Tasks live in this process only and never touch the disk, because their
results hold mail. They are gone when the server stops.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .executor import CallCancelled, Cancel
from .jsonrpc import INVALID_PARAMS, JsonRpcError

GRACE_SECONDS = 5.0
# How long a task is kept from its creation, and at the least after its end.
TTL_SECONDS = 30 * 60
KEEP_SECONDS = 10 * 60
POLL_INTERVAL_MS = 2000
# Finished results count too: one can be several MB. A long call that finds no
# room is answered when it is done, as for a client without tasks.
MAX_TASKS = 32


class Call:
    """One tool call on its own thread.

    The thread is not a daemon: when a stdio client leaves, Python waits for it,
    so a change that has started finishes and its staged files are deleted.
    launchd does not wait for the HTTP server.
    """

    def __init__(self, work: Callable[[], dict[str, Any]], cancel: Cancel, *, write: bool):
        self.cancel = cancel
        self.write = write
        self.done = threading.Event()
        self._work = work
        self._result: dict[str, Any] = {}
        self.error: Exception | None = None
        self.ended = 0.0
        threading.Thread(target=self._run, name="mailctl-mcp-call").start()

    def _run(self) -> None:
        try:
            self._result = self._work()
        except Exception as exc:  # noqa: BLE001 - raised again where the call is answered
            self.error = exc
        self.ended = time.time()
        self.done.set()

    def result(self) -> dict[str, Any]:
        self.done.wait()
        if self.error is not None:
            raise self.error
        return self._result


def _stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Task:
    call: Call
    principal: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    created: float = field(default_factory=time.time)
    cancel_asked: float = 0.0

    def ttl(self) -> float:
        """Seconds from creation. A call that runs long still leaves time to fetch its result."""
        ended = self.call.ended if self.call.done.is_set() else time.time()
        return max(TTL_SECONDS, ended - self.created + KEEP_SECONDS)

    def describe(self) -> dict[str, Any]:
        """The spec's Task object, with the result or the error once there is one."""
        call = self.call
        outcome: dict[str, Any] = {}
        if not call.done.is_set():
            status, message = "working", "The call is running."
            if self.cancel_asked and call.write:
                message = "Cancel was requested, but a change that has started is not stopped. Its outcome will be reported."
        elif isinstance(call.error, CallCancelled):
            status, message = "cancelled", "Cancelled. Nothing was changed."
        elif isinstance(call.error, JsonRpcError):
            status, message = "failed", str(call.error)
            outcome["error"] = {"code": call.error.code, "message": message}
            if call.error.data is not None:
                outcome["error"]["data"] = call.error.data
        else:
            # A tool that failed (`isError`) is a completed call.
            status, message = "completed", "The call is finished."
            outcome["result"] = call.result()
        return {
            "taskId": self.id,
            "status": status,
            "statusMessage": message,
            "createdAt": _stamp(self.created),
            "lastUpdatedAt": _stamp(max(self.created, self.cancel_asked, call.ended)),
            "ttlMs": int(self.ttl() * 1000),
            "pollIntervalMs": POLL_INTERVAL_MS,
            **outcome,
        }


class TaskStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}

    def add(self, call: Call, principal: str) -> Task | None:
        """Keep the call as a task, or return None when the store is full."""
        with self._lock:
            if len(self._tasks) >= MAX_TASKS:
                return None
            task = Task(call, principal)
            self._tasks[task.id] = task
        self._expire_later(task)
        return task

    def get(self, task_id: Any, principal: str) -> Task:
        """The caller's task. Another caller's is as unknown as one that never was."""
        with self._lock:
            task = self._tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None or task.principal != principal:
            raise JsonRpcError(INVALID_PARAMS, "Task not found, or it has expired")
        return task

    def cancel(self, task_id: Any, principal: str) -> None:
        task = self.get(task_id, principal)
        if not task.call.done.is_set():
            task.cancel_asked = task.cancel_asked or time.time()
            task.call.cancel.cancel()

    def close(self) -> None:
        """The server is stopping, so nobody can fetch a result: stop reads and start nothing new."""
        with self._lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
        for task in tasks:
            task.call.cancel.cancel()

    def _expire_later(self, task: Task) -> None:
        """Drop the task, and the mail in its result, when its time is up, even if nobody asks again."""
        left = task.created + task.ttl() - time.time()
        with self._lock:
            if left <= 0:
                self._tasks.pop(task.id, None)
            if task.id not in self._tasks:
                return
        timer = threading.Timer(left, self._expire_later, (task,))
        timer.daemon = True
        timer.start()


__all__ = ["Call", "TaskStore"]
