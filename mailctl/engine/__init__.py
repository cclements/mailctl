"""Mail store engine. Runs inside the Capability Host (or MAILCTL_MAIL_ROOT in tests)."""

from __future__ import annotations

from typing import Any, Callable

from .registry import COMMANDS, dispatch, register

Handler = Callable[[list[str]], dict[str, Any]]

__all__ = ["COMMANDS", "Handler", "dispatch", "register"]
