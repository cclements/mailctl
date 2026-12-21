"""Transport-agnostic MCP dispatcher."""

from __future__ import annotations

import os
import sys
import traceback
from typing import Any

from ..jsonutil import dumps
from ..writes import WriteError
from . import tasks
from .attachments import HTTP_INLINE_MAX_BYTES, INLINE_MAX_BYTES, check_files, refuse_null_data
from .catalog import TOOLS, TOOLS_BY_NAME, ToolSpec
from .context import (
    RESOURCE_NOT_FOUND,
    attachment_blocks,
    prompt_get,
    prompts_list,
    resource_argv,
    resource_contents,
    resource_templates_list,
    resources_list,
)
from .executor import CallCancelled, Cancel, Executor
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcError,
    error_response,
    is_notification,
    result_response,
    validate_request,
)
from .protocol import (
    BATCH_LEGACY_VERSIONS,
    FILES_EXTENSION,
    SERVER_INFO_META,
    SERVER_INSTRUCTIONS,
    TASK_METHODS,
    TASKS_EXTENSION,
    ProtocolContext,
    context_for_message,
    missing_extension,
    server_capabilities,
    server_info_with_icon,
    wrap_result,
)
from .results import envelope, text_content
from .schema import validate_arguments
from .skills import SKILL_SCHEME, read_skill_file, skill_get, skills_list
from .uploads import UploadStore

