"""Newline-delimited JSON-RPC over stdin/stdout."""

from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TextIO

from .executor import Cancel
from .jsonrpc import INVALID_REQUEST, JsonRpcError, encode, error_response, is_notification, parse_line
from .server import Dispatcher, batch_error


# Answered by the reading thread. `initialize` sets what later messages mean,
# and the task methods never wait, so calls that fill the pool cannot hold
# them up. A list, because a client can send a method that is not hashable.
_AT_ONCE = ["initialize", "tasks/get", "tasks/update", "tasks/cancel"]


class _StdoutSink:
    encoding = "utf-8"
    errors = "replace"

    def write(self, data: str) -> int:
        return len(data)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def hijack_stdout() -> TextIO:
    rpc_fd = os.dup(1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    sys.stdout = _StdoutSink()
    return os.fdopen(rpc_fd, "w", encoding="utf-8", buffering=1)


def hijack_stdin() -> TextIO:
    """Keep the JSON-RPC stream to this process. A tool can start `claude`,
    `codex` or `launchctl`; a child that inherited the stream could read a
    request meant for the server, and both sides would wait forever."""
    rpc_fd = os.dup(0)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    return os.fdopen(rpc_fd, "r", encoding="utf-8", errors="replace")


def serve_stdio(
    dispatcher: Dispatcher,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    max_workers: int = 4,
) -> int:
    if stdout is None:
        stdout = hijack_stdout()
    if stdin is None:
        stdin = hijack_stdin()
    write_lock = threading.Lock()

    def send(payload: Any) -> None:
        if payload is None:
            return
        with write_lock:
            stdout.write(encode(payload) + "\n")
            stdout.flush()

    def answer(message: Any, cancel: Cancel) -> None:
        send(dispatcher.handle(message, cancel=cancel))

    def answer_batch(batch: list[Any], cancels: list[Cancel]) -> None:
        answers = [dispatcher.handle(message, cancel=cancel) for message, cancel in zip(batch, cancels)]
        send([response for response in answers if response is not None] or None)

    pool = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="mailctl-mcp-rpc")
    try:
        for line in iter(stdin.readline, ""):
            if not line.strip():
                continue
            try:
                payload = parse_line(line)
            except JsonRpcError as exc:
                send(error_response(None, exc.code, str(exc)))
                continue
            if isinstance(payload, list):
                if not dispatcher.batch_allowed(payload):
                    send(batch_error())
                elif payload:
                    pool.submit(answer_batch, payload, list(map(dispatcher.expect, payload)))
                else:
                    send(error_response(None, INVALID_REQUEST))
            elif not isinstance(payload, dict):
                send(error_response(None, INVALID_REQUEST))
            elif is_notification(payload) or payload.get("method") in _AT_ONCE:
                answer(payload, dispatcher.expect(payload))
            else:
                # `expect` runs here, so a cancel read next finds a call still waiting for a thread.
                pool.submit(answer, payload, dispatcher.expect(payload))
    finally:
        pool.shutdown(wait=True)
        dispatcher.close()
    return 0
