import unittest
from unittest.mock import AsyncMock, patch

import codex_computer_use_mcp as bridge


def app_request(thread_id, bundle_id, persistence, tool):
    return {
        "id": tool,
        "method": "mcpServer/elicitation/request",
        "params": {
            "threadId": thread_id,
            "serverName": "cua_repl",
            "mode": "form",
            "message": f"Allow Computer Use to use {bundle_id}?",
            "requestedSchema": {"type": "object", "properties": {}},
            "_meta": {
                "connector_id": "computer-use",
                "codex_approval_kind": "mcp_tool_call",
                "persist": persistence,
                "tool_name": tool,
                "tool_params": {"app": bundle_id},
            },
        },
    }


class AppApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_approval_covers_one_app_for_one_connection(self):
        session = bridge.CodexSession("unused")
        session.thread_id = "first"
        decisions = ["accept", "decline", "decline", "decline"]
        requests = [
            ("test.App", "get_app_state"),
            ("test.App", "click"),
            ("test.OtherApp", "get_app_state"),
            ("test.OtherApp", "click"),
        ]
        with (
            patch.object(bridge, "approve_app", AsyncMock(side_effect=decisions)) as dialog,
            patch.object(session, "send", AsyncMock()) as send,
        ):
            for app, tool in requests:
                await session.handle_server_request(app_request("first", app, ["session"], tool))
            self.assertEqual(dialog.await_count, 3)

            await session.close()
            session.thread_id = "second"
            await session.handle_server_request(app_request("second", "test.App", ["session"], "get_app_state"))
            self.assertEqual(dialog.await_count, 4)
            self.assertEqual(
                [call.args[0]["result"] for call in send.await_args_list],
                [{"action": "accept", "content": {}}] * 2
                + [{"action": "decline", "content": None}] * 3,
            )

    async def test_request_without_session_scope_still_prompts(self):
        session = bridge.CodexSession("unused")
        session.thread_id = "thread"
        with (
            patch.object(bridge, "approve_app", AsyncMock(side_effect=["accept", "decline"])) as dialog,
            patch.object(session, "send", AsyncMock()) as send,
        ):
            await session.handle_server_request(app_request("thread", "test.App", ["session"], "get_app_state"))
            await session.handle_server_request(app_request("thread", "test.App", [], "click"))
            self.assertEqual(dialog.await_count, 2)
            self.assertEqual(send.await_args.args[0]["result"], {"action": "decline", "content": None})
