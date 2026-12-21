"""Both LaunchAgents must stay out of the background scheduling class.

macOS `ProcessType` is not a hint. `Background` puts a process in the Darwin
background scheduling class, which confines it to the efficiency cores: the
same Mail read measured 305 ms there against 70 ms at normal priority.

Neither agent is a file anyone can eyeball in review. The installer builds the
Capability Host's, and `http_agent_plist()` builds the one for the endpoint
exposed over Tailscale, which serves the iPhone and iPad as well as the Mac.
"""

from __future__ import annotations

import sys
from pathlib import Path

from mailctl.mcp.http_transport import http_agent_plist

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import install_distribution as installer
sys.path.pop(0)


def test_capability_host_agent_is_interactive(tmp_path):
    plist = installer.host_agent_plist(tmp_path / installer.APP_NAME, tmp_path / "capability-host.sock")
    assert plist["ProcessType"] == "Interactive"
    assert plist["Label"] == installer.LABEL


def test_generated_http_agent_is_interactive(tmp_path):
    assert http_agent_plist(tmp_path / "mailctl")["ProcessType"] == "Interactive"
