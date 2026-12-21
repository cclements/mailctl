"""Run mailctl commands for MCP tools."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..broker import READ_CANCEL, HostedBrokerError, ReadCancel
from ..capability_policy import SKIP_ONBOARD_ENV, CapabilityPolicyError, validate_mcp_run_argv
from ..jsonutil import emit_error
from ..writes import WriteError
from .attachments import is_file_input
from .catalog import ToolSpec
from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .results import envelope


def _log_traceback() -> None:
    """Write the current exception's traceback to the process's own stderr."""
    stream = sys.__stderr__
    if stream is not None:
        stream.write("[mailctl mcp] " + traceback.format_exc())
        stream.flush()


def _force_json(argv: list[str]) -> list[str]:
    forced = list(argv)
    if "--json" not in forced and "--format=json" not in forced:
        forced.insert(0, "--json")
    if "--no-color" not in forced:
        forced.insert(0, "--no-color")
    return forced


# How the installed launcher starts MailCTL: the package's parent directory is
# put on sys.path by hand, because -I ignores PYTHONPATH and -S skips site.
_BOOTSTRAP = "import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('mailctl',run_name='__main__')"


def _child_argv(argv: list[str]) -> list[str]:
    """Start a child MailCTL the way this process was started: same interpreter,
    same isolation flags, and this copy of the package first on its path."""
    flags = [flag for flag, on in (("-I", sys.flags.isolated), ("-S", sys.flags.no_site),
                                   ("-B", sys.flags.dont_write_bytecode)) if on]
    package_root = str(Path(__file__).resolve().parents[2])
    return [sys.executable, *flags, "-c", _BOOTSTRAP, package_root, "--json", "--no-color", *argv]


class CallCancelled(Exception):
    """The call was cancelled, and it changed nothing: it never ran, or it was a read."""


class Cancel:
    """One call's cancel switch, usable from any thread.

    A call still waiting for its turn never runs. A running read stops. A
    running change goes on: Mail may already have made it, so it ends with
    its true outcome.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._future: Future | None = None
        self._read: ReadCancel | None = None
        self.requested = False

    def cancel(self) -> None:
        with self._lock:
            self.requested = True
            if self._future is not None and not self._future.cancel() and self._read is not None:
                self._read.cancel()

    def submit(self, pool: ThreadPoolExecutor, read: ReadCancel | None, run: Callable, argv: list[str]) -> Future:
        with self._lock:
            if self.requested:
                raise CallCancelled
            self._read = read
            self._future = pool.submit(run, argv, read)
            return self._future


class Executor:
    def __init__(self, *, isolate: bool = False, remote: bool = False):
        self.isolate = isolate
        # True for the Tailscale endpoint: its callers are on other devices, so
        # a path they name is not a file they can see. See mcp/attachments.py.
        self.remote = remote
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mailctl-mcp")

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def check_draft(self, spec: ToolSpec, arguments: dict[str, Any]) -> None:
        """Raise what the draft would be refused for, as far as its missing files do not matter.

        It runs before a client uploads anything: the recipients, the account,
        the template, and the message a reply or forward answers are looked up
        the way the command itself will. Mail is asked nothing.
        """
        from ..cli import build_parser
        from ..drafts import build_request

        others = [item for item in arguments["attachments"] if not is_file_input(item)]
        _, cleanup = spec.prepare({**arguments, "attachments": others}, remote=self.remote)
        cleanup()
        argv = spec.argv(arguments)
        try:
            self._pool.submit(build_request, argv[0], build_parser().parse_args(argv)).result()
        except HostedBrokerError as exc:
            raise WriteError(str(exc), code=exc.code, exit_code=1, fix=exc.extra.get("fix")) from exc

    def call_tool(
        self,
        spec: ToolSpec,
        arguments: dict[str, Any],
        *,
        files: dict[str, bytes | Path] | None = None,
        cancel: Cancel | None = None,
    ) -> dict[str, Any]:
        cleanup = None
        if spec.prepare is not None:
            arguments, cleanup = spec.prepare(arguments, remote=self.remote, files=files)
        try:
            argv = spec.argv(arguments)
            if spec.name == "mailctl_run":
                try:
                    argv = validate_mcp_run_argv(argv)
                except CapabilityPolicyError as exc:
                    raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
            return self.run(argv, tool=spec.name, limit=spec.result_limit, write=spec.is_write, cancel=cancel)
        finally:
            if cleanup is not None:
                cleanup()

    def run(
        self,
        argv: list[str],
        *,
        tool: str = "mailctl_run",
        limit: int | None = None,
        write: bool = False,
        cancel: Cancel | None = None,
    ) -> dict[str, Any]:
        argv = _force_json(argv)
        started = time.perf_counter()
        cancel = cancel or Cancel()
        # Only a read can be stopped once it runs.
        read = None if write else ReadCancel()
        try:
            exit_code, stdout, stderr = cancel.submit(self._pool, read, self._invoke, argv).result()
        except CancelledError:
            raise CallCancelled from None
        if read is not None and cancel.requested:
            raise CallCancelled
        return envelope(
            tool=tool,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=time.perf_counter() - started,
            limit=limit,
            write=write,
        )

    def _invoke(self, argv: list[str], read: ReadCancel | None = None) -> tuple[int, str, str]:
        env = os.environ.copy()
        env[SKIP_ONBOARD_ENV] = "1"
        if self.isolate:
            completed = subprocess.run(
                _child_argv(argv),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            return completed.returncode, completed.stdout, completed.stderr

        from mailctl.cli import main as cli_main

        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = 0
        old = os.environ.get(SKIP_ONBOARD_ENV)
        os.environ[SKIP_ONBOARD_ENV] = "1"
        stoppable = READ_CANCEL.set(read)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    exit_code = int(cli_main(["--json", "--no-color", *argv]) or 0)
                except SystemExit as exc:
                    if isinstance(exc.code, int):
                        exit_code = exc.code
                    elif exc.code is not None:
                        exit_code = 1
                        stderr.write(str(exc.code))
                except Exception as exc:  # noqa: BLE001
                    exit_code = 1
                    # The caller gets one short JSON error; the traceback,
                    # which names files and values on this Mac, goes to the
                    # server's own log.
                    _log_traceback()
                    emit_error(code="internal", message=f"MailCTL failed inside the MCP server ({type(exc).__name__}).")
        finally:
            READ_CANCEL.reset(stoppable)
            if old is None:
                os.environ.pop(SKIP_ONBOARD_ENV, None)
            else:
                os.environ[SKIP_ONBOARD_ENV] = old
        return exit_code, stdout.getvalue(), stderr.getvalue()
