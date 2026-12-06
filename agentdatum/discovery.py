"""Which servers exist, where they live, and whether we may connect to them.

MCP starts at `initialize`. It assumes the address, the credential, and
the decision to connect are already in hand; none of those is a protocol
method. `tools/list` discovers tools on a channel that is already open,
not the servers themselves. In a deployment the missing knowledge comes
from a registration file that an operator or a provisioning system writes.

Two gates sit at different times. Connection approval here decides whether
a channel is opened at all; `PermissionGate` decides whether a tool on an
opened channel may be invoked. Approving a connection grants no tool.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from agentdatum.mcp import (
    AuditLog,
    MCPClient,
    PermissionGate,
    StdioTransport,
    StreamableHttpTransport,
    Transport,
)

CONFIG_KEY = "mcpServers"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_FIELDS = frozenset(
    {
        "transport",
        "approval",
        "allowed_tools",
        "command",
        "args",
        "cwd",
        "url",
        "token",
        "sse",
    }
)
_TRANSPORTS = frozenset({"stdio", "http"})
_APPROVALS = frozenset({"approved", "pending", "rejected"})


class ConfigError(ValueError):
    """A registration entry that cannot be acted on without guessing."""


@dataclass(frozen=True)
class ServerConfig:
    name: str
    transport: str
    approval: str
    allowed_tools: tuple[str, ...]
    command: tuple[str, ...] = ()
    cwd: str | None = None
    url: str | None = None
    token: str | None = None
    sse: bool = False


@dataclass(frozen=True)
class ConnectionState:
    server: str
    transport: str
    state: str
    detail: str


@dataclass
class Connections:
    clients: dict[str, MCPClient]
    transports: dict[str, Transport]
    states: tuple[ConnectionState, ...]

    def close(self) -> None:
        for client in self.clients.values():
            client.close()


def expand(value: str, *, env: Mapping[str, str] | None = None) -> str:
    """Resolve ${VAR} and ${VAR:-default} while the file is being read.

    A missing credential must fail before any process is spawned, not on
    the first tools/call where it would look like a network problem.
    """
    scope = os.environ if env is None else env

    def one(match: re.Match[str]) -> str:
        key, default = match.group(1), match.group(2)
        if key in scope:
            return scope[key]
        if default is not None:
            return default
        raise ConfigError(f"environment variable {key!r} is not set")

    return _VAR_RE.sub(one, value)


def load_config(
    path: Path, *, env: Mapping[str, str] | None = None
) -> dict[str, ServerConfig]:
    """Read the registration file into checked, fully expanded entries."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) != {CONFIG_KEY}:
        raise ConfigError(f"{path.name} must contain only {CONFIG_KEY!r}")
    entries = raw[CONFIG_KEY]
    if not isinstance(entries, dict) or not entries:
        raise ConfigError(f"{CONFIG_KEY} must be a non-empty object")
    return {name: _parse(name, entry, env=env) for name, entry in entries.items()}


def _parse(name: str, entry: object, *, env: Mapping[str, str] | None) -> ServerConfig:
    if not _NAME_RE.fullmatch(name):
        raise ConfigError(f"server name {name!r} must match [a-z0-9_-]+")
    if not isinstance(entry, dict):
        raise ConfigError(f"{name}: entry must be an object")
    unknown = set(entry) - _FIELDS
    if unknown:
        raise ConfigError(f"{name}: unknown fields {sorted(unknown)}")
    transport = entry.get("transport", "stdio")
    if transport not in _TRANSPORTS:
        raise ConfigError(f"{name}: transport must be one of {sorted(_TRANSPORTS)}")
    approval = entry.get("approval", "pending")
    if approval not in _APPROVALS:
        raise ConfigError(f"{name}: approval must be one of {sorted(_APPROVALS)}")
    tools = entry.get("allowed_tools", [])
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ConfigError(f"{name}: allowed_tools must be a list of strings")
    sse = entry.get("sse", False)
    if not isinstance(sse, bool):
        raise ConfigError(f"{name}: sse must be a boolean")
    base = {
        "name": name,
        "transport": transport,
        "approval": approval,
        "allowed_tools": tuple(tools),
        "sse": sse,
    }
    if transport == "stdio":
        return ServerConfig(**base, **_stdio_fields(name, entry, env=env))
    return ServerConfig(**base, **_http_fields(name, entry, env=env))


