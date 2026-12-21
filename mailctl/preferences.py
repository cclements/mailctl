"""Small config helpers under ~/.config/mailctl/."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .atomic import write_private
from .paths import config_dir, ensure_private_dir


def path() -> Path:
    return ensure_private_dir(config_dir()) / "config.json"


def load() -> dict[str, Any]:
    target = path()
    if not target.is_file():
        return {}
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save(data: dict[str, Any]) -> Path:
    target = path()
    write_private(target, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return target


# Off unless the user turns it on with `mailctl permissions trash-junk on`.
# While off, move and archive refuse a Trash or Junk mailbox (mailctl/writes.py).
# No MCP tool and no flag on a write can change it: an AI client that read a
# hostile email could pass a flag.
TRASH_JUNK = "move.allow-trash-junk"


def trash_junk_allowed() -> bool:
    return load().get(TRASH_JUNK) is True


def set_trash_junk_allowed(allowed: bool) -> bool:
    """Save the setting. Returns whether it changed."""
    data = load()
    changed = (data.get(TRASH_JUNK) is True) != allowed
    data[TRASH_JUNK] = allowed
    save(data)
    return changed


# Cursor was renamed Grok Build. The old name still works in commands and in
# a preferences file that recorded it.
RENAMED_MCP_CLIENTS = {"cursor": "grok-build"}


def mcp_client_id(name: str) -> str:
    return RENAMED_MCP_CLIENTS.get(name, name)


def mcp_installed_clients() -> list[str]:
    value = load().get("mcpClients")
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(mcp_client_id(str(item)) for item in value))


def add_mcp_client(client_id: str) -> None:
    data = load()
    clients = mcp_installed_clients()
    if client_id not in clients:
        clients.append(client_id)
    data["mcpClients"] = clients
    save(data)


def remove_mcp_client(client_id: str) -> None:
    data = load()
    data["mcpClients"] = [item for item in mcp_installed_clients() if item != client_id]
    save(data)
