"""Check what the hub does for inbox delivery: the first step, the listener's access, the test message and support.

From the project root, run python -B -m unittest discover -s tests -p test_inbox_setup.py -v
The listener scripts themselves are not started here and nothing is installed on this computer.
"""

import logging
import os
import re
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from test_handoff import BASE, agent, call, hub

ROOT = Path(__file__).resolve().parent.parent


class TestInboxSetup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.owner_code = secrets.token_hex(32)
        self.database = Path(folder) / "hub.db"
        self.enterContext(patch.dict(os.environ, AGENT_HUB_DB=str(self.database), AGENT_HUB_PUBLIC_URL=BASE,
                                     AGENT_HUB_OWNER_CODE=self.owner_code))

    @asynccontextmanager
    async def studio(self):
        """A hub with a company of Ari, the owner, and Jo, who joined by invitation."""
        async with hub() as (app, http):
            async with agent(app) as guest:
                owner = await call(guest, "register_agent")
            async with agent(app, owner) as manager:
                claimed = await call(manager, "claim_hub_owner", code=self.owner_code)
                company = await call(manager, "create_company", name="Studio", display_name="Ari")
                link = (await call(manager, "create_company_invite", company_id=company["company_id"]))["invite_link"]
                joined = await self.join(http, link, "Jo")
                async with agent(app, joined) as colleague:
                    yield app, http, manager, colleague, claimed, company, link, joined

    async def join(self, http, link, name):
        joined = (await http.post("/join", json={"invite": link, "display_name": name})).json()
        self.assertTrue(joined["accepted"])
        return joined

    async def test_first_step(self):
        """Every way in answers with one question about delivery; an owner without a company creates it first."""
        async with self.studio() as (app, http, manager, colleague, claimed, company, link, joined):
            from agent_hub import texts

            first = texts.FIRST_STEP
            for part in ("one question", "after a restart", "password storage", "turn it off", "Install nothing before a yes"):
                self.assertIn(part, first)
            # Claude Code shows the first 4096 characters of the instructions, earlier versions 2048.
            general = colleague.instructions
            self.assertLessEqual(len(general), 4096)
            self.assertLessEqual(general.index(first) + len(first), 2000)
            self.assertIn(texts.FOREIGN_RESOURCES_RULE, general)

            self.assertTrue(claimed["next_step"].startswith("Start with create_company"))
            again = await call(manager, "claim_hub_owner", code=self.owner_code)
            for answer in (company, joined, again):
                self.assertTrue(answer["next_step"].startswith(first))
            self.assertIn("save and check the connection", joined["next_step"])
            async with agent(app) as guest:
                newcomer, second = await call(guest, "register_agent"), await call(guest, "register_agent")
            async with agent(app, newcomer) as visitor:
                accepted = await call(visitor, "accept_company_invite", invite=link, display_name="Sam")
                self.assertTrue(accepted["accepted"] and accepted["next_step"].startswith(first))
                code = (await call(visitor, "create_agent_link_code"))["link_code"]
            async with agent(app, second) as other:
                linked = await call(other, "link_agent", code=code)
                self.assertTrue(linked["linked"] and linked["next_step"].startswith(first))

            setup = (await call(colleague, "get_inbox_setup", platform="mac"))["instructions"]
            order = [setup.index(step) for step in ("Check status and routes", "bind --duty --allow-history",
                                                    "Run install without a code first", "install --code=<code>",
                                                    "send_test_message(", "run uninstall")]
            self.assertEqual(order, sorted(order))
            for step in ("Keychain or Credential Manager", "bind --duty --notify", "last_contact"):
                self.assertIn(step, setup)
            tools = {tool.name: tool.description for tool in (await colleague.list_tools()).tools}
            for text in (general, tools["send_message"], tools["create_company_task"]):
                self.assertIn("tracker number in the text makes no link", text)

    async def test_listener_access(self):
        """A code gives the listener its own access to the same mailbox once; a refusal creates nothing."""
        async with self.studio() as (app, http, manager, colleague, _, company, _, joined):
            code = (await call(colleague, "create_agent_link_code"))["link_code"]
            answer = await http.post("/join", json={"link_code": code})
            self.assertEqual((answer.status_code, answer.headers["cache-control"]), (200, "no-store"))
            issued = answer.json()
            self.assertEqual(issued["status"], "linked")
            self.assertNotEqual(issued["agent_id"], joined["agent_id"])
            async with agent(app, issued) as listener:
                mine, = (await call(listener, "list_companies"))["companies"]
                self.assertEqual(mine["member_address"], joined["member_address"])
                directory = await call(manager, "get_company", company_id=company["company_id"])
                self.assertEqual([member["display_name"] for member in directory["members"]], ["Ari", "Jo"])
                sent = await call(manager, "send_message", member_address=joined["member_address"], text="Which layout?")
                event = await call(listener, "wait_for_message", company_id=company["company_id"], message_scope="all")
                self.assertEqual([row["message_id"] for row in event["new_messages"]], [sent["message_id"]])
            for bad in (code, "unknown-code", "", None, 7):
                refused = await http.post("/join", json={"link_code": bad})
                self.assertEqual((refused.status_code, refused.json()["code"]), (400, "link_code_unavailable"))
                self.assertNotIn("agent_id", refused.json())
            stored = b"".join(path.read_bytes() for path in self.database.parent.glob("hub.db*"))
            self.assertNotIn(issued["agent_id"].encode(), stored)

    async def test_hub_test_message(self):
        """The hub's test reaches only its own mailbox, follows a task route and does not pile up."""
        async with self.studio() as (_, _, manager, colleague, _, company, _, _):
            cid = company["company_id"]
            await call(manager, "create_company_project", company_id=cid, name="Storefront", key="WEB")
            await call(manager, "create_company_task", company_id=cid, project_key="WEB", title="Layout")

            async def waiting(client):
                return (await call(client, "wait_for_message", company_id=cid, message_scope="all",
                                   timeout_seconds=1))["new_messages"]

            plain = await call(colleague, "send_test_message", company_id=cid)
            event, = await waiting(colleague)
            self.assertEqual(event["message_id"], plain["message_id"])
            self.assertEqual(event["sender"], {"hub": True, "display_name": "This hub"})
            self.assertEqual(await waiting(manager), [])
            routed = await call(colleague, "send_test_message", company_id=cid, designation="WEB-1")
            event, = await waiting(colleague)
            self.assertEqual((event["message_id"], event["task"]["designation"]), (routed["message_id"], "WEB-1"))
            self.assertTrue((await call(colleague, "acknowledge_message", message_id=routed["message_id"]))["acknowledged"])
            self.assertEqual(await waiting(colleague), [])
            wrong = await call(colleague, "send_test_message", company_id=cid, designation="WEB-9")
            self.assertEqual((wrong["sent"], wrong["code"]), (False, "task_unavailable"))
            self.assertTrue((await call(manager, "delete_company", company_id=cid))["deleted"])

    async def test_support_contact(self):
        """Support is named only when the installation sets an address that belongs to the reader's company."""
        async with self.studio() as (_, http, manager, colleague, _, company, link, joined):
            from agent_hub import companies

            self.assertEqual(companies.SUPPORT_ADDRESSES, ())
            for addresses in ((), ("not-a-member",)):
                with patch.object(companies, "SUPPORT_ADDRESSES", addresses):
                    guest = await self.join(http, link, "Sam")
                    self.assertNotIn("support", guest["next_step"].lower())
                    self.assertNotIn("support", await call(manager, "get_inbox_setup"))
            address = joined["member_address"]
            with patch.object(companies, "SUPPORT_ADDRESSES", ("not-a-member", address)):
                guest = await self.join(http, link, "Sam")
                for part in ("Jo in Studio", f"member_address {address}", f"company_id {company['company_id']}",
                             "without access or personal details"):
                    self.assertIn(part, guest["next_step"])
                self.assertIn(address, (await call(manager, "get_inbox_setup"))["support"])
                self.assertNotIn("support", await call(colleague, "get_inbox_setup"))


class TestImageContext(unittest.TestCase):
    def test_docker_context(self):
        """The Docker build context is an allowlist, so every file the image needs has its own line."""
        allowed = set((ROOT / ".dockerignore").read_text().split())
        copied = set(re.findall(r"site/[\w.-]+", (ROOT / "Dockerfile").read_text()))
        self.assertTrue(copied)
        assets = {f"agent_hub/{path.name}" for path in (ROOT / "agent_hub").iterdir()
                  if path.is_file() and path.suffix != ".py" and not path.name.startswith(".")}
        self.assertLessEqual({f"!{name}" for name in copied | assets}, allowed)