def _stdio_fields(name: str, entry: dict, *, env: Mapping[str, str] | None) -> dict:
    if "url" in entry or "token" in entry:
        raise ConfigError(f"{name}: a stdio entry cannot carry url or token")
    command, args = entry.get("command"), entry.get("args", [])
    if not isinstance(command, str) or not command:
        raise ConfigError(f"{name}: stdio needs a non-empty command")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ConfigError(f"{name}: args must be a list of strings")
    cwd = entry.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise ConfigError(f"{name}: cwd must be a string")
    return {
        "command": tuple(expand(s, env=env) for s in [command, *args]),
        "cwd": expand(cwd, env=env) if cwd is not None else None,
    }


def _http_fields(name: str, entry: dict, *, env: Mapping[str, str] | None) -> dict:
    forbidden = {"command", "args", "cwd"} & set(entry)
    if forbidden:
        raise ConfigError(f"{name}: an http entry cannot carry {sorted(forbidden)}")
    url = entry.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise ConfigError(f"{name}: http needs an http(s) url")
    token = entry.get("token")
    if token is not None and not isinstance(token, str):
        raise ConfigError(f"{name}: token must be a string")
    return {
        "url": expand(url, env=env),
        "token": expand(token, env=env) if token is not None else None,
    }


def build_transport(spec: ServerConfig) -> Transport:
    """The only place that knows which constructor matches which entry."""
    if spec.transport == "stdio":
        return StdioTransport(
            list(spec.command), cwd=Path(spec.cwd) if spec.cwd else None
        )
    if spec.url is None:
        raise ConfigError(f"{spec.name}: http entry has no url")
    return StreamableHttpTransport(spec.url, token=spec.token, sse=spec.sse)


def connect_all(
    configs: Mapping[str, ServerConfig],
    *,
    client_factory: Callable[[Transport], MCPClient] | None = None,
    transport_factory: Callable[[ServerConfig], Transport] | None = None,
) -> Connections:
    """Approve, enumerate, then open one channel per approved server.

    An unapproved entry never reaches `build_transport`: no child process
    is spawned and no packet leaves the host. A failed server is recorded
    and the rest still get their turn; one bad address must not take down
    the whole registration.
    """
    make_client = client_factory or MCPClient
    make_transport = transport_factory or build_transport
    clients: dict[str, MCPClient] = {}
    transports: dict[str, Transport] = {}
    states: list[ConnectionState] = []
    for name, spec in configs.items():
        if spec.approval != "approved":
            states.append(
                ConnectionState(
                    name, spec.transport, spec.approval, "channel not opened"
                )
            )
            continue
        transport: Transport | None = None
        client: MCPClient | None = None
        try:
            transport = make_transport(spec)
            client = make_client(transport)
            client.connect()
            transports[name] = transport
            clients[name] = client
            states.append(
                ConnectionState(name, spec.transport, "connected", client.server_name)
            )
        except Exception as exc:
            # Only the exception class reaches the ledger: a URL or an
            # auth header in a message would leak into logs and audits.
            if client is not None:
                client.close()
            elif transport is not None:
                transport.close()
            states.append(
                ConnectionState(name, spec.transport, "failed", type(exc).__name__)
            )
    return Connections(clients, transports, tuple(states))


def gate_for(configs: Mapping[str, ServerConfig], audit: AuditLog) -> PermissionGate:
    """Call-level grants come from the same file as the registration.

    A server that was not approved for connection cannot accumulate tool
    grants; keeping both decisions in one entry makes that invariant
    visible instead of relying on a reviewer to notice it.
    """
    approved = {n: c for n, c in configs.items() if c.approval == "approved"}
    return PermissionGate(
        allowed_servers=frozenset(approved),
        allowed_tools={n: frozenset(c.allowed_tools) for n, c in approved.items()},
        audit=audit,
    )
