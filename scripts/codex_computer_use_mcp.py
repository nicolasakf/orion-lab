"""Expose Codex's native desktop controls as a local stdio MCP server."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sys
from typing import Any, Literal

from anyio import CancelScope
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError


DESKTOP_CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
APPROVAL_DIALOG = """
on run argv
    set decision to display dialog (item 1 of argv) with title "Prime Env Harness — Codex Computer Use" ¬
        buttons {"Decline", "Allow for this session"} default button "Decline" ¬
        cancel button "Decline" giving up after 20 with icon caution
    if gave up of decision then return "Decline"
    return button returned of decision
end run
"""


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpenApp(ToolArguments):
    app: str = Field(min_length=1, description="macOS app name or bundle ID")


class GetState(ToolArguments):
    full: bool = Field(default=False, description="Return the full accessibility tree")


class Click(ToolArguments):
    target: int | tuple[int, int] = Field(description="Element index or screenshot [x, y]")
    button: Literal["left", "right", "middle"] = "left"
    count: int = Field(default=1, ge=1, le=3)


class PressKey(ToolArguments):
    key: str = Field(min_length=1, description="One key or chord, e.g. Return or super+a")


class TypeText(ToolArguments):
    text: str


class Scroll(ToolArguments):
    target: int | tuple[int, int] = Field(description="Element index or screenshot [x, y]")
    direction: Literal["up", "down", "left", "right"]
    pages: int = Field(default=1, ge=1)


class Finish(ToolArguments):
    summary: str = Field(min_length=1, max_length=120, description="Short description of the observed outcome")


TOOLS = {
    "list_apps": (ToolArguments, "List native macOS apps and their bundle IDs."),
    "open_app": (OpenApp, "Select a native app and read its accessibility tree. Use the other tools on this MCP server to interact with the selected app."),
    "get_state": (GetState, "Read the selected app's accessibility tree. Refresh it after input before using element indices."),
    "screenshot": (ToolArguments, "Capture the selected app as MCP image blocks. In Prime Env, base64-decode each block's data into a temporary file and call attach_image to see it. Do not print the encoded data."),
    "click": (Click, "Click an element or coordinates in the selected app."),
    "press_key": (PressKey, "Press one key or chord in the selected app."),
    "type_text": (TypeText, "Type text into the focused control of the selected app."),
    "scroll": (Scroll, "Scroll the selected app."),
    "finish": (Finish, "Report the outcome after observing the final desktop state."),
}


class BridgeError(Exception):
    pass


async def approve_app(message: str) -> str:
    dialog = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript", "-e", APPROVAL_DIALOG, message,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(23):
            answer, _ = await dialog.communicate()
    finally:
        if dialog.returncode is None:
            try:
                dialog.kill()
            except ProcessLookupError:
                pass
            await dialog.wait()
    if dialog.returncode == 0 and answer.strip() == b"Allow for this session":
        return "accept"
    return "decline"


class CodexSession:
    def __init__(self, command: str):
        self.command = command
        self.process: asyncio.subprocess.Process | None = None
        self.thread_id: str | None = None
        self.runtime_initialized = False
        self.approved_apps: set[str] = set()
        self.next_id = 0
        self.lock = asyncio.Lock()

    async def send(self, message: dict[str, Any]) -> None:
        assert self.process is not None and self.process.stdin is not None
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.process is not None and self.process.stdout is not None
        self.next_id += 1
        request_id = self.next_id
        await self.send({"id": request_id, "method": method, "params": params})
        while line := await self.process.stdout.readline():
            message = json.loads(line)
            if "method" in message:
                if "id" in message:
                    await self.handle_server_request(message)
                continue
            if message.get("id") == request_id:
                if error := message.get("error"):
                    raise BridgeError(f"Codex {method}: {error['message']}")
                return message["result"]
        raise BridgeError("Codex app-server closed its connection")

    async def handle_server_request(self, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        if (
            message["method"] == "mcpServer/elicitation/request"
            and params.get("threadId") == self.thread_id
            and params.get("serverName") == "cua_repl"
        ):
            action = await self.resolve_app_approval(params)
            await self.send({"id": message["id"], "result": {
                "action": action, "content": {} if action == "accept" else None,
            }})
        else:
            await self.send({"id": message["id"], "error": {
                "code": -32601, "message": "The desktop bridge cannot handle this Codex request",
            }})

    async def resolve_app_approval(self, params: dict[str, Any]) -> str:
        meta = params.get("_meta") or {}
        schema = params.get("requestedSchema") or {}
        tool_params = meta.get("tool_params") or {}
        app = tool_params.get("app")
        message = params.get("message")
        if (
            params.get("mode") != "form"
            or meta.get("connector_id") != "computer-use"
            or meta.get("codex_approval_kind") != "mcp_tool_call"
            or schema.get("type") != "object"
            or schema.get("properties") != {}
            or not isinstance(message, str)
            or not isinstance(app, str)
            or not app.strip()
            or tool_params.keys() != {"app"}
        ):
            return "cancel"

        # Codex still checks app policy before every action. The bridge remembers
        # the user's response to eligible prompts for this Codex thread.
        persistence = meta.get("persist")
        session_allowed = isinstance(persistence, list) and "session" in persistence
        if session_allowed and app in self.approved_apps:
            return "accept"
        if isinstance(subtitle := meta.get("subtitle"), str) and subtitle:
            message += f"\n\n{subtitle}"
        try:
            action = await approve_app(message)
        except (OSError, TimeoutError):
            return "cancel"
        if session_allowed and action == "accept":
            self.approved_apps.add(app)
        return action

    async def start(self) -> None:
        # The app server initializes all enabled MCP servers for a new thread.
        # Keep this thread scoped to the one desktop tool the bridge calls.
        inventory = await asyncio.create_subprocess_exec(
            self.command, "mcp", "list", "--json", stdout=asyncio.subprocess.PIPE,
        )
        try:
            data, _ = await inventory.communicate()
        finally:
            if inventory.returncode is None:
                inventory.kill()
                await inventory.wait()
        if inventory.returncode:
            raise BridgeError("Could not read the Codex MCP configuration")
        servers = {entry["name"]: entry["enabled"] for entry in json.loads(data)}
        if not servers.get("cua_repl"):
            raise BridgeError("Enable Computer Use in the ChatGPT desktop app and open a local Codex chat first")
        overrides = []
        for name, enabled in servers.items():
            if enabled and name != "cua_repl":
                if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    raise BridgeError(f"Cannot isolate the desktop thread from Codex MCP server {name!r}")
                overrides.extend(("-c", f"mcp_servers.{name}.enabled=false"))
        self.process = await asyncio.create_subprocess_exec(
            self.command, *overrides, "app-server", "--listen", "stdio://",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024, start_new_session=True,
        )
        await self.request("initialize", {
            "clientInfo": {"name": "prime_env_harness", "title": "Prime Env Harness", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        })
        await self.send({"method": "initialized"})
        thread = await self.request("thread/start", {"ephemeral": True, "approvalPolicy": "on-request"})
        self.thread_id = thread["thread"]["id"]

    async def close(self) -> None:
        self.thread_id = None
        self.runtime_initialized = False
        self.approved_apps.clear()
        process, self.process = self.process, None
        if process is None:
            return
        # The app server owns its MCP subprocesses. Kill the group only if it
        # fails to shut down after its input closes.
        assert process.stdin is not None
        process.stdin.close()
        try:
            await asyncio.wait_for(process.communicate(), timeout=1.5)
        except TimeoutError:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()

    async def computer_use(self, arguments: dict[str, Any]) -> types.CallToolResult:
        response = await self.request("mcpServer/tool/call", {
            "threadId": self.thread_id, "server": "cua_repl", "tool": "js",
            "arguments": arguments,
        })
        return types.CallToolResult.model_validate(response)

    async def run(self, arguments: dict[str, Any]) -> types.CallToolResult:
        async with self.lock:
            try:
                async with asyncio.timeout(50):
                    if self.thread_id is None:
                        await self.start()
                    if not self.runtime_initialized:
                        # The runtime prints its own JavaScript API on first use.
                        # The MCP client uses the bridge's tool schemas instead.
                        initialized = await self.computer_use({
                            "code": "await cua.listApps({emit:false});",
                            "title": "Initializing native app tools",
                        })
                        if initialized.is_error:
                            return initialized
                        self.runtime_initialized = True
                    result = await self.computer_use(arguments)
                if "completion_summary" in arguments:
                    self.runtime_initialized = False
                return result
            except (asyncio.CancelledError, TimeoutError, OSError, ValueError, BridgeError):
                await self.close()
                raise


def desktop_call(name: str, arguments: ToolArguments) -> dict[str, Any]:
    # Serialize each argument as a JS literal. Callers never supply executable code.
    values = {key: json.dumps(value) for key, value in arguments.model_dump().items()}
    target = "globalThis.primeEnvApp"
    match name:
        case "list_apps":
            code = "await cua.listApps();"
        case "open_app":
            code = f"{target} = undefined; {target} = await cua.getApp({values['app']});"
        case "get_state":
            code = f"await {target}.getAXState({{disableDiffing: {values['full']}}});"
        case "screenshot":
            code = f"await {target}.getScreenshot();"
        case "click":
            code = f"await {target}.click({values['target']}, {{mouseButton: {values['button']}, clickCount: {values['count']}}});"
        case "press_key":
            code = f"await {target}.pressKey({values['key']});"
        case "type_text":
            code = f"await {target}.typeText({values['text']});"
        case "scroll":
            code = f"await {target}.scroll({values['target']}, {values['direction']}, {values['pages']});"
        case "finish":
            assert isinstance(arguments, Finish)
            return {"completion_summary": arguments.summary}
        case _:
            raise BridgeError(f"Unknown desktop tool: {name}")

    if name not in ("list_apps", "open_app"):
        code = f'if (!{target}) throw new Error("Select an app with open_app first."); {code}'
    if name in ("click", "press_key", "type_text", "scroll"):
        code += f" await {target}.getAXState();"
    return {"code": code, "title": TOOLS[name][1].split(".")[0], "timeout_ms": 40_000}


def make_server(session: CodexSession) -> Server:
    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield
        finally:
            with CancelScope(shield=True):
                await session.close()

    async def list_tools(_context, _params):
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=description, input_schema=model.model_json_schema())
            for name, (model, description) in TOOLS.items()
        ])

    async def call_tool(_context, params):
        try:
            if params.name not in TOOLS:
                raise BridgeError(f"Unknown desktop tool: {params.name}")
            model, _ = TOOLS[params.name]
            arguments = model.model_validate_json(json.dumps(params.arguments or {}), strict=True)
            result = await session.run(desktop_call(params.name, arguments))
            if params.name == "screenshot" and not result.is_error:
                images = [block for block in result.content if isinstance(block, types.ImageContent)]
                if not images:
                    raise BridgeError("Codex returned no screenshot. Check the app window and Screen Recording access.")
                return types.CallToolResult(content=images)
            return result
        except ValidationError as error:
            # The validation error can contain the original text or key input.
            message = error.json(include_input=False, include_url=False)
        except TimeoutError:
            message = "Codex computer use timed out. Select the app again before issuing another action."
        except (OSError, ValueError, BridgeError) as error:
            message = str(error)
        return types.CallToolResult(content=[types.TextContent(type="text", text=message)], is_error=True)

    return Server(
        "codex-computer-use", version="0.1.0", lifespan=lifespan,
        on_list_tools=list_tools, on_call_tool=call_tool,
    )


async def serve(command: str) -> None:
    server = make_server(CodexSession(command))
    async with stdio_server() as (read, write):
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        assert task is not None
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            await server.run(read, write, server.create_initialization_options())
        finally:
            loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", help="Path to the Codex executable")
    options = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("This bridge supports the macOS Codex desktop runtime")
    command = options.codex or (str(DESKTOP_CODEX) if DESKTOP_CODEX.is_file() else shutil.which("codex"))
    if not command:
        parser.error("Install the ChatGPT desktop app or pass --codex /path/to/codex")
    try:
        asyncio.run(serve(command))
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass


if __name__ == "__main__":
    main()
