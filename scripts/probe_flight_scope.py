#!/usr/bin/env python3
"""Check what the installed host's single-flight slot actually covers.

The slot exists to serialise engine runs. It used to be claimed before the
request was read and released after the reply was written, which put two things
inside it that do not belong:

  1. the caller's own socket I/O, which has no time limit, so a caller that was
     alive but stalled held the slot until it went away or the host restarted;
  2. every other operation, including the ones that start no engine, so
     `doctor` was refused exactly when the host was busy - which is when you
     run it.

No unit test reaches this: it needs a running, installed host and two
connections at once. Exit 0 if the checks that could run passed.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path

TIMEOUT = 5.0


def socket_path() -> Path:
    override = os.environ.get("MAILCTL_CAPABILITY_HOST_SOCKET", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Application Support" / "MailCTL" / "capability-host.sock"


def connect(path: Path) -> socket.socket:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(TIMEOUT)
    conn.connect(str(path))
    return conn


def send(conn: socket.socket, payload: dict) -> None:
    body = json.dumps(payload).encode()
    conn.sendall(struct.pack("!I", len(body)) + body)


def receive(conn: socket.socket) -> dict:
    header = b""
    while len(header) < 4:
        chunk = conn.recv(4 - len(header))
        if not chunk:
            raise EOFError("host closed the connection")
        header += chunk
    (length,) = struct.unpack("!I", header)
    body = b""
    while len(body) < length:
        chunk = conn.recv(length - len(body))
        if not chunk:
            raise EOFError("host closed the connection mid-frame")
        body += chunk
    return json.loads(body)


def ask(path: Path, payload: dict) -> tuple[dict, float]:
    started = time.monotonic()
    conn = connect(path)
    try:
        send(conn, payload)
        return receive(conn), time.monotonic() - started
    finally:
        conn.close()


STATUS = {"protocolVersion": 1, "operation": "status"}


def run_payload(limit: int) -> dict:
    return {
        "protocolVersion": 1,
        "operation": "run",
        "argv": ["inbox", "--limit", str(limit), "--json"],
        "deadlineEpoch": time.time() + 60,
    }


def refused(response: dict) -> bool:
    return response.get("code") == "capability_host_busy"


def main() -> int:
    path = socket_path()
    if not path.exists():
        print(f"skipped: no host socket at {path}")
        return 0
    try:
        connect(path).close()
    except OSError as exc:
        print(f"skipped: nothing listening on {path} ({exc})")
        return 0

    failed = 0

    print("== a. a stalled caller must not lock out the host ==")
    staller = connect(path)  # connects, sends nothing, stays alive
    try:
        time.sleep(0.05)
        response, elapsed = ask(path, STATUS)
        if refused(response):
            print("   FAIL: refused while one caller was merely stalled mid-sentence.")
            print("   The slot is claimed before the request is read, so it covers the")
            print("   caller's own I/O, which has no time limit.")
            failed = 1
        else:
            print(f"   ok: answered in {elapsed:.3f}s with a caller stalled")
    finally:
        staller.close()

    print()
    print("== b. status must answer while an engine run is in flight ==")
    outcome: dict = {}

    def busy_work() -> None:
        try:
            outcome["response"], outcome["elapsed"] = ask(path, run_payload(400))
        except Exception as exc:  # noqa: BLE001 - reported below
            outcome["error"] = exc

    worker = threading.Thread(target=busy_work)
    worker.start()
    time.sleep(0.02)
    try:
        response, elapsed = ask(path, STATUS)
        if refused(response):
            print("   FAIL: status was refused while a read was running.")
            print("   status starts no engine, so it does not need the slot. doctor is the")
            print("   command you run when the host is slow; it must not be the one thing")
            print("   the host refuses because the host is slow.")
            failed = 1
        else:
            print(f"   ok: status answered in {elapsed:.3f}s during a 400-message read")
    finally:
        worker.join()

    if "error" in outcome:
        print(f"   FAIL: the read itself failed: {outcome['error']!r}")
        failed = 1
    elif refused(outcome.get("response", {})):
        print("   note: the read was itself refused; another caller holds the slot")
    else:
        print(f"   ok: the read finished in {outcome['elapsed']:.3f}s, unaffected")

    print()
    print("All checks that could run passed." if not failed else "Some checks failed.")
    return failed


if __name__ == "__main__":
    sys.exit(main())
