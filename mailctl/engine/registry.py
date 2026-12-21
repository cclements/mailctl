"""Registry of hosted command handlers."""

from __future__ import annotations

from typing import Any, Callable

Handler = Callable[[list[str]], dict[str, Any]]

COMMANDS: dict[str, Handler] = {}


def register(name: str) -> Callable[[Handler], Handler]:
    def decorator(fn: Handler) -> Handler:
        COMMANDS[name] = fn
        return fn

    return decorator


def dispatch(argv: list[str]) -> dict[str, Any]:
    if not argv:
        raise ValueError("empty hosted argv")
    command = next((item for item in argv if not item.startswith("-")), None)
    if command is None:
        raise ValueError("hosted argv is missing a command")
    handler = COMMANDS.get(command)
    if handler is None:
        raise KeyError(command)
    return handler(argv)
