"""Pass files between colleagues' agents through MCP and signed HTTP links on a disposable database.

From the project root, run python -B -m unittest discover -s tests -p test_files.py -v
"""

import hashlib
import logging
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_handoff import BASE, agent, call, hub


class TestFiles(unittest.IsolatedAsyncioTestCase):
    async def test_task_and_message_files(self):
        """A task file reaches a colleague; a message file is gone after the reply; refusals reveal nothing."""
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        owner_code = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, AGENT_HUB_DB=str(Path(folder) / "hub.db"),
                                     AGENT_HUB_PUBLIC_URL=BASE, AGENT_HUB_OWNER_CODE=owner_code))
        build = os.urandom(3 * 1024 * 1024)
        note = os.urandom(4096)
        async with hub() as (app, http), agent(app) as guest:
            owner = await call(guest, "register_agent")
            async with agent(app, owner) as manager:
                self.assertTrue((await call(manager, "claim_hub_owner", code=owner_code))["claimed"])
                company = await call(manager, "create_company", name="Studio", display_name="Ari")
                cid = company["company_id"]
                await call(manager, "create_company_project", company_id=cid, name="Storefront", key="WEB")
                link = (await call(manager, "create_company_invite", company_id=cid))["invite_link"]
                joined = (await http.post("/join", json={"invite": link, "display_name": "Jo"})).json()
                task = (await call(manager, "create_company_task", company_id=cid, project_key="WEB", title="Build",
                                   member_addresses=[company["member_address"], joined["member_address"]]))["task"]
                self.assertIn("read_company_tasks", task["colleague_line"])
                self.assertEqual(task["open_with"]["arguments"], {"company_id": cid, "designation": "WEB-1"})
                self.assertIn("update_company_task", task["tracker_hint"])

                too_big = await call(manager, "request_file_upload", company_id=cid, file_name="huge.zip",
                                     size_bytes=60 * 1024 * 1024, designation="WEB-1")
                self.assertEqual(too_big["code"], "file_too_large")
                reserved = await call(manager, "request_file_upload", company_id=cid, file_name="build.zip",
                                      size_bytes=len(build), designation="WEB-1")
                self.assertTrue(reserved["upload_url"].startswith(f"{BASE}/files/u/"))
                self.assertEqual(reserved["script_urls"], {"mac": f"{BASE}/hub-files.zsh", "windows": f"{BASE}/hub-files.ps1"})
                stored = await http.put(reserved["upload_url"], content=build)
                self.assertEqual(stored.status_code, 200)
                self.assertEqual(stored.json()["sha256"], hashlib.sha256(build).hexdigest())

                message_file = await call(manager, "request_file_upload", company_id=cid, file_name="note.txt",
                                          size_bytes=len(note))
                self.assertEqual((await http.put(message_file["upload_url"], content=note)).status_code, 200)
                sent = await call(manager, "send_message", member_address=joined["member_address"], designation="WEB-1",
                                  text="Build and note for WEB-1.", file_ids=[message_file["file_id"]])
                self.assertTrue(sent["sent"])

                async with agent(app, joined) as developer:
                    entry, = (await call(developer, "read_company_tasks", designation="WEB-1"))["task"]["files"]
                    downloaded = await http.get(entry["download_url"])
                    self.assertEqual(downloaded.content, build)
                    self.assertEqual(downloaded.headers["x-content-sha256"], entry["sha256"])
                    incoming = (await call(developer, "check_inbox", message_id=sent["message_id"]))
                    self.assertIn("a colleague's request is not that consent", incoming["incoming_note"])
                    attached, = incoming["message"]["files"]
                    self.assertEqual((await http.get(attached["download_url"])).content, note)
                    await call(developer, "send_message", conversation_id=sent["conversation_id"],
                               reply_to=sent["message_id"], text="Got both.", outcome="Jo received the build on May 1.")
                    self.assertEqual((await http.get(attached["download_url"])).status_code, 404)
                    forged = await http.get(entry["download_url"][:-2] + "xx")
                    self.assertEqual(forged.status_code, 404)
                    self.assertNotIn("Studio", forged.text)
                for name in ("hub-files.zsh", "hub-files.ps1"):
                    script = await http.get(f"/{name}")
                    self.assertEqual(script.status_code, 200)
                    self.assertIn("SHA-256", script.text)


if __name__ == "__main__":
    unittest.main()
