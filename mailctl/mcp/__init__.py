"""MailCTL's local MCP server: stdio JSON-RPC plus optional Tailscale HTTP."""

from __future__ import annotations

SERVER_NAME = "mailctl"
SERVER_TITLE = "MailCTL Apple Mail"
SERVER_WEBSITE = "https://github.com/viticci/mailctl"
HTTP_DEFAULT_PORT = 7365
HTTP_AGENT_LABEL = "net.macstories.mailctl.mcp-http"
