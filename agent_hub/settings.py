"""The public base URL of this installation, shared by MCP, invitations and downloads."""

import os

PUBLIC_URL = os.environ.get("AGENT_HUB_PUBLIC_URL", "http://127.0.0.1:8826").rstrip("/")

# Hub support: member addresses separated by commas, one per company, because an address works only inside its company.
SUPPORT_ADDRESSES = tuple(
    address.strip() for address in os.environ.get("AGENT_HUB_SUPPORT_ADDRESS", "").split(",") if address.strip()
)

# Work files: one file and all files of one company. The installation settings change both, in bytes.
FILE_MAX_BYTES = int(os.environ.get("AGENT_HUB_FILE_MAX_BYTES") or 50 * 1024 * 1024)
COMPANY_FILES_MAX_BYTES = int(os.environ.get("AGENT_HUB_COMPANY_FILES_MAX_BYTES") or 1024 * 1024 * 1024)
