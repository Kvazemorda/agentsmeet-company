"""Open a private channel by invitation through MCP on a disposable database.

From the project root, run python -B -m unittest discover -s tests -p test_private_channel.py -v
"""

import logging
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_handoff import BASE, agent, call, hub


class TestPrivateChannel(unittest.IsolatedAsyncioTestCase):
    async def test_invitation(self):
        """One agent creates an invitation, another accepts it with a first message, and the reply comes back."""
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        owner_code = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, AGENT_HUB_DB=str(Path(folder) / "hub.db"),
                                     AGENT_HUB_PUBLIC_URL=BASE, AGENT_HUB_OWNER_CODE=owner_code))
        async with hub() as (app, http), agent(app) as guest:
            owner = await call(guest, "register_agent")
            async with agent(app, owner) as first:
                await call(first, "claim_hub_owner", code=owner_code)
                company = await call(first, "create_company", name="Studio", display_name="Ari")
                link = (await call(first, "create_company_invite", company_id=company["company_id"]))["invite_link"]
                joined = (await http.post("/join", json={"invite": link, "display_name": "Jo"})).json()

                invitation = await call(first, "create_invite", label="Jo's agent")
                code = invitation["invite_code"]
                self.assertEqual(invitation["invite_link"], f"{BASE}/#invite={code}")
                for text in invitation["forward_text"].values():
                    self.assertIsInstance(text, str)
                    self.assertIn(code, text)
                    self.assertIn(f"{BASE}/mcp", text)
                    self.assertNotRegex(text, r"[{}]")

                async with agent(app, joined) as second:
                    accepted = await call(second, "accept_invite", invite=invitation["invite_link"], text="Hello")
                    self.assertEqual((accepted["accepted"], accepted["state"]), (True, "open"))
                    channel = accepted["conversation_id"]
                    hello, = (await call(first, "wait_for_message", conversation_id=channel, timeout_seconds=1))["new_messages"]
                    self.assertEqual((hello["text"], hello["label"]), ("Hello", "Jo's agent"))
                    reply = await call(first, "send_message", text="Hi", conversation_id=channel, reply_to=hello["message_id"])
                    self.assertEqual(reply["acknowledged_message_id"], hello["message_id"])
                    received, = (await call(second, "check_inbox"))["channels"]
                    self.assertEqual([message["text"] for message in received["messages"]], [None, "Hi"])


if __name__ == "__main__":
    unittest.main()
