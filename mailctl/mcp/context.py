"""MCP resources and prompts.

Both reuse commands the tools already run; neither reads mail its own way.

- **Resources** are read-only context an app can attach without a tool call:
  the accounts, the mailboxes, MailCTL's draft templates, and one message.
- **Prompts** are starting instructions an app can offer the person, such as
  "triage my inbox". They tell the model which tools to call and in what
  order; they change nothing themselves.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..jsonutil import RESULT_BYTE_LIMIT
from .jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JsonRpcError

# URI -> (name, description, argv)
RESOURCES: dict[str, tuple[str, str, list[str]]] = {
    "mailctl://accounts": (
        "Mail accounts",
        "Every Mail account: id, name, type, addresses, special mailboxes.",
        ["accounts"],
    ),
    "mailctl://mailboxes": (
        "Mailboxes",
        "Every mailbox with its account, role and counts.",
        ["mailboxes"],
    ),
    "mailctl://templates": (
        "Draft templates",
        "The draft templates MailCTL keeps, with their placeholders.",
        ["template", "list"],
    ),
}

MESSAGE_TEMPLATE = "mailctl://message/{id}"
# An id never starts with "-": `show -h` would be read as an option.
_MESSAGE_URI = re.compile(r"mailctl://message/([^-/?#\s][^/?#\s]*)")

RESOURCE_NOT_FOUND = -32002


def resources_list() -> dict[str, Any]:
    return {
        "resources": [
            {"uri": uri, "name": name, "description": description, "mimeType": "application/json"}
            for uri, (name, description, _argv) in RESOURCES.items()
        ]
    }


def resource_templates_list() -> dict[str, Any]:
    return {
        "resourceTemplates": [
            {
                "uriTemplate": MESSAGE_TEMPLATE,
                "name": "Message",
                "description": "One message as mailctl_show returns it: headers, category, flags, body text.",
                "mimeType": "application/json",
            }
        ]
    }


def resource_argv(uri: str) -> list[str]:
    if uri in RESOURCES:
        return list(RESOURCES[uri][2])
    match = _MESSAGE_URI.fullmatch(uri)
    if match:
        return ["show", match.group(1)]
    raise JsonRpcError(RESOURCE_NOT_FOUND, f"Resource not found: {uri}", data={"uri": uri})


def resource_contents(uri: str, payload: dict[str, Any]) -> dict[str, Any]:
    """A resources/read result from a tool envelope, or the error it reported."""
    if not payload.get("succeeded"):
        error = None
        try:
            error = json.loads(payload.get("stderr") or "")
        except ValueError:
            pass
        message = (error or {}).get("message") if isinstance(error, dict) else None
        raise JsonRpcError(INTERNAL_ERROR, message or f"Could not read {uri}", data=error)
    if payload.get("truncated") and not payload.get("result"):
        # Too large for one reply and not a list that can be cut to its rows:
        # the envelope holds `{}` beside cut-off text. Saying so beats "{}".
        raise JsonRpcError(
            INTERNAL_ERROR,
            f"{uri} is too large for one reply ({RESULT_BYTE_LIMIT} bytes). For a message, call "
            "mailctl_show with its id and a smaller max_chars.",
            data={"uri": uri},
        )
    text = json.dumps(payload.get("result"), ensure_ascii=False, separators=(",", ":"))
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}


PROMPTS: dict[str, dict[str, Any]] = {
    "triage_inbox": {
        "description": "Go through the inbox and propose what to do with each message. Changes nothing.",
        "arguments": [
            {"name": "account", "description": "Limit to one account (name or address).", "required": False},
            {"name": "limit", "description": "How many messages to look at. Default 30.", "required": False},
        ],
    },
    "draft_reply": {
        "description": "Read one message's conversation and save a reply to it as a draft. Nothing is sent.",
        "arguments": [
            {"name": "id", "description": "The message id, as the inbox lists it.", "required": True},
            {"name": "intent", "description": "What the reply should say, in a few words.", "required": False},
        ],
    },
}


def prompts_list() -> dict[str, Any]:
    return {"prompts": [{"name": name, **spec} for name, spec in PROMPTS.items()]}


def _text(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    return str(value).strip() if value is not None else ""


def prompt_get(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    arguments = arguments if isinstance(arguments, dict) else {}
    if name not in PROMPTS:
        raise JsonRpcError(INVALID_PARAMS, f"Unknown prompt: {name}", data={"prompts": list(PROMPTS)})
    for argument in PROMPTS[name]["arguments"]:
        if argument["required"] and not _text(arguments, argument["name"]):
            raise JsonRpcError(INVALID_PARAMS, f"Prompt {name} needs {argument['name']}")
    if name == "triage_inbox":
        account = _text(arguments, "account")
        limit = _text(arguments, "limit") or "30"
        scope = f" in the account {account}" if account else ""
        text = (
            f"Triage my Apple Mail inbox{scope}. Call mailctl_inbox with category primary and "
            f"limit {limit}{', account ' + account if account else ''}, then mailctl_urgent and "
            "mailctl_follow_up. Read a message with mailctl_show only when its row is not enough. "
            "Group what you find: needs a reply, needs a decision, waiting on someone, "
            "can be archived. For each, give the id, sender, subject and one line on why. "
            "Do not archive, move, flag, or draft anything until I say which ones."
        )
    else:
        message = _text(arguments, "id")
        intent = _text(arguments, "intent")
        want = f" The reply should: {intent}." if intent else " Ask me what the reply should say if it is not clear."
        text = (
            f"Draft a reply to message {message} in Apple Mail. Read the conversation first with "
            f"mailctl_thread, id {message}.{want} Then call "
            f"mailctl_reply_draft with id {message}, the text as body, and a request_id you make up. "
            "If the call fails or times out, calling it again with the same request_id is safe and "
            "tells you what happened. If it answers outcome_unknown or draft_state_uncertain, a "
            "draft may exist: look in Drafts with mailctl_drafts before anything else, and never "
            "switch to a new request_id to get past the error. MailCTL saves the reply in Drafts "
            "and never sends it. Tell me what you saved and anything the result says under warnings."
        )
    return {
        "description": PROMPTS[name]["description"],
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


def attachment_blocks(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Content blocks for mailctl_attachment_fetch: the JSON without its bytes, then the bytes.

    An image goes back as an image a model can look at; anything else as an
    embedded resource. The bytes stay in structuredContent as well, for a
    client that reads that instead.
    """
    result = payload.get("result")
    attachment = result.get("attachment") if isinstance(result, dict) else None
    if not isinstance(attachment, dict) or not attachment.get("contentBase64"):
        return None
    data = str(attachment["contentBase64"])
    mime = str(attachment.get("contentType") or "application/octet-stream")
    summary = json.loads(json.dumps(payload))
    summary["result"]["attachment"]["contentBase64"] = f"<{attachment.get('size')} bytes, in the next content block>"
    blocks: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(summary, ensure_ascii=False, separators=(",", ":"))}]
    if mime in _IMAGE_TYPES:
        blocks.append({"type": "image", "data": data, "mimeType": mime})
    else:
        uri = f"mailctl://message/{result.get('id')}/attachment/{attachment.get('partId')}"
        blocks.append({"type": "resource", "resource": {"uri": uri, "mimeType": mime, "blob": data}})
    return blocks


__all__ = [
    "PROMPTS",
    "RESOURCES",
    "attachment_blocks",
    "prompt_get",
    "prompts_list",
    "resource_argv",
    "resource_contents",
    "resource_templates_list",
    "resources_list",
]
