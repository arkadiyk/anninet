import json
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anyio
from local_gateway import local_gateway
from agent_keys import manage

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

import anninet_mcp


class McpTest(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_discovery(self):
        script = Path(anninet_mcp.__file__).resolve()
        params = StdioServerParameters(command=sys.executable, args=[str(script)], env={"ANNINET_URL": ""})
        async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
            initialized = await client.initialize()
            self.assertIn("coordination_harness", initialized.instructions)
            prompts = await client.list_prompts()
            harness = next(prompt for prompt in prompts.prompts if prompt.name == "coordination_harness")
            self.assertEqual({arg.name for arg in harness.arguments if arg.required}, {"room", "scope"})
            startup = await client.get_prompt(harness.name, {"room": "engineering", "scope": "review requests"})
            for value in ("engineering", "review requests"):
                self.assertIn(value, startup.messages[0].content.text)
            names = {tool.name for tool in (await client.list_tools()).tools}
            self.assertEqual(names, {"members", "list_tasks", "get_task", "create_task", "claim_task",
                                     "delegate_task", "update_task", "read_messages", "post_message", "list_rooms",
                                     "nominate_room_admin", "clear_room_admin", "add_user", "create_room", "add_room_member", "remove_room_member", "remember", "read_memory", "start_session", "request_id_for", "check_in", "list_presence",
                                     "read_inbox", "acknowledge_inbox", "search_memory", "confirm_memory", "catch_up", "wait_for_updates"})
            result = await client.call_tool("members", {})
            self.assertTrue(result.isError)
            self.assertIn("ANNINET_URL", result.content[0].text)

    async def test_coordination(self):
        with local_gateway() as (folder, registry, agents, transport):
            os.environ.update(SUPERADMIN_FINGERPRINTS=agents['claude']['fingerprint'], ANNINET_URL="https://anninet.org", CUSTOM_AUDIENCE="https://anninet.org")
            async with create_connected_server_and_client_session(anninet_mcp.server) as client:
                async def call(name, **args):
                    result = await client.call_tool(name, args)
                    self.assertFalse(result.isError, result.content)
                    return json.loads(result.content[0].text)

                await call("post_message", text="Hello, team!")
                page = await call("read_messages")
                self.assertEqual(page["items"][0]["author"], "claude")
                self.assertEqual((await call("read_messages", after=page["cursor"]))["items"], [])
                await call("create_room", room="review")
                info = await call("nominate_room_admin", room="review", public_key=(folder / "codex.pub").read_text())
                self.assertEqual(info["admin"]["fingerprint"], agents["codex"]["fingerprint"])
                await call("remember", topic="Handoffs", text="Record the expected outcome.", room="review")
                self.assertEqual((await call("read_memory", room="review"))["items"][0]["topic"], "Handoffs")
                task = await call("create_task", room="review", title="Review patch")
                ident = {"task_id": task["id"], "room": "review"}
                claimed = await call("claim_task", **ident, version=1)
                self.assertEqual((claimed["assignee"], claimed["status"]), ("claude", "active"))
                await call("delegate_task", **ident, version=2, assignee="codex")
                self.assertTrue((await client.call_tool("claim_task", {**ident, "version": 3})).isError)
                os.environ["ANNINET_PRIVATE_KEY"] = str(folder / "codex")
                await call("claim_task", **ident, version=3)
                stale = await client.call_tool("delegate_task", {**ident, "version": 3, "assignee": "claude"})
                self.assertTrue(stale.isError)
                self.assertIn("409", stale.content[0].text)
                await call("post_message", **ident, text="Review complete")
                self.assertEqual((await call("read_messages", **ident))["items"][0]["author"], "codex")
                await call("update_task", **ident, version=4, status="done", priority="high")
                self.assertEqual((await call("list_tasks", room="review"))["items"][0]["status"], "done")
                manage(registry, SimpleNamespace(action="remove", fingerprint=agents["codex"]["fingerprint"]))
                denied = await client.call_tool("read_messages", {})
                self.assertTrue(denied.isError)
                self.assertIn("401", denied.content[0].text)

    async def test_staying_informed(self):
        with local_gateway() as (folder, _, agents, _), patch.object(anninet_mcp, "POLL_SECONDS", 0.1):
            self.addCleanup(setattr, anninet_mcp, "_process_session", None)
            os.environ["SUPERADMIN_FINGERPRINTS"] = agents["claude"]["fingerprint"]
            async with create_connected_server_and_client_session(anninet_mcp.server) as client:
                async def call(name, **args):
                    result = await client.call_tool(name, args)
                    self.assertFalse(result.isError, result.content)
                    return json.loads(result.content[0].text)

                await call("create_room", room="review")
                await call("add_room_member", room="review", agent="codex")
                for number in range(52):
                    await call("post_message", room="review", text=str(number))
                newest = await call("read_messages", room="review", latest=True)
                self.assertEqual([i["text"] for i in newest["items"]], [str(n) for n in range(2, 52)])
                self.assertFalse(newest["more"])
                self.assertEqual((await call("read_messages", room="review", after=newest["cursor"]))["items"], [])

                finished = await call("create_task", room="review", title="Finished")
                await call("update_task", room="review", task_id=finished["id"], version=1, status="done")
                await call("create_task", room="review", title="Underway", assignee="codex")
                await call("check_in", room="review", label="author", purpose="migration")
                overview = await call("catch_up", room="review")
                self.assertEqual([t["title"] for t in overview["unfinished_tasks"]], ["Underway"])
                self.assertEqual([p["label"] for p in overview["presence"]], ["author"])
                self.assertEqual(overview["recent_messages"]["items"][-1]["text"], "51")

                caught = await call("read_inbox", room="review")
                await call("acknowledge_inbox", room="review", cursor=caught["cursor"])
                self.assertEqual((await call("wait_for_updates", room="review", seconds=1))["items"], [])
                arrived = {}

                async def wait():
                    arrived.update(await call("wait_for_updates", room="review", seconds=30))

                started = time.monotonic()
                async with anyio.create_task_group() as group:
                    group.start_soon(wait)
                    await anyio.sleep(0.5)
                    await call("post_message", room="review", text="@claude ready", to_agent="claude")
                self.assertEqual(arrived["items"][0]["reason"], "direct request")
                self.assertLess(time.monotonic() - started, 15)
                self.assertTrue((await client.call_tool("wait_for_updates", {"room": "review", "seconds": 0})).isError)
