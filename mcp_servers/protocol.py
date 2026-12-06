"""Server half of the tool-access path of MCP.

Both book-internal servers speak the same three methods — initialize,
tools/list, tools/call — over two transports. stdio carries one JSON-RPC
message per line; Streamable HTTP carries one JSON-RPC message per POST,
answered either as JSON or as a one-event SSE stream. Keeping the method
handling in one class is the point: the transport decides how bytes move,
not what a tool means.

Two failures that only a remote transport has are reproducible here on
purpose. A session can expire (404 with JSON-RPC code -32001), and a
request can fail transiently (503). Both are real costs of a network
boundary, and both need a deterministic switch if a book is to show a
client recovering from them.

stdio's stdout is the protocol channel; every diagnostic in this module
goes to stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
JSONRPC_VERSION = "2.0"
SESSION_HEADER = "Mcp-Session-Id"
SESSION_EXPIRED = -32001
HTTP_PATH = "/mcp"


@dataclass(frozen=True)
class ToolDef:
    """What tools/list says about one tool. The client sees exactly this;
    whether the handler actually honors it is the other side's business."""

    name: str
    description: str
    input_schema: dict
    read_only_hint: bool = True


@dataclass(frozen=True)
class CallResult:
    """One tool's answer. text is the human/model-facing part; structured
    carries rows a client can load without parsing prose."""

    text: str
    structured: dict | None = None
    is_error: bool = False


Handler = Callable[[dict], CallResult]


def error(code: int, message: str) -> dict:
    return {"code": code, "message": message}


