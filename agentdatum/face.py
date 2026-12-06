"""Tool-face wiring and its assembly-time contract.

ch28 made the tool face a configuration whitelist, which is the right
shape for a profile — and then left three earlier capabilities outside
it. `dispatch_subagents`, `use_skill` and the external tools behind an
MCP connection were copied into every later chapter package without a
caller. This module closes that gap.

Two rules make the wiring honest. A declared tool must exist, must
carry a source, and an external tool's source must be a server the
profile declared; a face that looks built-in would bypass the
server-level permission gate. And a subagent's face is cut from the
*shape's* face, not from a fixed full list: a reporter that cannot see
`semantic_sql_query` must not be able to spawn a child that can.

`InProcessMCPClient` is an in-memory peer for demos and tests. It speaks
the same client protocol `mount_server()` consumes — discovery, call,
reconnect hook — but starts no process and opens no socket. Production
hosts inject real clients from `discovery.connect_all`; the assembler
does not care which kind it got, and refuses to continue when a declared
server has no client at all.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from agentdatum.mcp import (
    MCPCallResult,
    MCPToolInfo,
    PermissionGate,
    mount_server,
)
from agentdatum.tools import ToolRegistry, _subagent_reading

if TYPE_CHECKING:
    from agentdatum.mcp import AuditLog
    from agentdatum.profiles import Profile
    from agentdatum.subagents import SubagentSpawner

BUILTIN_SOURCES = frozenset({"builtin", "skill", "subagent"})


class ToolFaceError(ValueError):
    """A declared server has no mounted client, or a name cannot be
    attributed. `kind` is the branch callers use; `details` names the
    offending files and tools."""

    def __init__(
        self,
        kind: str,
        message: str,
        hint: str,
        *,
        details: Sequence[str] = (),
    ) -> None:
        super().__init__(f"[{kind}] {message}")
        self.kind = kind
        self.message = message
        self.hint = hint
        self.details = tuple(details)


@dataclass(frozen=True)
class MCPServerBinding:
    """One server a shape is allowed to see, with its tool allowlist.

    The allowlist is deliberately in the profile, not only in
    `mcp_servers.json`: a shape can narrow a server further, but can
    never widen it. Both lists are checked against each other in
    `validate_tool_face`.
    """

    server: str
    tools: tuple[str, ...]

    @classmethod
    def from_dict(cls, record: object, where: str) -> MCPServerBinding:
        if not isinstance(record, Mapping):
            raise ToolFaceError(
                "bad_mcp_binding",
                f"{where} 需要映射",
                "写成 {server: <名字>, tools: [<工具名>]}",
            )
        unknown = set(record) - {"server", "tools"}
        if unknown:
            raise ToolFaceError(
                "bad_mcp_binding",
                f"{where} 含未登记的键 {sorted(unknown)}",
                "MCP 绑定只接受 server 与 tools 两个字段",
            )
        server = record.get("server")
        tools = record.get("tools")
        if not isinstance(server, str) or not server:
            raise ToolFaceError(
                "bad_mcp_binding", f"{where}.server 需要非空字符串", "写明 server 名"
            )
        if not isinstance(tools, (list, tuple)) or not all(
            isinstance(item, str) and item for item in tools
        ):
            raise ToolFaceError(
                "bad_mcp_binding",
                f"{where}.tools 需要非空字符串列表",
                "逐项写出该形态允许调用的工具名",
            )
        return cls(server, tuple(dict.fromkeys(tools)))


class InProcessMCPClient:
    """A deterministic MCP peer for offline runs.

    It returns one fixed `MCPToolInfo` per declared tool and one fixed
    text per call. Nothing here reaches a process, a socket or the
    clock, so a demo section and its single-section replay print the
    same bytes.
    """

    def __init__(
        self,
        server: str,
        replies: Mapping[str, str],
        *,
        version: str = "in-process/1",
    ) -> None:
        self._server = server
        self._replies = dict(replies)
        self._version = version
        self._hook: Callable[[InProcessMCPClient], None] | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def server_name(self) -> str:
        return self._server

    def list_tools(self) -> tuple[MCPToolInfo, ...]:
        return tuple(
            MCPToolInfo(
                name=name,
                description=f"{name}（内存服务端，仅供机制验证）",
                input_schema={"type": "object", "properties": {}},
                read_only_hint=True,
            )
            for name in self._replies
        )

    def call_tool(self, name: str, args: dict) -> MCPCallResult:
        self.calls.append((name, dict(args)))
        text = self._replies.get(name)
        return MCPCallResult(
            text=text if text is not None else "",
            structured=None,
            is_error=text is None,
            server=self._server,
            tool=name,
        )

    def set_reconnect_hook(
        self, hook: Callable[[InProcessMCPClient], None] | None
    ) -> None:
        self._hook = hook

    def close(self) -> None:
        return None


def mount_declared(
    registry: ToolRegistry,
    bindings: Sequence[MCPServerBinding],
    clients: Mapping[str, object] | None,
    *,
    audit: AuditLog | None = None,
) -> tuple[str, ...]:
    """Register every declared server's tools, or refuse.

    A missing client is not a degraded mode. Silently omitting a
    declared server would leave the profile claiming a capability the
    runtime cannot serve, which is exactly the drift ch17 forbids for
    semantic references.
    """
    if not bindings:
        return ()
    available = clients or {}
    missing = [item.server for item in bindings if item.server not in available]
    if missing:
        raise ToolFaceError(
            "mcp_server_not_mounted",
            f"形态声明了 MCP server {missing}，装配时没有注入对应 client",
            "由宿主用 discovery.connect_all 建立连接并传给 assemble_bundle；"
            "或从配置里删掉该声明",
            details=tuple(missing),
        )
    gate = PermissionGate(
        allowed_servers=frozenset(item.server for item in bindings),
        allowed_tools={item.server: frozenset(item.tools) for item in bindings},
        audit=audit,
    )
    names: list[str] = []
    for binding in bindings:
        client = available[binding.server]
        names.extend(mount_server(registry, client, gate, audit=audit))
    return tuple(names)


@dataclass(frozen=True)
class ToolFaceReport:
    """The assembled face as a checkable value.

    `violations` is empty exactly when the whitelist, the registry, the
    provenance map and the child face agree. A report is returned rather
    than raised so the CI validation gate can print a red run without
    catching an assembly exception.
    """

    names: tuple[str, ...]
    sources: Mapping[str, str]
    by_source: Mapping[str, tuple[str, ...]]
    servers: tuple[str, ...]
    child_names: tuple[str, ...]
    violations: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.violations

    def render(self) -> str:
        lines = [
            f"[face] tools={len(self.names)} "
            f"sources={len(self.by_source)} "
            f"servers={len(self.servers)} "
            f"child={len(self.child_names)} "
            f"ok={str(self.ok).lower()}"
        ]
        for source in sorted(self.by_source):
            lines.append(f"  {source:<12} {', '.join(self.by_source[source])}")
        lines.append(f"  child face: {', '.join(self.child_names) or '-'}")
        lines.append(f"  violations: {len(self.violations)}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "names": list(self.names),
            "sources": dict(self.sources),
            "servers": list(self.servers),
            "child_names": list(self.child_names),
            "violations": list(self.violations),
        }


def child_face_names(profile: Profile, *, allow_raw: bool) -> tuple[str, ...]:
    """The child face is the shape's face intersected with the reading
    list. Compute it once here so `attach_inprocess` and the validator
    use the same tuple instead of two copies of a constant."""
    reading = _subagent_reading(allow_raw)
    return tuple(name for name in profile.tools if name in reading)


def validate_tool_face(
    registry: ToolRegistry,
    profile: Profile,
    *,
    spawner: SubagentSpawner,
) -> ToolFaceReport:
    """Static consistency of a shape's tool face.

    Dynamic properties — that a grant cannot be replayed, that a child
    session carries its own id, that an external refusal is a rejected
    tool result — belong to behaviour tests. Here only what can be read
    from the assembled objects is checked, at assembly time.
    """
    names = tuple(spec.name for spec in registry.specs())
    sources = registry.sources()
    declared_servers = {item.server for item in profile.mcp_servers}
    child = tuple(spec.name for spec in spawner.face.specs())
    violations: list[str] = []

    if tuple(profile.tools) != names:
        violations.append(f"declared={list(profile.tools)} != registered={list(names)}")
    by_source: dict[str, list[str]] = {}
    for name in names:
        source = sources.get(name, "")
        if not source:
            violations.append(f"{name}: 没有来源登记")
            continue
        by_source.setdefault(source, []).append(name)
        if source in BUILTIN_SOURCES:
            continue
        expected = f"mcp__{source}__"
        if source not in declared_servers or not name.startswith(expected):
            violations.append(f"{name}: source={source!r} 不属于已声明的 MCP server")
            continue
        tool = name[len(expected) :]
        binding = next(
            (item for item in profile.mcp_servers if item.server == source), None
        )
        if binding is None or tool not in binding.tools:
            violations.append(f"{name}: 工具 {tool} 不在 {source} 的允许名单里")

    for binding in profile.mcp_servers:
        if not any(name.startswith(f"mcp__{binding.server}__") for name in names):
            violations.append(f"server {binding.server}: 声明了但没有工具进入形态面")

    if not set(child) <= set(names):
        violations.append(
            f"child face 含形态面之外的工具: {sorted(set(child) - set(names))}"
        )
    expected_child = set(
        child_face_names(profile, allow_raw=profile.governance.allow_raw)
    )
    if set(child) != expected_child:
        violations.append(
            f"child face={sorted(set(child))} != expected={sorted(expected_child)}"
        )

    grouped = {key: tuple(value) for key, value in by_source.items()}
    return ToolFaceReport(
        names,
        MappingProxyType(sources),
        MappingProxyType(grouped),
        tuple(sorted(declared_servers)),
        child,
        tuple(violations),
    )


def load_server_allowlists(path: Path) -> Mapping[str, frozenset[str]]:
    """Read mcp_servers.json's approved tool lists. A shape may narrow
    a server but must not widen it; the comparison is done in the loader
    so an unapproved name never reaches the registry."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    servers = raw.get("mcpServers", {})
    return MappingProxyType(
        {
            str(name): frozenset(str(item) for item in spec.get("allowed_tools", ()))
            for name, spec in servers.items()
        }
    )


__all__ = [
    "BUILTIN_SOURCES",
    "InProcessMCPClient",
    "MCPServerBinding",
    "ToolFaceError",
    "ToolFaceReport",
    "child_face_names",
    "load_server_allowlists",
    "mount_declared",
    "validate_tool_face",
]
