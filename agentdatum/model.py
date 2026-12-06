"""Model adapters for the agent loop: scripted multi-turn replay, a live
Anthropic Messages adapter with tool-use wire conversion, and a recorder
that turns one live run into a replayable transcript."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import httpx

from agentdatum.messages import Message, ToolSpec


@dataclass(frozen=True)
class ToolUse:
    """One tool request inside a model reply."""

    id: str
    name: str
    args: dict


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class Reply:
    """One model turn: text, optional tool requests, optional token counts.

    sql is only set when replaying single-turn records that carry it
    (ch01-style); agent turns leave it None and the SQL is extracted from
    the final text instead.
    """

    text: str
    sql: str | None = None
    tool_uses: tuple[ToolUse, ...] = ()
    usage: Usage | None = None
    stop_reason: str | None = None


class AgentModel(Protocol):
    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply: ...


def extract_sql(text: str) -> str | None:
    """The last fenced block starting with SELECT/WITH is the answer.

    Models often show exploratory SQL before the final one; the last block
    is what to execute. Prose without any SQL block returns None.
    """
    best = None
    for _lang, body in re.findall(r"```(\w*)\n(.*?)```", text or "", flags=re.DOTALL):
        head = body.lstrip()[:6].lower()
        if head.startswith(("select", "with")):
            best = body.strip()
    return best


class ScriptedModel:
    """Replay per-qid turn sequences in order. A miss raises — no fallback."""

    def __init__(self, transcript: Path) -> None:
        self._turns: dict[str, list[Reply]] = {}
        self.meta: dict = {}
        for line in transcript.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            kind = rec.get("type")
            if kind == "meta":
                self.meta = rec
            elif kind == "turn":
                uses = tuple(
                    ToolUse(id=u["id"], name=u["name"], args=u.get("args", {}))
                    for u in rec.get("tool_uses", [])
                )
                self._turns.setdefault(rec["qid"], []).append(
                    Reply(text=rec.get("text", ""), tool_uses=uses)
                )
            elif kind == "reply":
                # Single-turn records replay as one turn with no tool
                # calls, so simple baselines reuse this class unchanged.
                self._turns.setdefault(rec["qid"], []).append(
                    Reply(text=rec["text"], sql=rec.get("sql"))
                )
            else:
                raise ValueError(f"unknown transcript record type: {kind!r}")
        self._cursor: dict[str, int] = {}

    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        if qid is None or qid not in self._turns:
            raise KeyError(f"no scripted turn for qid={qid!r}")
        seq = self._turns[qid]
        i = self._cursor.get(qid, 0)
        if i >= len(seq):
            raise KeyError(f"script for qid={qid!r} exhausted at turn {i}")
        self._cursor[qid] = i + 1
        return seq[i]

    def seek(self, qid: str, consumed: int) -> None:
        """Position the cursor as if `consumed` turns were already served.

        A real model reads the recovered history and continues from where
        it ends; a scripted model's history is its cursor, so a resumed
        run rewinds nothing — it seeks to the turns the log already
        accounts for.
        """
        self._cursor[qid] = consumed


class ResumableScriptedModel(ScriptedModel):
    """A scripted adapter that survives the service boundary.

    A service assembles a fresh agent per request, so a session resumed
    by a different request — an approval, a follow-up — meets a fresh
    adapter whose cursor starts at zero and would replay turn one into
    a session that already used it. A real model has no cursor: it reads
    the recovered history and continues. This subclass gives the script
    the same reflex: before serving, it seeks to the number of assistant
    turns already in the history, because that count is exactly how many
    scripted turns the log already accounts for.
    """

    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        if qid is not None and qid in self._turns:
            # One scripted turn produced either an assistant text or a
            # tool_call entry — never both, so counting the two kinds
            # counts the turns the log already holds.
            consumed = sum(m.kind in ("assistant", "tool_call") for m in messages)
            self.seek(qid, consumed)
        return super().ask_turn(messages, tools, qid=qid, max_tokens=max_tokens)


LOCAL_CONFIG = Path(__file__).resolve().parent.parent / "model.local.json"


def load_local_config(path: Path | None = None) -> dict:
    """Optional local config (gitignored); missing file is empty.

    Local config wins over the environment so a machine can carry its own
    gateway without exporting anything; explicit constructor args still
    win over both.
    """
    cfg_path = path or LOCAL_CONFIG
    profile = None if path is not None else os.environ.get("AGENTDATUM_MODEL_PROFILE")
    if profile:
        # AGENTDATUM_MODEL_PROFILE=deepseek reads model.deepseek.local.json;
        # unset keeps the default model.local.json.
        cfg_path = cfg_path.with_name(f"model.{profile}.local.json")
        if not cfg_path.exists():
            raise RuntimeError(
                f"AGENTDATUM_MODEL_PROFILE={profile!r} but {cfg_path.name} is missing"
            )
    if not cfg_path.exists():
        return {}
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def _normalize_base(base: str) -> str:
    # Gateways advertise bases both with and without the /v1 suffix; the
    # request always appends /v1/messages, so strip a trailing /v1.
    stripped = base.rstrip("/")
    if stripped.endswith("/v1"):
        stripped = stripped[: -len("/v1")]
    return stripped


def _first(*candidates: str | None) -> str | None:
    for candidate in candidates:
        if candidate:
            return candidate
    return None


def to_wire(messages: list[Message]) -> tuple[str | None, list[dict]]:
    """Convert the internal message list into Anthropic Messages wire.

    Adjacent assistant text and tool_call entries merge into one wire
    message; tool_result entries merge into one user message of
    tool_result blocks — exactly the shapes the protocol prescribes.
    """
    system = None
    wire: list[dict] = []
    for m in messages:
        match m.kind:
            case "system":
                system = m.text
            case "user":
                wire.append({"role": "user", "content": m.text})
            case "assistant":
                if not wire or wire[-1]["role"] != "assistant":
                    wire.append({"role": "assistant", "content": []})
                wire[-1]["content"].append({"type": "text", "text": m.text or ""})
            case "tool_call":
                if not wire or wire[-1]["role"] != "assistant":
                    wire.append({"role": "assistant", "content": []})
                wire[-1]["content"].append(
                    {
                        "type": "tool_use",
                        "id": m.tool_call.id,
                        "name": m.tool_call.name,
                        "input": m.tool_call.args,
                    }
                )
            case "tool_result":
                last_user_is_block = (
                    wire
                    and wire[-1]["role"] == "user"
                    and isinstance(wire[-1]["content"], list)
                )
                if not last_user_is_block:
                    wire.append({"role": "user", "content": []})
                wire[-1]["content"].append(
                    {
                        "type": "tool_result",
                        "tool_use_id": m.tool_result.id,
                        "content": m.tool_result.output,
                    }
                )
    return system, wire


def tools_wire(tools: list[ToolSpec]) -> list[dict]:
    # The contract's runtime half (timeout_s) stays home: the model
    # gets the interface it must speak, not the ceilings that police it.
    return [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": t.input_schema,
        }
        for t in tools
    ]


class AnthropicAgentModel:
    """Agent adapter over the Anthropic Messages endpoint, plain httpx.

    Resolution order for credentials: explicit argument, then the local
    config file, then the environment. The token credential (Bearer,
    spoken by compatible relays) wins over the API key (x-api-key,
    official API). Some relays filter by client identity, so the
    User-Agent is configurable too.
    """

    VERSION = "2023-06-01"
    DEFAULT_UA = "claude-cli/2.0.55 (external, cli)"

    def __init__(
        self,
        model: str,
        *,
        max_tokens: int = 1024,
        base_url: str | None = None,
        api_key: str | None = None,
        auth_token: str | None = None,
        user_agent: str | None = None,
        timeout: float = 90.0,
        config: dict | None = None,
    ) -> None:
        self._model = model
        self._max_tokens = max_tokens
        cfg = config if config is not None else load_local_config()
        base = _first(
            base_url,
            cfg.get("base_url"),
            os.environ.get("ANTHROPIC_BASE_URL"),
            "https://api.anthropic.com",
        )
        self._base = _normalize_base(str(base))
        token = _first(
            auth_token, cfg.get("auth_token"), os.environ.get("ANTHROPIC_AUTH_TOKEN")
        )
        key = _first(api_key, cfg.get("api_key"), os.environ.get("ANTHROPIC_API_KEY"))
        if not token and not key:
            raise RuntimeError(
                "set ANTHROPIC_AUTH_TOKEN or ANTHROPIC_API_KEY,"
                " or pass auth_token/api_key explicitly"
            )
        headers = {"anthropic-version": self.VERSION}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        else:
            headers["x-api-key"] = str(key)
        ua = _first(user_agent, cfg.get("user_agent"), self.DEFAULT_UA)
        headers["User-Agent"] = str(ua)
        self._client = httpx.Client(timeout=timeout, headers=headers)
        # Thinking-mode endpoints (observed on two gateways with 400s)
        # require continued conversations to echo the assistant's original
        # content blocks back — thinking blocks included, in order. We
        # cache each reply's raw blocks keyed by its first tool_use id and
        # restore them wholesale when that turn is sent again.
        self._turns_by_call: dict[str, list[dict]] = {}

    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        system, wire = to_wire(messages)
        self._apply_cached_turns(wire)
        body: dict = {
            "model": self._model,
            "max_tokens": max_tokens or self._max_tokens,
            "messages": wire,
        }
        if system:
            body["system"] = system
        if tools:
            body["tools"] = tools_wire(tools)
        resp = self._client.post(f"{self._base}/v1/messages", json=body)
        resp.raise_for_status()
        data = resp.json()
        text = "".join(
            block.get("text", "")
            for block in data.get("content", [])
            if block.get("type") == "text"
        )
        uses = tuple(
            ToolUse(id=block["id"], name=block["name"], args=block.get("input", {}))
            for block in data.get("content", [])
            if block.get("type") == "tool_use"
        )
        if uses:
            self._turns_by_call[uses[0].id] = data["content"]
        raw = data.get("usage", {})
        usage = Usage(
            input_tokens=raw.get("input_tokens", 0) or 0,
            output_tokens=raw.get("output_tokens", 0) or 0,
        )
        return Reply(
            text=text,
            tool_uses=uses,
            usage=usage,
            stop_reason=data.get("stop_reason"),
        )

    def _apply_cached_turns(self, wire: list[dict]) -> None:
        for message in wire:
            if message.get("role") != "assistant" or not isinstance(
                message.get("content"), list
            ):
                continue
            for block in message["content"]:
                if (
                    block.get("type") == "tool_use"
                    and block.get("id") in self._turns_by_call
                ):
                    message["content"] = self._turns_by_call[block["id"]]
                    break

    def close(self) -> None:
        self._client.close()

    @property
    def endpoint(self) -> str:
        return f"{self._base}/v1/messages"


class RecordingModel:
    """Wrap an AgentModel and append each turn as a replayable record."""

    def __init__(self, inner: AgentModel, path: Path, meta: dict) -> None:
        self._inner = inner
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("a", encoding="utf-8")
        header = {"type": "meta", "recorded_at": datetime.now(UTC).isoformat()}
        header.update(meta)
        self._fh.write(json.dumps(header, ensure_ascii=False) + "\n")
        self._fh.flush()

    def ask_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        qid: str | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        reply = self._inner.ask_turn(messages, tools, qid=qid, max_tokens=max_tokens)
        rec: dict = {
            "type": "turn",
            "qid": qid,
            "text": reply.text,
            "tool_uses": [
                {"id": u.id, "name": u.name, "args": u.args} for u in reply.tool_uses
            ],
        }
        if reply.usage is not None:
            rec["usage"] = {
                "input_tokens": reply.usage.input_tokens,
                "output_tokens": reply.usage.output_tokens,
            }
        self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._fh.flush()
        return reply

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> RecordingModel:
        return self

    def __exit__(self, *_) -> None:
        self.close()