_DEBUG = os.environ.get("MAILCTL_MCP_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}


def debug(message: str) -> None:
    """Log to the process's own stderr, never to `sys.stderr`.

    While a tool call runs, `sys.stderr` is that call's buffer, which must
    hold one JSON error, and a request on another thread logs at the same time.
    """
    stream = sys.__stderr__
    if _DEBUG and stream is not None:
        stream.write(f"[mailctl mcp] {message}\n")
        stream.flush()


def _internal_error(method: str) -> JsonRpcError:
    """Log the current exception and return what the caller is told of it.

    The detail can name files and values on this Mac, so it goes to the
    server's own log, and the caller gets a fixed message.
    """
    stream = sys.__stderr__
    if stream is not None:
        stream.write(f"[mailctl mcp] internal error in {method}:\n{traceback.format_exc()}")
        stream.flush()
    return JsonRpcError(INTERNAL_ERROR, "Internal error in the MailCTL MCP server")


class Dispatcher:
    """Answers MCP messages. `handle` may run on several threads at once.

    `uploads` is the HTTP endpoint's store of uploaded files. stdio has none:
    the Files extension lets it take files inline only. `one_client` is false
    where requests of several clients share this object, and their request
    ids with it, so a cancel by request id could stop another client's call.
    """

    def __init__(
        self,
        *,
        executor: Executor | None = None,
        client_id: str | None = None,
        uploads: UploadStore | None = None,
        one_client: bool = True,
    ):
        self.executor = executor or Executor()
        self.client_id = client_id
        self.uploads = uploads
        self.one_client = one_client
        self.tasks = tasks.TaskStore()
        self.max_inline = INLINE_MAX_BYTES if uploads is None else HTTP_INLINE_MAX_BYTES
        self.legacy_version: str | None = None
        self.legacy_capabilities: dict[str, Any] = {}
        self._running: dict[Any, Cancel] = {}

    def close(self) -> None:
        """End the tasks of a server that is stopping."""
        self.tasks.close()

    def expect(self, message: Any) -> Cancel:
        """Make a request cancellable from the moment it is read, before a thread is free to answer it."""
        cancel = Cancel()
        request_id = message.get("id") if isinstance(message, dict) else None
        if self.one_client and isinstance(request_id, (str, int)):
            self._running[request_id] = cancel
        return cancel

    def handle(
        self, message: Any, *, principal: str = "local", cancel: Cancel | None = None
    ) -> dict[str, Any] | None:
        """Answer one message, or return None when it gets no answer.

        `principal` names the authenticated caller. Uploads and tasks belong
        to the one that made them. `cancel` is what `expect` returned, when the
        message waited for a thread.
        """
        cancel = cancel or self.expect(message)
        try:
            return self._answer(message, principal, cancel)
        finally:
            request_id = message.get("id") if isinstance(message, dict) else None
            if isinstance(request_id, (str, int)) and self._running.get(request_id) is cancel:
                self._running.pop(request_id, None)

    def _answer(self, message: Any, principal: str, cancel: Cancel) -> dict[str, Any] | None:
        try:
            request = validate_request(message)
        except JsonRpcError as exc:
            # Only a well-formed message without an id is a notification, so
            # anything that fails this check gets an answer.
            return error_response(exc.request_id, exc.code, str(exc), data=exc.data)
        request_id = request.get("id")
        method = request["method"]
        notification = is_notification(request)
        try:
            context = context_for_message(
                request, legacy_version=self.legacy_version, legacy_capabilities=self.legacy_capabilities
            )
            if notification:
                debug(f"notification {method}")
                if method == "notifications/cancelled":
                    self._cancel_request(request.get("params") or {})
                return None
            debug(f"request {request_id} {method}")
            result = self._dispatch(method, request, context, principal, cancel)
        except CallCancelled:
            if cancel.requested:
                return None  # The client cancelled this request and expects no answer.
            return error_response(request_id, INTERNAL_ERROR, "The MailCTL MCP server is stopping; the call did not run")
        except JsonRpcError as exc:
            if notification:
                return None
            return error_response(request_id, exc.code, str(exc), data=exc.data)
        except Exception:  # noqa: BLE001
            exc = _internal_error(method)
            return error_response(request_id, exc.code, str(exc))
        return result_response(request_id, wrap_result(result, context))

    def _cancel_request(self, params: dict[str, Any]) -> None:
        wanted = params.get("requestId")
        running = self._running.get(wanted) if isinstance(wanted, (str, int)) else None
        if running is not None:
            running.cancel()

    def batch_allowed(self, messages: list[Any]) -> bool:
        if self.legacy_version in BATCH_LEGACY_VERSIONS:
            return True
        for item in messages:
            if isinstance(item, dict) and item.get("method") == "initialize":
                params = item.get("params") if isinstance(item.get("params"), dict) else {}
                return params.get("protocolVersion") in BATCH_LEGACY_VERSIONS
        return False

    def _dispatch(
        self, method: str, request: dict[str, Any], context: ProtocolContext, principal: str, cancel: Cancel
    ) -> dict[str, Any]:
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        if method == "initialize":
            if context.is_modern:
                raise JsonRpcError(
                    METHOD_NOT_FOUND,
                    "initialize is a legacy method; use per-request _meta with server/discover.",
                    data={"supported": [context.version]},
                )
            self.legacy_version = context.version
            self.legacy_capabilities = context.client_capabilities
            return {
                "protocolVersion": context.version,
                "capabilities": server_capabilities(context, self._files_settings()),
                "serverInfo": server_info_with_icon(context.version),
                "instructions": SERVER_INSTRUCTIONS,
            }
        if method == "server/discover":
            return {
                "supportedVersions": [context.version],
                "capabilities": server_capabilities(context, self._files_settings()),
                "instructions": SERVER_INSTRUCTIONS,
                "_meta": {SERVER_INFO_META: server_info_with_icon(context.version)},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            if context.extension(FILES_EXTENSION) is None:
                return {"tools": [spec.descriptor() for spec in TOOLS]}
            # Private, so that no shared cache hands this list to a client
            # that cannot fill in a FileInput.
            return {"tools": [spec.descriptor(files=True) for spec in TOOLS], "cacheScope": "private"}
        if method == "tools/call":
            return self._tools_call(params, context, principal, cancel)
        if method == "tasks/list" or method in TASK_METHODS and not context.is_modern:
            raise JsonRpcError(METHOD_NOT_FOUND, f"Method not supported: {method}")
        if method in TASK_METHODS:
            return self._task(method, params, context, principal)
        if method == "resources/list":
            return resources_list()
        if method == "resources/templates/list":
            return resource_templates_list()
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                raise JsonRpcError(INVALID_PARAMS, "resources/read requires uri")
            if context.is_modern and uri.startswith(SKILL_SCHEME):
                return read_skill_file(uri)
            try:
                argv = resource_argv(uri)
            except JsonRpcError as exc:
                # 2026-07-28 moved "resource not found" from -32002 to -32602.
                if context.is_modern and exc.code == RESOURCE_NOT_FOUND:
                    raise JsonRpcError(INVALID_PARAMS, str(exc), data=exc.data) from exc
                raise
            return resource_contents(uri, self.executor.run(argv, tool="resources/read", cancel=cancel))
        if context.is_modern and method == "skills/list":
            return skills_list()
        if context.is_modern and method == "skills/get":
            return skill_get(params.get("uri"))
        if method == "prompts/list":
            return prompts_list()
        if method == "prompts/get":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise JsonRpcError(INVALID_PARAMS, "prompts/get requires name")
            return prompt_get(name, params.get("arguments"))
        raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _files_settings(self) -> dict[str, Any]:
        """The server's settings for the Files extension on this transport."""
        return {**({} if self.uploads is None else {"upload": {}}), "maxInlineBytes": self.max_inline}

    def _tools_call(
        self, params: dict[str, Any], context: ProtocolContext, principal: str, cancel: Cancel
    ) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise JsonRpcError(INVALID_PARAMS, "tools/call requires name")
        spec = TOOLS_BY_NAME.get(name)
        if spec is None:
            raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {name}", data={"availableTools": list(TOOLS_BY_NAME)})
        files: dict[str, Any] = {}
        state: dict[str, Any] | None = None
        if context.is_modern:
            try:
                arguments, files, state, upload_request = self._files(spec, params, context, principal)
            except WriteError as exc:
                return _tool_result(spec, _refusal(spec, exc))
            if upload_request is not None:
                return upload_request
        else:
            arguments = validate_arguments(spec.input_schema, params.get("arguments"))

        def work() -> dict[str, Any]:
            try:
                return _tool_result(spec, self.executor.call_tool(spec, arguments, files=files, cancel=cancel))
            finally:
                if state is not None:
                    self.uploads.release(state)

        if context.extension(TASKS_EXTENSION) is None:
            return work()

        def logged_work() -> dict[str, Any]:
            # The outcome of a call that may outlive its request.
            try:
                return wrap_result(work(), context)
            except (CallCancelled, JsonRpcError):
                raise
            except Exception:  # noqa: BLE001
                raise _internal_error("tools/call") from None

        call = tasks.Call(logged_work, cancel, write=spec.is_write)
        if not call.done.wait(tasks.GRACE_SECONDS):
            task = self.tasks.add(call, principal)
            if task is not None:
                return {"resultType": "task", **task.describe()}
        return call.result()

    def _files(
        self, spec: ToolSpec, params: dict[str, Any], context: ProtocolContext, principal: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
        """The files of a 2026-07-28 tools/call: (arguments, files by id, used requestState, upload request).

        With an upload request, that is the whole answer and the tool does not
        run. A file the draft cannot take raises WriteError. The order of the
        checks on a repeated call is the Files draft's: the state, what it is
        bound to, the bytes, and only then is the state used up.
        """
        raw = params.get("arguments")
        refuse_null_data(raw)
        arguments = validate_arguments(spec.schema(files=True), raw)
        request_state = params.get("requestState")
        state = None
        if request_state is not None:
            if self.uploads is None:
                raise JsonRpcError(INVALID_PARAMS, "requestState is not one this server issued")
            state = self.uploads.verify(request_state, spec.name, raw, principal)
        if spec.prepare is None:
            return arguments, {}, None, None
        files: dict[str, Any]
        files, missing = check_files(arguments, max_inline=self.max_inline)
        if not missing:
            return arguments, files, None, None
        if self.uploads is None:
            raise WriteError("This connection takes files inline only: send each file's bytes in data.", code="attachment_refused")
        if not isinstance((context.extension(FILES_EXTENSION) or {}).get("upload"), dict):
            raise missing_extension(FILES_EXTENSION, {"upload": {}})
        if state is None:
            self.executor.check_draft(spec, arguments)
            return arguments, {}, None, self.uploads.request(spec.name, raw, principal, missing)
        files |= self.uploads.arrived(state, missing)
        self.uploads.consume(state)
        return arguments, files, state, None

    def _task(self, method: str, params: dict[str, Any], context: ProtocolContext, principal: str) -> dict[str, Any]:
        if context.extension(TASKS_EXTENSION) is None:
            raise missing_extension(TASKS_EXTENSION, {})
        task_id = params.get("taskId")
        if method == "tasks/cancel":
            self.tasks.cancel(task_id, principal)
            return {}
        task = self.tasks.get(task_id, principal)
        if method == "tasks/get":
            return task.describe()
        # tasks/update. No MailCTL task ever asks for input, and the spec says
        # to ignore an answer to a question that is not open.
        if not isinstance(params.get("inputResponses"), dict):
            raise JsonRpcError(INVALID_PARAMS, "tasks/update requires inputResponses")
        return {}


def _tool_result(spec: ToolSpec, payload: dict[str, Any]) -> dict[str, Any]:
    blocks = attachment_blocks(payload) if spec.name == "mailctl_attachment_fetch" else None
    return {
        "content": blocks or [{"type": "text", "text": text_content(payload)}],
        "structuredContent": payload,
        "isError": not payload["succeeded"],
    }


def _refusal(spec: ToolSpec, exc: WriteError) -> dict[str, Any]:
    """The envelope of a call refused before its command ran, shaped like the command's own error."""
    error = {"status": "error", "code": exc.code, "message": str(exc)}
    if exc.fix is not None:
        error["fix"] = exc.fix
    if exc.details is not None:
        error["details"] = exc.details
    return envelope(
        tool=spec.name, exit_code=exc.exit_code, stdout="", stderr=dumps(error) + "\n", duration_seconds=0.0, write=True
    )


def batch_error() -> dict[str, Any]:
    return error_response(None, INVALID_REQUEST, "JSON-RPC batches are not accepted for this protocol version")
