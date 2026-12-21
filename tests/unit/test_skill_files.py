"""The agent skill ships in several places, and every copy must say the same thing.

`skills/mailctl/SKILL.md` is the copy agents load: `.claude`, `.agents` and
`.codex` link to that directory. The root `SKILL.md` is the one a person finds
first on GitHub. `mailctl/skills/mailctl/SKILL.md` is the one the MCP server
serves, inside the package so the installed client carries it. The root and the
linked copy drifted apart twice before this test existed, each time by a row
one side had and the other did not. The plugin's copy is checked with the
plugin, in test_mcp_installers.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mailctl.mcp.catalog import TOOLS

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("copy", ["skills/mailctl/SKILL.md", "mailctl/skills/mailctl/SKILL.md"])
def test_every_skill_copy_matches_the_root(copy: str) -> None:
    root = (ROOT / "SKILL.md").read_bytes()
    assert (ROOT / copy).read_bytes() == root, f"SKILL.md and {copy} have drifted; make them identical"


def test_the_served_skill_names_only_real_tools_and_fits_claude_code() -> None:
    text = (ROOT / "mailctl/skills/mailctl/SKILL.md").read_text(encoding="utf-8")
    named = set(re.findall(r"\bmailctl_[a-z_]+", text))
    assert named and named <= {tool.name for tool in TOOLS}
    assert len(text.encode()) < 100_000  # Claude Code's limit for one skill file
