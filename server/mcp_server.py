"""A dependency-free MCP server over stdio.

Deliberately stdlib-only: the extension ships as an .mcpb bundle that runs on
whatever python3 the host distro provides, so vendoring a package tree (and its
platform-specific wheels) would be a portability liability rather than a help.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from typing import Any, Callable

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = PROTOCOL_VERSIONS[0]

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class ToolError(Exception):
    """Raised by a tool to report a failure back to the model as tool output."""


class Tool:
    def __init__(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: Callable[..., Any],
        annotations: dict[str, Any] | None = None,
    ):
        self.name = name
        self.description = description
        self.schema = schema
        self.handler = handler
        self.annotations = annotations or {}

    def spec(self) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.schema,
        }
        if self.annotations:
            spec["annotations"] = self.annotations
        return spec


class MCPServer:
    def __init__(self, name: str, version: str, instructions: str = ""):
        self.name = name
        self.version = version
        self.instructions = instructions
        self.tools: dict[str, Tool] = {}
        self._protocol = DEFAULT_PROTOCOL
        #: Called after every tool call, whether it succeeded or not.
        self.after_call: Callable[[], None] | None = None
        #: Called with (tool name, arguments, result, seconds) after every
        #: tool call, e.g. to record a session for benchmarking.
        self.on_result: Callable[[str, dict, dict, float], None] | None = None

    # ------------------------------------------------------------ registration

    def tool(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        annotations: dict[str, Any] | None = None,
    ):
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.tools[name] = Tool(name, description, schema, fn, annotations)
            return fn

        return decorator

    # ------------------------------------------------------------------ result

    @staticmethod
    def _normalize(result: Any) -> dict[str, Any]:
        """Coerce a handler return value into an MCP tool result."""
        if isinstance(result, dict) and "content" in result:
            return result
        if isinstance(result, list):
            return {"content": result}
        if isinstance(result, dict):
            return {"content": [{"type": "text", "text": dumps(result)}]}
        if result is None:
            return {"content": [{"type": "text", "text": "ok"}]}
        return {"content": [{"type": "text", "text": str(result)}]}

    # ---------------------------------------------------------------- dispatch

    def _handle(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            requested = params.get("protocolVersion")
            self._protocol = (
                requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL
            )
            result = {
                "protocolVersion": self._protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return result

        if method == "ping":
            return {}

        if method == "tools/list":
            return {"tools": [t.spec() for t in self.tools.values()]}

        if method == "tools/call":
            tool_name = params.get("name")
            tool = self.tools.get(tool_name)
            if tool is None:
                raise JsonRpcError(INVALID_PARAMS, f"Unknown tool: {tool_name}")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise JsonRpcError(INVALID_PARAMS, "arguments must be an object")
            started = time.monotonic()
            result = None
            try:
                result = self._call(tool_name, tool, args)
                return result
            finally:
                if self.on_result is not None and result is not None:
                    try:
                        self.on_result(tool_name, args, result,
                                       time.monotonic() - started)
                    except Exception:  # noqa: BLE001 - never fails a call
                        log(f"on_result hook failed:\n{traceback.format_exc()}")
                if self.after_call is not None:
                    try:
                        self.after_call()
                    except Exception:  # noqa: BLE001 - never fails a call
                        log(f"after_call hook failed:\n{traceback.format_exc()}")

        raise JsonRpcError(METHOD_NOT_FOUND, f"Method not found: {method}")

    def _call(self, tool_name: str, tool: "Tool", args: dict) -> dict[str, Any]:
        try:
            return self._normalize(tool.handler(**args))
        except ToolError as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
        except TypeError as exc:
            # Most commonly a bad/missing argument from the model.
            return {
                "content": [
                    {"type": "text", "text": f"Invalid arguments for {tool_name}: {exc}"}
                ],
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001
            log(f"tool {tool_name} failed:\n{traceback.format_exc()}")
            return {
                "content": [
                    {"type": "text", "text": f"{type(exc).__name__}: {exc}"}
                ],
                "isError": True,
            }

    # -------------------------------------------------------------- main loop

    def run(self) -> None:
        # Results carry window titles and document text in any language;
        # they go out as UTF-8 rather than \uXXXX escapes.
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
        stdin = sys.stdin
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                self._send({"jsonrpc": "2.0", "id": None,
                            "error": {"code": PARSE_ERROR, "message": str(exc)}})
                continue

            if isinstance(message, list):
                # Batch requests are not used by any current MCP client.
                self._send({"jsonrpc": "2.0", "id": None,
                            "error": {"code": INVALID_REQUEST,
                                      "message": "Batch requests are not supported"}})
                continue

            msg_id = message.get("id")
            method = message.get("method")
            params = message.get("params") or {}

            if method is None:
                continue  # a response to something we sent; we send no requests

            try:
                result = self._handle(method, params)
            except JsonRpcError as exc:
                if msg_id is not None:
                    self._send({"jsonrpc": "2.0", "id": msg_id,
                                "error": {"code": exc.code, "message": exc.message}})
                continue
            except Exception as exc:  # noqa: BLE001
                log(f"internal error handling {method}:\n{traceback.format_exc()}")
                if msg_id is not None:
                    self._send({"jsonrpc": "2.0", "id": msg_id,
                                "error": {"code": INTERNAL_ERROR, "message": str(exc)}})
                continue

            # Notifications (no id) get no response.
            if msg_id is not None:
                self._send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    @staticmethod
    def _send(payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def dumps(value: Any) -> str:
    """JSON for a tool result: raw UTF-8 and no padding, since every byte of
    it is read by the model."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def log(message: str) -> None:
    """Diagnostics go to stderr; stdout is reserved for the JSON-RPC stream."""
    sys.stderr.write(f"[linux-computer-use] {message}\n")
    sys.stderr.flush()
