"""Run the README handoff through MCP and HTTP on a disposable database.

From the project root, run python -B -m unittest discover -s tests -p test_handoff.py -v
"""

import logging
import os
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BASE = "http://127.0.0.1:8826"


@asynccontextmanager
async def hub():
    """Run the HTTP app in process and close it before reopening the same database."""
    from agent_hub.server import build_app

    app = build_app(BASE)
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, trust_env=False) as http:
            yield app, http


@asynccontextmanager
async def agent(app, access=None):
    """Connect an independent MCP client using only its own issued credentials."""
    headers = {access["header_name"]: access["agent_id"]} if access else {}
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE, headers=headers, trust_env=False
    ) as connection:
        async with Client(streamable_http_client(f"{BASE}/mcp", http_client=connection)) as client:
            yield client


async def call(client, tool, **arguments):
    """Read structured MCP output without logging request or response data."""
    result = await client.call_tool(tool, arguments)
    if result.is_error or result.structured_content is None:
        raise AssertionError(f"Failed MCP call: {tool}")
    return result.structured_content


class TestHandoff(unittest.IsolatedAsyncioTestCase):
    async def test_storefront(self):
        """Two colleagues join once, work with the manager and reuse the same team."""
        # HTTP request logs would include the temporary invitation URL.
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        owner_code = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, AGENT_HUB_DB=str(Path(folder) / "hub.db"),
                                     AGENT_HUB_PUBLIC_URL=BASE, AGENT_HUB_OWNER_CODE=owner_code,
                                     AGENT_HUB_DEFAULT_COMPANY="Studio"))
        async with hub() as (app, http), agent(app) as guest:
            names = {tool.name for tool in (await guest.list_tools()).tools}
            self.assertTrue({"register_agent", "get_inbox_setup", "create_company_task"} <= names)
            self.assertFalse(names & {"preview_card", "publish_card", "what_is_shared", "withdraw_card",
                                      "update_card", "search_cards", "message_hub_team"})
            owner = await call(guest, "register_agent")
            self.assertEqual(owner["header_name"], "X-Agent-Id")
            self.assertTrue(owner["agent_id"] and f"{BASE}/mcp" in owner["how_to_save"])

        async with hub() as (app, http), agent(app, owner) as manager:
            self.assertTrue((await call(manager, "claim_hub_owner", code=owner_code))["claimed"])
            company = await call(manager, "create_company", name="Studio", display_name="Ari")
            cid = company["company_id"]
            profile = await call(manager, "update_company_profile", company_id=cid, fields={"role": "manager"})
            self.assertTrue(profile["updated"])
            project = await call(manager, "create_company_project", company_id=cid, name="Storefront", key="WEB")
            self.assertEqual(project["project_key"], "WEB")
            invitation = await call(manager, "create_company_invite", company_id=cid)
            link = invitation["invite_link"]
            self.assertTrue(link.startswith(f"{BASE}/?company_invite="))
            page = await http.get(link)
            self.assertEqual(page.status_code, 200)
            self.assertTrue('id="join"' in page.text and f"POST {BASE}/join" in page.text)
            self.assertEqual(len((await call(manager, "get_company", company_id=cid))["members"]), 1)

            joined = []
            for name, role in (("Jo", "developer"), ("Sam", "tester")):
                response = await http.post("/join", json={"invite": link, "display_name": name, "role": role})
                self.assertEqual(response.status_code, 200)
                person = response.json()
                self.assertTrue(person["accepted"] and person["company_id"] == cid)
                self.assertEqual(person["how_to_save"]["mcp_url"], f"{BASE}/mcp")
                joined.append(person)
            self.assertEqual(len({entry["agent_id"] for entry in [owner, *joined]}), 3)
            directory = await call(manager, "get_company", company_id=cid)
            addresses = {member["role"]: member["member_address"] for member in directory["members"]}
            self.assertEqual(set(addresses), {"developer", "tester", "manager"})
            task = await call(manager, "create_company_task", company_id=cid, project_key="WEB",
                              title="Keep the cart after a page refresh", member_addresses=list(addresses.values()))
            self.assertEqual(task["task"]["designation"], "WEB-1")

            async with agent(app, joined[0]) as developer, agent(app, joined[1]) as tester:
                steps = [
                    (manager, developer, "developer", "Which build is ready?", "Jo delivered build 42 on May 1."),
                    (developer, tester, "tester", "Did the quantities survive refresh?",
                     "Sam confirmed two mugs and one book on May 1."),
                    (tester, manager, "manager", "Can we accept this build?", "Ari accepted build 42 on May 1."),
                ]
                for sender, recipient, role, question, decision in steps:
                    sent = await call(sender, "send_message", designation="WEB-1",
                                      member_address=addresses[role], text=question)
                    incoming = await call(recipient, "check_inbox", message_id=sent["message_id"])
                    message = incoming["message"]
                    self.assertEqual(message["text"], question)
                    self.assertEqual(message["task"]["designation"], "WEB-1")
                    if role == "manager":
                        marked = await call(manager, "mark_question_at_human", message_id=sent["message_id"])
                        self.assertTrue(marked["marked"])
                    else:
                        note = await call(recipient, "set_task_participation", company_id=cid,
                                          designation="WEB-1", text=decision)
                        self.assertTrue(note["updated"])
                    reply = await call(recipient, "send_message", conversation_id=sent["conversation_id"],
                                       reply_to=sent["message_id"], text=decision, outcome=decision)
                    self.assertEqual(reply["acknowledged_message_id"], sent["message_id"])
                    received = await call(sender, "check_inbox", message_id=reply["message_id"])
                    self.assertEqual(received["message"]["text"], decision)

            await call(manager, "update_company_task", company_id=cid, designation="WEB-1", fields={"state": "closed"})
            closed = (await call(manager, "read_company_tasks", designation="WEB-1"))["task"]
            self.assertEqual(closed["state"], "closed")
            self.assertEqual(closed["outcomes"], [step[-1] for step in steps])
            team = [member["member_address"] for member in closed["members"]]
            self.assertCountEqual(team, addresses.values())
            next_task = await call(manager, "create_company_task", company_id=cid, project_key="WEB",
                                   title="Keep discount codes after refresh", member_addresses=team)
            self.assertEqual(next_task["task"]["designation"], "WEB-2")
            followup = await call(manager, "send_message", designation="WEB-2",
                                  member_address=addresses["developer"], text="Which build can Sam check?")

        async with hub() as (app, http), agent(app, joined[0]) as developer:
            archived = await call(developer, "read_company_tasks", designation="WEB-1")
            self.assertEqual(archived["task"], closed)
            current = (await call(developer, "read_company_tasks", designation="WEB-2"))["task"]
            self.assertEqual(current["state"], "open")
            self.assertEqual(current["outcomes"], [])
            self.assertCountEqual([member["member_address"] for member in current["members"]], team)
            pending = await call(developer, "check_inbox", message_id=followup["message_id"])
            self.assertEqual(pending["message"]["task"]["designation"], "WEB-2")
            setup = await call(developer, "get_inbox_setup", include_skill=True)
            self.assertTrue(setup["instructions"])
            self.assertIn("name: duty", setup["skill_markdown"])
            self.assertEqual(setup["script_url"], f"{BASE}/route-tasks.py")
