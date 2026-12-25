"""Thin MCP JSON-RPC 2.0 adapter wrapping the exact same 6 tools from tools.py.

Zero coupling to Hermes or UI transport; zero extra tools; zero shell/FS/SQL access.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from .tools import TOOL_NAMES, ToolBox

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "quant-option-c-lite-mcp", "version": "0.1.0"}


class QuantMcpServer:
    """Stdlib JSON-RPC 2.0 / MCP server exposing the exact 6 ToolBox tools."""

    def __init__(
        self,
        toolbox: ToolBox,
        *,
        scopes: frozenset[str] = frozenset(("public_read",)),
    ) -> None:
        self.toolbox = toolbox
        self.scopes = frozenset(scopes)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": item["name"],
                "description": item["description"],
                "inputSchema": item["input_schema"],
            }
            for item in self.toolbox.tool_definitions()
        ]

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "INVALID_REQUEST"},
            }
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        # Notifications have no id and expect no reply.
        if msg_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": self.list_tools()}}

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if tool_name not in TOOL_NAMES:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": f"UNKNOWN_TOOL:{tool_name}"},
                }
            try:
                result = self.toolbox.invoke(tool_name, arguments, scopes=self.scopes)
            except ValueError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, separators=(",", ":"), allow_nan=False),
                        }
                    ],
                    "structuredContent": result,
                    "isError": False,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"METHOD_NOT_FOUND:{method}"},
        }

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """Process line-delimited JSON-RPC 2.0 MCP requests over stdio."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                reply: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "PARSE_ERROR"},
                }
            else:
                reply = self.handle_message(req)
            if reply is not None:
                out_stream.write(json.dumps(reply, separators=(",", ":"), allow_nan=False) + "\n")
                out_stream.flush()