class MCPServer:
    """Method dispatch shared by both transports."""

    def __init__(
        self,
        name: str,
        tools: dict[str, tuple[ToolDef, Handler]],
        *,
        instructions: str = "",
    ) -> None:
        self._name = name
        self._tools = tools
        self._instructions = instructions
        self._session_id: str | None = None
        self._requests_since_initialize = 0
        self._lock = threading.Lock()
        # A bounded session makes expiry reproducible; None means no cap.
        self.session_max_requests: int | None = None
        # The Nth non-initialize request fails with 503 once, to exercise
        # a client's backoff rather than a human's patience.
        self.drop_request: int | None = None
        self._dropped = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def initialize(self) -> dict:
        with self._lock:
            self._session_id = uuid.uuid4().hex
            self._requests_since_initialize = 0
            # The dropped request is a one-shot injected fault. Clearing
            # it on a reconnect would make recovery impossible: every
            # new session would fail at the same request number again.
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self._name, "version": "0.1.0"},
            "instructions": self._instructions,
        }

    def session_valid(self, session_id: str | None) -> bool:
        with self._lock:
            if self._session_id is None or session_id != self._session_id:
                return False
            if (
                self.session_max_requests is not None
                and self._requests_since_initialize >= self.session_max_requests
            ):
                # Expire by forgetting the id: the next initialize mints a
                # new one, which is what a client's recovery must discover.
                self._session_id = None
                return False
            return True

    def should_drop(self) -> bool:
        with self._lock:
            self._requests_since_initialize += 1
            if self.drop_request is None or self._dropped:
                return False
            if self._requests_since_initialize != self.drop_request:
                return False
            self._dropped = True
            return True

    def handle(self, message: dict) -> dict | None:
        """Return a JSON-RPC response, or None for a notification."""
        method = message.get("method")
        msg_id = message.get("id")
        params: dict = message.get("params") or {}
        if msg_id is None:
            # notifications/initialized has no reply by design; answering
            # one would leave the client waiting on an id it never sent.
            return None
        result: dict
        failure: dict | None = None
        if method == "initialize":
            result = self.initialize()
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": spec.name,
                        "description": spec.description,
                        "inputSchema": spec.input_schema,
                        "annotations": {"readOnlyHint": spec.read_only_hint},
                    }
                    for spec, _ in self._tools.values()
                ]
            }
        elif method == "tools/call":
            name = params.get("name", "")
            entry = self._tools.get(name)
            if entry is None:
                failure = error(-32602, f"unknown tool: {name!r}")
            else:
                try:
                    outcome = entry[1](params.get("arguments") or {})
                    result = {
                        "content": [{"type": "text", "text": outcome.text}],
                        "isError": outcome.is_error,
                    }
                    if outcome.structured is not None:
                        result["structuredContent"] = outcome.structured
                except Exception as exc:  # a tool error is data, not a crash
                    failure = error(-32603, str(exc).splitlines()[0][:200])
        elif method == "ping":
            result = {}
        else:
            failure = error(-32601, f"method not found: {method!r}")
        envelope: dict = {"jsonrpc": JSONRPC_VERSION, "id": msg_id}
        if failure is not None:
            envelope["error"] = failure
        else:
            envelope["result"] = result
        return envelope

    def stdio_serve(self) -> None:
        """One line in, one line out. Nothing else reaches stdout."""
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[server] bad frame: {exc}", file=sys.stderr, flush=True)
                continue
            response = self.handle(message)
            if response is not None:
                print(
                    json.dumps(response, ensure_ascii=False),
                    file=sys.stdout,
                    flush=True,
                )

    def http_serve(
        self, host: str, port: int, *, token: str | None = None, sse: bool = False
    ) -> ThreadingHTTPServer:
        server = self
        outer = self

        class RequestHandler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                # Default logging writes to stderr; the demo owns stderr
                # and a flood of request lines hides the phenomena.
                return

            def _send(self, status: int, payload: dict | None, headers: dict) -> None:
                body = (
                    b""
                    if payload is None
                    else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                )
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802 - stdlib spelling
                if self.path != HTTP_PATH:
                    self._send(404, None, {})
                    return
                if (
                    token is not None
                    and self.headers.get("Authorization") != f"Bearer {token}"
                ):
                    self._send(
                        401,
                        {
                            "jsonrpc": JSONRPC_VERSION,
                            "id": None,
                            "error": error(-32000, "unauthorized"),
                        },
                        {"Content-Type": "application/json"},
                    )
                    return
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    message = json.loads(self.rfile.read(length))
                except json.JSONDecodeError as exc:
                    self._send(
                        400,
                        {
                            "jsonrpc": JSONRPC_VERSION,
                            "id": None,
                            "error": error(-32700, f"parse error: {exc}"),
                        },
                        {"Content-Type": "application/json"},
                    )
                    return
                is_initialize = message.get("method") == "initialize"
                is_notification = message.get("id") is None
                if not is_initialize and not server.session_valid(
                    self.headers.get(SESSION_HEADER)
                ):
                    self._send(
                        404,
                        {
                            "jsonrpc": JSONRPC_VERSION,
                            "id": message.get("id"),
                            "error": error(SESSION_EXPIRED, "session expired"),
                        },
                        {"Content-Type": "application/json"},
                    )
                    return
                # Only counted requests can be dropped. A notification
                # has no reply to retry, so failing it would strand the
                # handshake instead of exercising a tool call's backoff.
                if not is_initialize and not is_notification and server.should_drop():
                    self._send(503, None, {})
                    return
                response = outer.handle(message)
                headers: dict[str, str] = {}
                if is_initialize:
                    # The client must echo this id on every later request;
                    # losing it is the session-expiry path.
                    headers[SESSION_HEADER] = server.session_id or ""
                if response is None:
                    self._send(202, None, headers)
                    return
                if sse or "text/event-stream" in self.headers.get("Accept", ""):
                    headers["Content-Type"] = "text/event-stream"
                    headers["Cache-Control"] = "no-cache"
                    body = (
                        "event: message\ndata: "
                        + json.dumps(response, ensure_ascii=False)
                        + "\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                headers["Content-Type"] = "application/json"
                self._send(200, response, headers)

        httpd = ThreadingHTTPServer((host, port), RequestHandler)
        httpd.daemon_threads = True
        return httpd


def registration_snippet(
    name: str,
    *,
    transport: str,
    command: list[str] | None = None,
    url: str | None = None,
    cwd: str | None = None,
) -> str:
    """The address a server can state about itself, and nothing else.

    Approval, allowed tools and credentials are client-side decisions; a
    server that printed its own grant would be deciding its own access.
    """
    entry: dict[str, object] = {"transport": transport}
    if transport == "stdio":
        if not command:
            raise ValueError("stdio registration needs a command")
        entry["command"] = command[0]
        entry["args"] = command[1:]
        if cwd is not None:
            entry["cwd"] = cwd
    elif transport == "http":
        if not url:
            raise ValueError("http registration needs a url")
        entry["url"] = url
    else:
        raise ValueError(f"unsupported transport {transport!r}")
    return json.dumps({"mcpServers": {name: entry}}, ensure_ascii=False, indent=2)


def print_registration(snippet: str) -> None:
    """stdout is the protocol channel on stdio; diagnostics go to stderr."""
    print(snippet, file=sys.stderr, flush=True)


def add_server_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--token", default=None)
    parser.add_argument("--sse", action="store_true")
    parser.add_argument("--session-max-requests", type=int, default=None)
    parser.add_argument("--drop-request", type=int, default=None)
    parser.add_argument("--print-config", action="store_true")


def serve(
    server: MCPServer,
    args: argparse.Namespace,
    *,
    default_port: int,
    module: str,
) -> None:
    if args.print_config:
        port = args.port or default_port
        command = [
            sys.executable,
            "-u",
            "-m",
            f"mcp_servers.{module}",
            "--transport",
            "stdio",
        ]
        print_registration(
            registration_snippet(
                server.name,
                transport=args.transport,
                command=command,
                url=f"http://{args.host}:{port}{HTTP_PATH}",
                cwd=str(Path(__file__).resolve().parents[1]),
            )
        )
        return
    server.session_max_requests = args.session_max_requests
    server.drop_request = args.drop_request
    if args.transport == "stdio":
        server.stdio_serve()
        return
    port = args.port or default_port
    httpd = server.http_serve(args.host, port, token=args.token, sse=args.sse)
    print(
        f"[server] {server.name} at http://{args.host}:{port}{HTTP_PATH}",
        file=sys.stderr,
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
