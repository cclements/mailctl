"""The Hermes catalog entry enables only read tools that exist."""

from __future__ import annotations

import re
from pathlib import Path

from mailctl.mcp.catalog import TOOLS_BY_NAME

MANIFEST = Path(__file__).resolve().parents[2] / "integrations" / "hermes" / "manifest.yaml"


def _default_enabled() -> list[str]:
    text = MANIFEST.read_text(encoding="utf-8")
    block = text.split("default_enabled:", 1)[1].split("\n\n", 1)[0]
    return re.findall(r"^\s+-\s+(\S+)\s*$", block, flags=re.MULTILINE)


def test_every_default_tool_exists_and_is_read_only():
    names = _default_enabled()
    assert names
    for name in names:
        assert name in TOOLS_BY_NAME, name
        assert TOOLS_BY_NAME[name].read_only, name
