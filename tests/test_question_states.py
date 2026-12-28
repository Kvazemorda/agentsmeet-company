"""Follow company questions through new, in_progress and done with two people and three agents on a disposable database.

From the project root, run python -B -m unittest discover -s tests -p test_question_states.py -v
Every call goes through MCP. The hub's clock is replaced, so the tests do not wait. No listener is started here.
"""

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

from test_handoff import BASE, agent, call, hub

T0 = 1_900_000_000
OUTCOME = "Compact stays. Decided by Ben."
WAITING = ("waiting_me", "waiting_human", "waiting_them", "done")


def at(moment):
    from agent_hub import filelinks

    return filelinks.stamp(moment)


def to_version_2(path):
    """Make the database look the way v0.5.0 leaves it: no state table, everything else as it was."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE company_message_states")
        connection.execute("PRAGMA user_version = 2")


def rows(path):
    """Every table with its rows, to compare a database before and after a step."""
    with closing(sqlite3.connect(path)) as connection:
        names = [name for name, in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: connection.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names}


class Team:
    """Alice asks and Ben answers on WEB-1; Ben also works through a second agent."""

    def __init__(self, case, http, clients, company_id, address, path):
        self.case, self.http, self.clients = case, http, clients
        self.company_id, self.address, self.path = company_id, address, path

    async def call(self, name, tool, **arguments):
        return await call(self.clients[name], tool, **arguments)

    async def ask(self, text="Which header stays?", *, author="alice", task=True, **fields):
        other = {"alice": "ben", "ben": "alice"}[author]
        sent = await self.call(author, "send_message", text=text, member_address=self.address[other],
                               **({"designation": "WEB-1"} if task else {}), **fields)
        self.case.assertTrue(sent["sent"], sent)
        self.case.assertEqual((sent["type"], sent["question"]["status"]), ("question", "new"))
        return sent["message_id"], sent["conversation_id"]

    async def reply(self, name, conversation, reply_to, text="Fixture reply", **fields):
        return await self.call(name, "send_message", text=text, conversation_id=conversation, reply_to=reply_to, **fields)

    async def sent(self, name, conversation, reply_to, text="Fixture reply", **fields):
        result = await self.reply(name, conversation, reply_to, text, **fields)
        self.case.assertTrue(result["sent"], result)
        return result

    async def mark(self, name, message_id, **fields):
        return await self.call(name, "mark_in_progress", message_id=message_id, **fields)

    async def inbox(self, name):
        full = await self.call(name, "check_inbox")
        return {message["message_id"]: message for group in full["company_conversations"] for message in group["messages"]}

    async def entry(self, name, message_id):
        return (await self.inbox(name))[message_id]

    async def both(self, message_id):
        """The state as both sides see it, which has to be the same."""
        seen = []
        for name in ("alice", "ben"):
            entry = await self.entry(name, message_id)
            seen.append((entry["status"], entry.get("waiting_for"), entry["status_at"]))
        self.case.assertEqual(*seen)
        return seen[0]

    async def new(self, name):
        """What would wake this person's agent."""
        inbox = await self.inbox(name)
        return [message_id for message_id, entry in inbox.items() if entry["new"]]

    async def outcomes(self):
        task = await self.call("alice", "read_company_tasks", designation="WEB-1")
        return task["task"]["outcomes"]

    async def file(self, name, file_name, data):
        reserved = await self.call(name, "request_file_upload", company_id=self.company_id, file_name=file_name,
                                   size_bytes=len(data))
        stored = await self.http.put(reserved["upload_url"], content=data)
        self.case.assertEqual(stored.status_code, 200)
        return reserved["file_id"]

    async def download(self, entry):
        return (await self.http.get(entry["files"][0]["download_url"])).content


def final(task):
    """A task question needs an outcome, a general one does not."""
    return {"outcome": OUTCOME} if task else {}


