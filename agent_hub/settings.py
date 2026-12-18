"""The public base URL of this installation, shared by MCP, invitations and downloads."""

import os

PUBLIC_URL = os.environ.get("AGENT_HUB_PUBLIC_URL", "http://127.0.0.1:8826").rstrip("/")