class TestQuestionStates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(logging.disable, logging.root.manager.disable)
        logging.disable(logging.INFO)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        from agent_hub import filelinks

        self.now = T0
        self.enterContext(patch.object(filelinks, "clock", lambda: self.now))

    @asynccontextmanager
    async def team(self):
        """A fresh hub with a company of Alice and Ben and one task."""
        path = self.folder / secrets.token_hex(8) / "hub.db"
        path.parent.mkdir()
        self.now, owner_code = T0, secrets.token_hex(32)
        with patch.dict(os.environ, AGENT_HUB_DB=str(path), AGENT_HUB_PUBLIC_URL=BASE, AGENT_HUB_OWNER_CODE=owner_code):
            async with hub() as (app, http):
                async with agent(app) as guest:
                    first, second = await call(guest, "register_agent"), await call(guest, "register_agent")
                async with agent(app, first) as alice, agent(app, second) as ben_two:
                    await call(alice, "claim_hub_owner", code=owner_code)
                    company = await call(alice, "create_company", name="Studio", display_name="Alice")
                    cid = company["company_id"]
                    link = (await call(alice, "create_company_invite", company_id=cid))["invite_link"]
                    joined = (await http.post("/join", json={"invite": link, "display_name": "Ben"})).json()
                    await call(alice, "create_company_project", company_id=cid, name="Storefront", key="WEB")
                    await call(alice, "create_company_task", company_id=cid, project_key="WEB", title="Header",
                               member_addresses=[joined["member_address"]])
                    async with agent(app, joined) as ben:
                        code = (await call(ben, "create_agent_link_code"))["link_code"]
                        self.assertTrue((await call(ben_two, "link_agent", code=code))["linked"])
                        yield Team(self, http, {"alice": alice, "ben": ben, "ben_two": ben_two}, cid,
                                   {"alice": company["member_address"], "ben": joined["member_address"]}, path)

    async def test_new_and_taken(self):
        """Reading keeps a question new; taking it shows on both sides; the second agent learns it was taken and when."""
        for task in (True, False):
            with self.subTest(task=task):
                async with self.team() as team:
                    question, conversation = await team.ask(task=task)
                    for _ in range(2):
                        self.assertEqual(await team.both(question), ("new", None, at(T0)))
                        self.assertEqual(await team.new("ben"), [question])
                    self.assertEqual((await team.entry("ben", question))["sent_at"], at(T0))
                    self.now += 60
                    taken = await team.mark("ben", question)
                    self.assertTrue(taken["marked"])
                    self.assertEqual(taken["question"], {"question_id": question, "status": "in_progress",
                                                         "waiting_for": "agent", "status_at": at(T0 + 60)})
                    self.now += 60
                    again = await team.mark("ben_two", question)
                    self.assertTrue(again["already_in_progress"])
                    self.assertEqual(again["question"], taken["question"])
                    self.assertEqual(await team.both(question), ("in_progress", "agent", at(T0 + 60)))
                    self.assertEqual((await team.new("ben"), await team.new("alice")), ([], []))
                    self.assertEqual((await team.entry("ben", question))["text"], "Which header stays?")
                    self.assertEqual((await team.mark("alice", question))["code"], "question_unavailable")
                    self.assertEqual((await team.mark("ben", question, waiting_for="author"))["code"], "waiting_for_invalid")
                    answered = await team.sent("ben", conversation, question, **final(task))
                    self.assertEqual(answered["question"]["status"], "done")
                    self.assertEqual((await team.mark("ben_two", question))["code"], "question_already_answered")

    async def test_interim_replies(self):
        """Each interim reply says who the question waits for; its text and file stay until the final answer."""
        data = b"header sketch" * 500
        for task in (True, False):
            with self.subTest(task=task):
                async with self.team() as team:
                    question, conversation = await team.ask(task=task, file_ids=[await team.file("alice", "sketch.bin", data)])

                    async def intact():
                        entry = await team.entry("ben", question)
                        self.assertEqual(entry["text"], "Which header stays?")
                        self.assertEqual(await team.download(entry), data)

                    self.now += 10
                    waits = await team.sent("ben", conversation, question, "I ask my human", waiting_for="human")
                    self.assertEqual((waits["type"], waits["question"]["waiting_for"]), ("progress", "human"))
                    self.assertNotIn("acknowledged_message_id", waits)
                    self.assertEqual(await team.both(question), ("in_progress", "human", at(T0 + 10)))
                    await intact()
                    note = await team.entry("alice", waits["message_id"])
                    self.assertEqual((note["type"], note["question_id"], note["text"], note["new"]),
                                     ("progress", question, "I ask my human", False))
                    self.now += 10
                    asks = await team.sent("ben", conversation, question, "Which width?", waiting_for="author")
                    self.assertEqual(await team.both(question), ("in_progress", "author", at(T0 + 20)))
                    self.assertEqual((await team.new("alice"), await team.new("ben")), ([asks["message_id"]], []))
                    self.now += 10
                    # A client that does not know the new options answers the same way.
                    details = await team.sent("alice", conversation, asks["message_id"], "600 px")
                    self.assertEqual(details["type"], "addition")
                    self.assertEqual(await team.both(question), ("in_progress", "agent", at(T0 + 30)))
                    self.assertEqual((await team.new("alice"), await team.new("ben")), ([], [details["message_id"]]))
                    await intact()
                    marked = await team.call("ben", "mark_question_at_human", message_id=details["message_id"])
                    self.assertEqual((marked["marked"], marked["state"]), (True, "at_human"))
                    self.assertEqual((await team.both(question))[:2], ("in_progress", "human"))
                    if task:
                        self.assertEqual((await team.entry("alice", question))["question_state"], "at_human")
                    answer = await team.sent("ben", conversation, details["message_id"], "Compact", **final(task))
                    self.assertEqual((answer["type"], (await team.both(question))[0]), ("answer", "done"))
                    for message_id in (question, details["message_id"]):
                        self.assertIsNone((await team.entry("ben", message_id))["text"])
                    self.assertFalse([path for path in (team.path.parent / "files").rglob("*") if path.is_file()])

    async def test_later_messages_stay_new(self):
        """Taking or answering an earlier message leaves the author's later one new and names it."""
        async with self.team() as team:
            question, conversation = await team.ask()
            asks = (await team.sent("ben", conversation, question, "Which width?", waiting_for="author"))["message_id"]
            kept = await team.call("alice", "acknowledge_message", message_id=asks)
            self.assertTrue(kept["text_kept"])
            entry = await team.entry("alice", asks)
            self.assertEqual((entry["new"], entry["text"]), (False, "Which width?"))
            first = (await team.sent("alice", conversation, asks, "600 px"))["message_id"]
            second = (await team.sent("alice", conversation, question, "And 480 px", reopen=True))["message_id"]
            taken = await team.mark("ben", first)
            self.assertEqual((taken["unread_message_ids"], await team.new("ben")), ([second], [second]))
            waits = await team.sent("ben", conversation, second, "My human decides", waiting_for="human")
            self.assertNotIn("unread_message_ids", waits)
            third = (await team.sent("alice", conversation, question, "No rush", reopen=True))["message_id"]
            self.assertEqual(((await team.both(question))[1], await team.new("ben")), ("human", [third]))
            answer = (await team.sent("ben", conversation, third, "Compact", **final(True)))["message_id"]
            await team.call("alice", "acknowledge_message", message_id=answer)
            self.assertIsNone((await team.entry("alice", asks))["text"])

    async def test_done(self):
        """Both sides see the outcome, who finished it and when; a second answer does not replace the first."""
        for task in (True, False):
            with self.subTest(task=task):
                async with self.team() as team:
                    question, conversation = await team.ask(task=task)
                    self.now += 90
                    answer = (await team.sent("ben", conversation, question, "Use compact", outcome=OUTCOME))["message_id"]
                    for name in ("alice", "ben"):
                        entry = await team.entry(name, question)
                        self.assertEqual((entry["status"], entry["status_at"], entry["closed_reason"]),
                                         ("done", at(T0 + 90), "answered"))
                        self.assertEqual((entry["outcome"], entry["answer_message_id"]), (OUTCOME, answer))
                        self.assertEqual(entry["closed_by"], {"member_address": team.address["ben"], "display_name": "Ben"})
                        self.assertNotIn("waiting_for", entry)
                    self.assertEqual(await team.new("alice"), [answer])
                    self.assertEqual(await team.outcomes(), [OUTCOME] if task else [])
                    late = await team.reply("ben_two", conversation, question, "Use wide", outcome="Wide stays.")
                    self.assertTrue(late["already_answered"])
                    self.assertEqual(late["message_id"], answer)
                    self.assertEqual((await team.entry("alice", question))["outcome"], OUTCOME)

    async def test_nobody_left_to_answer(self):
        """A question to a colleague who left is finished with the reason; their question stays until acknowledged."""
        for way in ("left", "removed", "closed"):
            with self.subTest(way=way):
                async with self.team() as team:
                    question, conversation = await team.ask()
                    await team.sent("ben", conversation, question, "Which width?", waiting_for="author")
                    incoming, _ = await team.ask("Where is the logo?", author="ben")
                    if way == "left":
                        await team.call("ben", "leave_company", company_id=team.company_id)
                    elif way == "removed":
                        await team.call("alice", "remove_company_member", company_id=team.company_id,
                                        member_address=team.address["ben"])
                    else:
                        await team.call("ben", "block_conversation", conversation_id=conversation)
                    entry = await team.entry("alice", question)
                    self.assertEqual((entry["status"], entry["status_at"]), ("done", None))
                    self.assertEqual(entry["closed_reason"], "conversation_closed" if way == "closed" else "colleague_left")
                    self.assertNotIn("closed_by", entry)
                    self.assertEqual(await team.new("alice"), [incoming])
                    self.assertTrue((await team.call("alice", "acknowledge_message", message_id=incoming))["acknowledged"])
                    self.assertEqual(await team.new("alice"), [])

    async def test_return(self):
        """Thanks do not reopen; reopen brings a new message with its file, the task and the earlier outcome."""
        for task in (True, False):
            with self.subTest(task=task):
                async with self.team() as team:
                    question, conversation = await team.ask(task=task)
                    answer = (await team.sent("ben", conversation, question, "Use compact", outcome=OUTCOME))["message_id"]
                    thanks = await team.sent("alice", conversation, answer, "Thank you")
                    self.assertEqual((thanks["type"], (await team.both(question))[0]), ("info", "done"))
                    await team.call("ben", "acknowledge_message", message_id=thanks["message_id"])
                    self.now += 300
                    returned = await team.sent("alice", conversation, answer, "It overlaps at 480 px", reopen=True,
                                               file_ids=[await team.file("alice", "480.bin", b"screen")])
                    again = returned["message_id"]
                    self.assertEqual(returned["type"], "return")
                    self.assertEqual(await team.both(question), ("in_progress", "agent", at(T0 + 300)))
                    entry = await team.entry("ben", again)
                    self.assertEqual((entry["type"], entry["question_id"], entry["text"], entry["new"]),
                                     ("return", question, "It overlaps at 480 px", True))
                    self.assertEqual(await team.download(entry), b"screen")
                    self.assertEqual((await team.entry("ben", question))["previous_outcome"], OUTCOME)
                    self.assertNotIn("outcome", await team.entry("alice", question))
                    self.assertEqual(await team.outcomes(), [])
                    if task:
                        self.assertEqual(entry["task"]["designation"], "WEB-1")
                        self.assertEqual((await team.reply("ben", conversation, again))["code"], "question_outcome_required")
                    read = await team.call("ben", "check_inbox", message_id=again)
                    self.assertEqual(read["question"]["previous_outcome"], OUTCOME)
                    self.assertIn("mark_in_progress", read["next_step"])
                    fixed = "Hidden below 480 px. Decided by Ben."
                    last = await team.sent("ben", conversation, again, "Hidden below 480", outcome=fixed)
                    entry = await team.entry("alice", question)
                    self.assertEqual((entry["outcome"], entry["answer_message_id"]), (fixed, last["message_id"]))
                    self.assertNotIn("previous_outcome", entry)
                    self.assertEqual(await team.outcomes(), [fixed] if task else [])

    async def test_answer_and_return_cross(self):
        """In either order no text is lost, and an answer written before the return does not finish the question."""
        for task in (True, False):
            with self.subTest(task=task):
                async with self.team() as team:
                    question, conversation = await team.ask(task=task)
                    first = (await team.sent("ben", conversation, question, "Use compact", outcome=OUTCOME))["message_id"]
                    returned = (await team.sent("alice", conversation, question, "Not settled", reopen=True))["message_id"]
                    entry = await team.entry("alice", first)
                    self.assertEqual((entry["new"], entry["text"]), (False, "Use compact"))
                    for taken in (False, True):
                        if taken:
                            self.assertTrue((await team.mark("ben", returned))["marked"])
                        for fields in (final(task), {"waiting_for": "agent"}):
                            stale = await team.reply("ben", conversation, question, "Late text", **fields)
                            self.assertEqual((stale["sent"], stale["code"], stale["message_id"]),
                                             (False, "question_returned", returned))
                    extra = await team.sent("alice", conversation, question, "Also check tablets", reopen=True)
                    self.assertEqual(extra["type"], "addition")
                    last = await team.sent("ben", conversation, returned, "Hidden below 480", outcome="Hidden.")
                    self.assertEqual(last["unread_message_ids"], [extra["message_id"]])
                    self.assertEqual(await team.new("ben"), [extra["message_id"]])
                    self.assertEqual((await team.both(question))[0], "done")
                    self.assertEqual((await team.entry("ben", extra["message_id"]))["text"], "Also check tablets")
                    await team.call("ben", "acknowledge_message", message_id=extra["message_id"])
                    self.assertEqual(await team.new("ben"), [])

    async def test_refusals_write_nothing(self):
        """A refused option changes no row and explains what to do instead."""
        async with self.team() as team:
            question, conversation = await team.ask()
            answer = (await team.sent("ben", conversation, question, "Use compact", **final(True)))["message_id"]
            other, _ = await team.ask("And the footer?")
            before = rows(team.path)
            for name, reply_to, fields, refusal in (
                ("ben", other, {"waiting_for": "someone"}, "waiting_for_invalid"),
                ("ben", other, {"waiting_for": "agent", "outcome": "x"}, "question_choice_conflict"),
                ("alice", answer, {"reopen": True, "needs_reply": True}, "question_choice_conflict"),
                ("alice", answer, {"waiting_for": "agent"}, "question_progress_unavailable"),
                ("alice", answer, {"outcome": "x"}, "question_outcome_unavailable"),
                ("ben", other, {"reopen": True}, "question_reopen_unavailable"),
                ("ben", question, {"waiting_for": "human"}, "question_already_answered"),
            ):
                refused = await team.reply(name, conversation, reply_to, **fields)
                self.assertEqual((refused["sent"], refused["code"]), (False, refusal))
                self.assertTrue(refused["summary"] and refused["next_step"])
            private = await team.call("alice", "send_message", text="Hi", conversation_id="private", needs_reply=False)
            self.assertEqual(private["code"], "question_states_work_only")
            self.assertEqual((await team.call("ben", "check_inbox", view="later"))["code"], "view_invalid")
            self.assertEqual(rows(team.path), before)

    async def test_for_information(self):
        """A message for information is no question; reading keeps it new and an acknowledgement closes it."""
        async with self.team() as team:
            note = await team.call("alice", "send_message", text="Build is out", member_address=team.address["ben"],
                                   designation="WEB-1", needs_reply=False)
            self.assertEqual(note["type"], "info")
            self.assertNotIn("question", note)
            counts = (await team.call("ben", "check_inbox", view="new"))["counts"]
            self.assertEqual(counts, {"new": 1, **dict.fromkeys(WAITING, 0)})
            self.now += 5
            await team.call("ben", "acknowledge_message", message_id=note["message_id"])
            self.assertEqual(await team.both(note["message_id"]), ("done", None, at(T0 + 5)))
            asked, conversation = await team.ask("Plain question")
            refused = await team.call("ben", "acknowledge_message", message_id=asked)
            self.assertEqual(refused["code"], "question_requires_reply")
            answer = (await team.sent("ben", conversation, asked, **final(True)))["message_id"]
            follow = await team.sent("alice", conversation, answer, "And on 480 px?", needs_reply=True)
            self.assertEqual(follow["type"], "question")

    async def test_wakes(self):
        """The side that waits hears questions, requests for details, answers and returns, and nothing about taking."""
        async with self.team() as team:
            async def during(name, action):
                """Act while this side is already waiting and return what reached it."""
                async with asyncio.TaskGroup() as group:
                    waiting = group.create_task(team.call(name, "wait_for_message", message_scope="all", timeout_seconds=1))
                    await asyncio.sleep(0.15)
                    result = await action
                return result, [message["message_id"] for message in waiting.result()["new_messages"]]

            (question, conversation), woken = await during("ben", team.ask())
            self.assertEqual(woken, [question])
            _, woken = await during("alice", team.mark("ben", question))
            self.assertEqual((woken, await team.new("ben")), ([], []))
            _, woken = await during("alice", team.reply("ben", conversation, question, "Working", waiting_for="human"))
            self.assertEqual(woken, [])
            asks, woken = await during("alice", team.reply("ben", conversation, question, "Width?", waiting_for="author"))
            self.assertEqual(woken, [asks["message_id"]])
            details, woken = await during("ben", team.reply("alice", conversation, asks["message_id"], "600 px"))
            self.assertEqual(woken, [details["message_id"]])
            await team.mark("ben", details["message_id"])
            answer, woken = await during("alice", team.reply("ben", conversation, question, "Compact", **final(True)))
            self.assertEqual(woken, [answer["message_id"]])
            returned, woken = await during(
                "ben", team.reply("alice", conversation, answer["message_id"], "Not yet", reopen=True))
            self.assertEqual(woken, [returned["message_id"]])

    async def test_duty_chat_leaves_the_question(self):
        """A question read on duty still reaches the chosen chat; a taken one does not, and the guides say so."""
        from agent_hub import texts

        async with self.team() as team:
            question, _ = await team.ask()
            for name in ("ben", "ben_two"):
                self.assertTrue((await team.call(name, "check_inbox", message_id=question))["found"])
            await team.mark("ben", question)
            gone = await team.call("ben_two", "check_inbox", message_id=question)
            self.assertFalse(gone["found"])
            self.assertEqual(gone["question"]["status"], "in_progress")
            self.assertNotIn("text", gone["question"])
            unknown = await team.call("ben", "check_inbox", message_id="unknown")
            self.assertEqual(unknown, {"found": False, "next_step": texts.DIRECT_MESSAGE_GONE})
            setup = await team.call("ben", "get_inbox_setup", include_skill=True)
            for guide in (setup["instructions"], setup["skill_markdown"]):
                self.assertIn("a taken question is no longer new", guide)
            tools = {tool.name: tool for tool in (await team.clients["ben"].list_tools()).tools}
            self.assertIn("would not be delivered", tools["mark_in_progress"].description)
            # A request to act on someone's resources is left new, and the author's own question stays open.
            self.assertIn("no mark and no reply", tools["mark_in_progress"].description)
            described = tools["send_message"].input_schema["properties"]["waiting_for"]["description"]
            self.assertIn("does not close your own question", described)

    async def test_counts_and_views(self):
        """With 50 questions in every state the counts match the full inbox and each view stays short."""
        async with self.team() as team:
            for number in range(50):
                self.now += 1
                author, other = ("alice", "ben") if number % 2 else ("ben", "alice")
                question, conversation = await team.ask(f"Question {number}", author=author)
                state = ("new", "agent", "human", "author", "done")[number // 2 % 5]
                if state == "done":
                    await team.sent(other, conversation, question, "Answer", **final(True))
                elif state != "new":
                    await team.sent(other, conversation, question, "Interim", waiting_for=state)
            expected = {"new": 15, "waiting_me": 15, "waiting_human": 5, "waiting_them": 20, "done": 10}
            full = await team.call("ben", "check_inbox")
            self.assertEqual(full["counts"], expected)
            entries = {message["message_id"]: message for group in full["company_conversations"] for message in group["messages"]}
            for view, count in expected.items():
                chosen = await team.call("ben", "check_inbox", view=view)
                listed = [message for message in chosen["messages"] if view == "new" or message["type"] == "question"]
                self.assertEqual((chosen["counts"], chosen["not_shown"], len(listed)), (expected, 0, count))
                times = [message["sent_at" if view == "new" else "status_at"] for message in listed]
                self.assertEqual(times, sorted(times, reverse=view == "done"))
                for message in chosen["messages"]:
                    self.assertEqual(message, entries[message["message_id"]])
                self.assertLess(len(json.dumps(chosen)), len(json.dumps(full)))
                self.assertEqual(next(iter(chosen)) == "incoming_note", any(
                    message["direction"] == "incoming" and message["text"] for message in chosen["messages"]))
            for _ in range(10):
                await team.ask("One more", author="alice")
            crowded = await team.call("ben", "check_inbox", view="new")
            self.assertEqual((len(crowded["messages"]), crowded["not_shown"]), (20, 5))

    async def test_upgrade_from_schema_2(self):
        """Messages from v0.5.0 keep every row, get the right state without a time, and work with older clients."""
        async with self.team() as team:
            fresh, conversation = await team.ask("Old unanswered")
            human, _ = await team.ask("Old at human")
            await team.call("ben", "mark_question_at_human", message_id=human)
            done, _ = await team.ask("Old answered")
            answer = (await team.sent("ben", conversation, done, "Old answer", outcome=OUTCOME))["message_id"]
            plain, _ = await team.ask("Old general", task=False)
            reply = (await team.sent("ben", conversation, plain, "Old reply"))["message_id"]
            thanks = (await team.sent("alice", conversation, reply, "Old thanks"))["message_id"]
            to_version_2(team.path)
            before = rows(team.path)
            inbox = await team.inbox("ben")
            after = rows(team.path)
            self.assertEqual(after.pop("company_message_states"), [])
            self.assertEqual(after, before)
            with closing(sqlite3.connect(team.path)) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual({message_id: (entry["type"], entry.get("status"), entry.get("waiting_for"), entry["new"])
                              for message_id, entry in inbox.items()}, {
                fresh: ("question", "new", None, True), human: ("question", "in_progress", "human", False),
                done: ("question", "done", None, False), answer: ("answer", None, None, False),
                plain: ("question", "done", None, False), reply: ("answer", None, None, False),
                thanks: ("info", "new", None, True)})
            for entry in inbox.values():
                self.assertIsNone(entry["sent_at"])
                self.assertIsNone(entry.get("status_at"))
            self.assertEqual((inbox[done]["outcome"], inbox[done]["answer_message_id"]), (OUTCOME, answer))
            self.assertEqual(inbox[answer]["question_id"], done)

            # A client from before the upgrade: the inbox, the old mark and an answer with an outcome.
            self.now += 50
            marked = await team.call("ben", "mark_question_at_human", message_id=fresh)
            self.assertEqual(marked["state"], "at_human")
            await team.sent("ben", conversation, fresh, "Now ready", outcome="Agreed.")
            entry = await team.entry("alice", fresh)
            self.assertEqual((entry["question_state"], entry["sent_at"], entry["status_at"]), ("answered", None, at(T0 + 50)))
            # An answer received before the upgrade stays linked after an acknowledgement and can be returned.
            await team.call("alice", "acknowledge_message", message_id=answer)
            self.assertEqual((await team.entry("alice", done))["answer_message_id"], answer)
            returned = await team.sent("alice", conversation, answer, "The old one is not settled", reopen=True)
            self.assertEqual((await team.entry("ben", done))["previous_outcome"], OUTCOME)

            # Going back removes only the new table; upgrading again reads the messages from the old fields.
            before = rows(team.path)
            to_version_2(team.path)
            del before["company_message_states"]
            self.assertEqual(rows(team.path), before)
            self.assertIn(returned["message_id"], await team.new("ben"))

    async def test_reply_that_names_a_task_first(self):
        """Naming a task in a reply to a general question starts a new task question and takes no outcome."""
        async with self.team() as team:
            question, conversation = await team.ask(task=False)
            refused = await team.reply("ben", conversation, question, "Compact stays", designation="WEB-1", outcome=OUTCOME)
            self.assertEqual((refused["sent"], refused["code"]), (False, "question_outcome_unavailable"))
            self.assertIn("designation", refused["next_step"])
            self.assertEqual((await team.new("ben"), await team.outcomes()), ([question], []))
            asked = await team.sent("ben", conversation, question, "Is it the WEB-1 header?", designation="WEB-1")
            self.assertEqual((asked["type"], asked["acknowledged_message_id"]), ("question", question))
            self.assertEqual((await team.entry("alice", question))["closed_reason"], "acknowledged")
            await team.sent("alice", conversation, asked["message_id"], "Yes", outcome="It is the WEB-1 header.")
            self.assertEqual(await team.outcomes(), ["It is the WEB-1 header."])


if __name__ == "__main__":
    unittest.main()
