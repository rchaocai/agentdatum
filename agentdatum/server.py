"""The service form: the same agent behind an HTTP boundary.

Everything on this side of the wire is a boundary problem, not an agent
problem. The loop, the compiler, the two execution lanes, the approval
gate and the trace derivation are imported unchanged; what deployment
adds is the state and trust model around them — who is asking (a
verified token, not a request body field), what state two concurrent
requests may share (a session log each, a lock when they name the same
session), what a client retry means (a recorded answer, not a second
execution), and what a browser may see (the four mechanism views and
the streaming frames, never a credential).

The wire protocol is three shapes. `POST /ask` and
`POST /sessions/{id}/approve` answer with a `text/event-stream` of
typed frames — one `begin`, any number of `event` (each a new line in
the session's JSONL log), one `result`. `GET /sessions/{id}/events`
replays a finished or in-flight session the same way, so the browser's
live pane and an auditor's after-the-fact read consume one format. The
frame shapes are deliberately small — a typed dictionary with `type`
first, the way a headless CLI streams its own transcript — because a
protocol only a browser can parse is a protocol no operator can curl.

Streaming does not touch the kernel. The agent runs synchronously in a
worker thread and appends each event to its JSONL file — the discipline
every chapter since ch05 has kept. The SSE generator tails that file:
what the browser sees is not a second stream the loop maintains, it is
the durable log read as it grows.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from agentdatum.agent import AgentRun
from agentdatum.budget import CONTEXT_PRESETS, DEFAULT_CONTEXT, budget_for_context
from agentdatum.db import connect_for_contract
from agentdatum.governance import (
    GovernancePolicy,
    PrincipalBinding,
    derive_approvals,
    last_ticket,
)
from agentdatum.model import AgentModel, load_local_config
from agentdatum.planning import ModelPlanner, ModelRouter
from agentdatum.profiles import (
    Assembly,
    ProfileError,
    assemble_bundle,
    load_profiles,
)
from agentdatum.router import CostRouter, ModelTiers, RouteDecision
from agentdatum.semantic.model import assemble_manifest
from agentdatum.session import SessionStore
from agentdatum.state import (
    CONFLICT,
    REPLAY,
    IdempotencyStore,
    StateBackend,
    StateError,
    build_backend,
    request_fingerprint,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MANIFEST = ROOT / "fixtures" / "semantic" / "ch24.manifest.yaml"
DEFAULT_PROFILES = ROOT / "fixtures" / "semantic" / "ch29.profiles.yaml"
DEFAULT_GOVERNANCE = ROOT / "fixtures" / "semantic" / "ch26.governance.yaml"

# The console is a separate origin. These are the development origins
# the Vite dev server answers on; production adds its own deployment
# origin to this list. An origin list, not a wildcard, is the point:
# a browser-credentialed API behind `*` is a policy hole no later fix
# can scope retroactively.
DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)

# One frame carries at most this many characters of any single string in
# an event payload. The log keeps the full text; the wire states the cap
# inside the marker, so a reader never mistakes a truncated value for
# the whole one.
FRAME_TEXT_CAP = 2_000


# ---------------------------------------------------------------------------
# Identity: what a request is allowed to claim
# ---------------------------------------------------------------------------


class AuthError(Exception):
    """The presented credential does not open the door.

    `kind` separates the refusals an operator reacts to differently: a
    malformed token is a client bug, a wrong audience is a deployment
    mismatch, an expired token is neither."""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.hint = hint


@dataclass(frozen=True)
class Principal:
    """The verified caller. `actor` names a person for the audit log;
    `subject` is the policy principal the contract's rules match on.
    Both come from the credential — a request body that could set
    either would reopen the chain this chapter exists to close."""

    actor: str
    subject: str
    channel: str


class APIKeyVerifier:
    """Static keys for local development only.

    A key declares its own actor and subject: a key is a named persona,
    which is what makes a demo reproducible. Production refuses these
    outright — a shared static string has no expiry, no rotation and no
    issuer, and a service that quietly accepts one in production has
    two front doors."""

    def __init__(self, keys: Mapping[str, tuple[str, str]]) -> None:
        self._keys = dict(keys)

    def verify(self, presented: str) -> Principal:
        for key, (actor, subject) in self._keys.items():
            if hmac.compare_digest(key, presented):
                return Principal(actor, subject, "api_key")
        raise AuthError(
            "unknown_key",
            "未登记的 API key",
            "key 在服务的启动配置里登记；生产部署使用 OIDC（Bearer JWT）",
        )


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(segment + padding)
    except (ValueError, binascii.Error) as exc:
        raise AuthError("malformed_token", "token 段不是合法 base64url") from exc


class OIDCVerifier:
    """RS256 access tokens, checked against every claim that matters.

    The checks are the protocol: signature against a JWKS key selected
    by `kid`, then issuer, audience, `exp` and `nbf`, each with a
    bounded clock skew. Anything skipped here is a door opened: a token
    from the right issuer for the wrong audience is not this service's
    caller, and a token accepted forty minutes late is a replay window.

    The JWKS is fetched once and cached with a TTL; an unknown `kid`
    triggers exactly one refresh, because key rotation is the normal
    reason a signing key is missing, and a verifier that never re-reads
    the JWKS strands every user during rotation.
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        *,
        client: httpx.Client | None = None,
        leeway_s: float = 60.0,
        jwks_ttl_s: float = 3600.0,
    ) -> None:
        self._issuer = issuer.rstrip("/")
        self._audience = audience
        self._leeway = leeway_s
        self._jwks_ttl = jwks_ttl_s
        self._client = client or httpx.Client(timeout=10.0)
        self._jwks: dict[str, dict[str, Any]] | None = None
        self._jwks_loaded_at = 0.0
        self._lock = threading.Lock()

    def _discovery(self) -> dict[str, Any]:
        url = f"{self._issuer}/.well-known/openid-configuration"
        response = self._client.get(url)
        response.raise_for_status()
        document = response.json()
        if not isinstance(document, dict) or "jwks_uri" not in document:
            raise AuthError(
                "bad_discovery", f"{url} 不是一份发现文档", "核对 issuer 配置"
            )
        return document

    def _jwks_keys(self, *, refresh: bool) -> dict[str, dict[str, Any]]:
        with self._lock:
            fresh = self._jwks is not None and (
                time.monotonic() - self._jwks_loaded_at < self._jwks_ttl
            )
            if refresh or not fresh:
                document = self._discovery()
                response = self._client.get(str(document["jwks_uri"]))
                response.raise_for_status()
                document = response.json()
                keys: dict[str, dict[str, Any]] = {}
                for entry in document.get("keys", ()):
                    if entry.get("kty") == "RSA" and "n" in entry and "e" in entry:
                        keys[str(entry.get("kid", ""))] = entry
                self._jwks = keys
                self._jwks_loaded_at = time.monotonic()
        return dict(self._jwks)

    def _verify_signature(
        self, signing_input: bytes, signature: bytes, jwk: dict[str, Any]
    ) -> None:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        n = int.from_bytes(_b64url_decode(str(jwk["n"])), "big")
        e = int.from_bytes(_b64url_decode(str(jwk["e"])), "big")
        public = rsa.RSAPublicNumbers(e, n).public_key()
        try:
            public.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise AuthError("bad_signature", "token 签名与 JWKS 公钥不匹配") from exc

    def verify(self, token: str) -> Principal:
        header_segment, payload_segment, signature_segment = self._split(token)
        header = json.loads(_b64url_decode(header_segment))
        payload = json.loads(_b64url_decode(payload_segment))
        if header.get("alg") != "RS256":
            raise AuthError(
                "bad_algorithm",
                f"仅接受 RS256，收到 {header.get('alg')!r}",
                "IdP 为本服务签发的 access token 必须是 RS256",
            )
        kid = str(header.get("kid", ""))
        jwk = self._jwks_keys(refresh=False).get(kid)
        if jwk is None:
            jwk = self._jwks_keys(refresh=True).get(kid)
        if jwk is None:
            raise AuthError(
                "unknown_kid",
                f"JWKS 里没有 kid={kid!r} 的签名密钥",
                "密钥刚轮换则重试一次；持续出现则核对 IdP 与服务的 issuer 配置",
            )
        self._verify_signature(
            f"{header_segment}.{payload_segment}".encode("ascii"),
            _b64url_decode(signature_segment),
            jwk,
        )
        now = time.time()
        if str(payload.get("iss", "")).rstrip("/") != self._issuer:
            raise AuthError(
                "bad_issuer",
                f"issuer 不符：{payload.get('iss')!r}",
                "token 来自另一个 IdP 或另一个租户",
            )
        audiences = payload.get("aud")
        audiences = [audiences] if isinstance(audiences, str) else list(audiences or [])
        if self._audience not in audiences:
            raise AuthError(
                "bad_audience",
                f"audience 不含本服务（{self._audience}）",
                "为该受众签发的 token 不能打开另一扇门",
            )
        if float(payload.get("exp", 0)) <= now - self._leeway:
            raise AuthError("expired", "token 已过期", "重新获取 access token")
        nbf = payload.get("nbf")
        if nbf is not None and float(nbf) > now + self._leeway:
            raise AuthError(
                "not_yet_valid", "token 尚未生效（nbf 在未来）", "检查双方时钟偏移"
            )
        subject = payload.get("agentdatum_subject")
        if not isinstance(subject, str) or not subject:
            raise AuthError(
                "no_subject_claim",
                "token 缺少 agentdatum_subject 声明",
                "该声明承载契约策略的主体名；没有它的 token 无法落到任何策略面",
            )
        return Principal(str(payload.get("sub", "")), subject, "oidc")

    @staticmethod
    def _split(token: str) -> tuple[str, str, str]:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("malformed_token", "token 不是三段 JWS 紧凑序列化")
        return parts[0], parts[1], parts[2]


class RateLimiter:
    """A token bucket per actor. In-process by design: it bounds one
    service instance's exposure to one caller. A cluster-wide budget is
    a deployment decision and belongs behind the same state backend as
    the idempotency records, not hidden inside the limiter."""

    def __init__(self, *, burst: int, refill_per_s: float) -> None:
        self._burst = burst
        self._refill = refill_per_s
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, actor: str) -> tuple[bool, float]:
        """Spend one token; report the wait when the bucket is empty."""
        with self._lock:
            now = time.monotonic()
            tokens, at = self._buckets.get(actor, (float(self._burst), now))
            tokens = min(float(self._burst), tokens + (now - at) * self._refill)
            if tokens >= 1.0:
                self._buckets[actor] = (tokens - 1.0, now)
                return True, 0.0
            self._buckets[actor] = (tokens, now)
            # A bucket that never refills has no wait to report; the
            # header says "come back later", and an hour is that.
            if self._refill <= 0.0:
                return False, 3600.0
            return False, (1.0 - tokens) / self._refill


# ---------------------------------------------------------------------------
# The rig: what a process shares, and what it deliberately does not
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerConfig:
    auth_mode: Literal["dev", "oidc"] = "dev"
    api_keys: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_client: httpx.Client | None = None
    leeway_s: float = 60.0
    manifest_path: Path = DEFAULT_MANIFEST
    profiles_path: Path = DEFAULT_PROFILES
    # None disables the governance face entirely (no approval gate, no
    # refusal rules, no redaction exits) — a deployment-side switch for
    # trying the service, not a per-request escape hatch.
    governance_path: Path | None = DEFAULT_GOVERNANCE
    # False disables only the answer-boundary number check. Result sheets
    # are still recorded and returned as tables; the model simply is not
    # forced to restate an answer over a false-positive slot mismatch.
    grounding: bool = True
    # True attaches a model router and planner so a multi-step question
    # runs as a plan. Off by default in tests so scripted fixtures keep
    # their single-turn trajectory; config_from_env turns it on for the
    # deployed service.
    plan: bool = False
    sessions_root: Path = ROOT / "var" / "server" / "sessions"
    state_root: Path = ROOT / "var" / "server" / "state"
    # `file:<path>` or `redis:<url>`. None derives the file backend from
    # state_root, so single-host deployments need no extra configuration.
    state_spec: str | None = None
    rate_burst: int = 20
    rate_refill_per_s: float = 1.0
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    mcp: Literal["none", "inprocess", "discovery"] = "none"
    tiers: ModelTiers | None = None


class Rig:
    """Per-process shared context: parsed config and parsed policy.

    Deliberately absent from here: a connection, an agent, a ledger.
    Each request assembles its own — one DuckDB connection is not safe
    across concurrent answers, and a shared model adapter would splice
    unrelated sessions' cursors or pool waits together. The only state
    two requests share is the filesystem: session logs, the state
    backend, and the fixtures every chapter already trusts."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.profiles = load_profiles(config.profiles_path)
        self.governance = (
            GovernancePolicy.from_file(config.governance_path)
            if config.governance_path is not None
            else None
        )
        self.manifest = assemble_manifest(
            config.manifest_path, connect_for_contract(config.manifest_path)
        )
        self.router = CostRouter()
        self.tiers = config.tiers or self._default_tiers()
        self.sessions = SessionStore(config.sessions_root)
        self.backend: StateBackend = build_backend(
            config.state_spec or f"file:{config.state_root}", config.state_root
        )
        self.idempotency = IdempotencyStore(self.backend)
        self.api_keys = APIKeyVerifier(dict(config.api_keys))
        self.oidc = (
            OIDCVerifier(
                config.oidc_issuer,
                config.oidc_audience,
                client=config.oidc_client,
                leeway_s=config.leeway_s,
            )
            if config.auth_mode == "oidc"
            else None
        )
        self.limiter = RateLimiter(
            burst=config.rate_burst, refill_per_s=config.rate_refill_per_s
        )
        self.known_subjects = self._known_subjects()
        self._index_lock = threading.Lock()

    def _known_subjects(self) -> frozenset[str]:
        """Subject names the contract and the profiles actually name.

        A token claiming a subject nobody declared would match only the
        `*` rules — which read as fewer restrictions, not more. The
        honest refusal is at the door, not a silent fallback into the
        widest rule set."""
        names = {profile.governance.subject for profile in self.profiles.values()}
        for rule in self.manifest.policies:
            name = getattr(rule, "subject", None)
            if isinstance(name, str) and name != "*":
                names.add(name)
        return frozenset(names)

    @staticmethod
    def _default_tiers() -> ModelTiers:
        cfg = load_local_config()
        strong_name = str(cfg.get("model") or "glm-5.3")
        weak_name = str(cfg.get("weak_model") or strong_name)

        def build(name: str) -> Any:
            def factory() -> AgentModel:
                from agentdatum.budget import configured_turn_output_cap
                from agentdatum.model import AnthropicAgentModel

                return AnthropicAgentModel(
                    name, max_tokens=configured_turn_output_cap(cfg), config=cfg
                )

            return factory

        return ModelTiers(
            build(weak_name),
            build(strong_name),
            {"weak": weak_name, "strong": strong_name},
        )

    def check_subject(self, principal: Principal) -> None:
        if principal.subject not in self.known_subjects:
            raise HTTPException(
                status_code=403,
                detail={
                    "kind": "unknown_subject",
                    "message": f"主体 {principal.subject!r} 未在契约或形态里声明",
                    "hint": "agentdatum_subject 声明必须是策略主体名；"
                    f"已登记：{sorted(self.known_subjects)}",
                },
            )

    def verify_principal(self, request: Request) -> Principal:
        header = request.headers.get("authorization", "")
        if self.oidc is not None and header.lower().startswith("bearer "):
            return self.oidc.verify(header[7:].strip())
        key = request.headers.get("x-api-key", "")
        if not key and header.lower().startswith("bearer "):
            key = header[7:].strip()
        if key:
            if self.oidc is not None:
                raise AuthError(
                    "dev_key_in_prod",
                    "生产模式不接受静态 API key",
                    "API key 只在 dev 模式可用；生产使用 OIDC Bearer token",
                )
            return self.api_keys.verify(key)
        raise AuthError(
            "no_credentials",
            "请求缺少凭据",
            "开发模式带 X-API-Key；生产模式带 Bearer token",
        )

    def mcp_clients(self) -> Mapping[str, object] | None:
        if self.config.mcp == "inprocess":
            from agentdatum.face import InProcessMCPClient

            return {
                "southwind": InProcessMCPClient(
                    "southwind",
                    {"get_schema": "orders: order_id, cust_id, amt, amt_yuan, sts"},
                )
            }
        if self.config.mcp == "discovery":
            from agentdatum.discovery import connect_all

            return dict(connect_all())
        return None

    def record_run_index(
        self, session_id: str, *, profile: str, tier: str, actor: str
    ) -> None:
        """Server-side routing metadata, deliberately outside the event
        log: which profile and tier served a session. The approve path
        needs it to rebuild the same assembly, and it is not a session
        fact — the contract's schema should not grow a field every time
        the transport changes shape."""
        line = json.dumps(
            {
                "session_id": session_id,
                "profile": profile,
                "tier": tier,
                "actor": actor,
                "at": time.time(),
            },
            ensure_ascii=False,
        )
        with self._index_lock:
            path = self.config.sessions_root / "_runs_index.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def run_index(self, session_id: str) -> dict[str, Any] | None:
        path = self.config.sessions_root / "_runs_index.jsonl"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            record = json.loads(line)
            if record.get("session_id") == session_id:
                return record
        return None

    def assemble(
        self,
        profile_name: str,
        model: AgentModel,
        principal: Principal,
    ) -> Assembly:
        profile = self.profiles.get(profile_name)
        if profile is None:
            raise HTTPException(
                status_code=404,
                detail=f"未登记的形态 {profile_name!r}；可选 {sorted(self.profiles)}",
            )
        conn = connect_for_contract(self.config.manifest_path)
        from agentdatum.connectors import get_connector

        connector = get_connector("duckdb", conn)
        store = SessionStore(self.config.sessions_root)
        binding = PrincipalBinding(
            actor=principal.actor,
            subject=principal.subject,
            channel=f"http:{principal.channel}",
        )
        try:
            return assemble_bundle(
                profile,
                connector=connector,
                model=model,
                store=store,
                manifest=self.manifest,
                governance_policy=self.governance,
                grounding_enabled=self.config.grounding,
                planner=ModelPlanner(model) if self.config.plan else None,
                router=ModelRouter(model) if self.config.plan else None,
                mcp_clients=self.mcp_clients(),
                principal=binding,
                subject_name=principal.subject,
            )
        except ProfileError as exc:
            raise HTTPException(
                status_code=503,
                detail={"kind": exc.kind, "message": str(exc), "hint": exc.hint},
            ) from exc


# ---------------------------------------------------------------------------
# Frames and the streaming boundary
# ---------------------------------------------------------------------------


def _cap(value: Any) -> Any:
    if isinstance(value, str) and len(value) > FRAME_TEXT_CAP:
        return value[:FRAME_TEXT_CAP] + f"…[截断 +{len(value) - FRAME_TEXT_CAP} 字符]"
    if isinstance(value, dict):
        return {key: _cap(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_cap(item) for item in value]
    return value


def _frame(frame_type: str, **payload: Any) -> str:
    record = {"type": frame_type, **payload}
    return f"data: {json.dumps(_cap(record), ensure_ascii=False)}\n\n"


def _read_new_lines(path: Path, offset: int) -> tuple[list[str], int]:
    """Read whole lines appended since `offset`. A partial last line —
    a write caught mid-append — is left for the next poll rather than
    parsed, which is what makes tailing a file that is written one line
    at a time safe."""
    lines: list[str] = []
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            blob = fh.read()
    except OSError:
        return lines, offset
    while b"\n" in blob:
        line, blob = blob.split(b"\n", 1)
        text = line.decode("utf-8", errors="replace").strip()
        if text:
            lines.append(text)
        offset += len(line) + 1
    return lines, offset


def _event_frame(line: str) -> str:
    event = json.loads(line)
    return _frame(
        "event",
        seq=event.get("seq"),
        kind=event.get("kind"),
        ts=event.get("ts"),
        payload=event.get("payload", {}),
    )


def _collect_tables(
    rig: Rig, run: AgentRun, assembly: Assembly | None
) -> list[dict[str, Any]]:
    """Every sheet the answer should show, including plan step sheets.

    A single-loop answer carries its sheets on the request's assembly.
    A plan answer does its work in step sessions, so the orchestrator's
    assembly is empty; the step_done events on its own log are the record
    of what the user saw. Both are folded into one result_tables event.
    """
    tables: list[dict[str, Any]] = []
    if assembly is not None:
        for sheet in assembly.result_sheets():
            tables.append(sheet.to_dict())  # type: ignore[attr-defined]
    path = rig.sessions.path(run.session_id)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("kind") == "step_done":
                tables.extend(event.get("payload", {}).get("tables") or ())
    return tables


def _result_frame(
    run: AgentRun,
    decision: RouteDecision,
    assembly: Assembly | None,
    *,
    replayed: bool = False,
    tables: list[dict[str, Any]] | None = None,
) -> str:
    if tables is None:
        tables = []
        if assembly is not None:
            for sheet in assembly.result_sheets():
                tables.append(sheet.to_dict())  # type: ignore[attr-defined]
    return _frame(
        "result",
        replayed=replayed,
        session_id=run.session_id,
        stopped=run.stopped,
        final=run.final,
        question=run.question,
        usage={
            "input_tokens": run.usage.input_tokens,
            "output_tokens": run.usage.output_tokens,
        },
        route={
            "task_class": decision.task_class,
            "tier": decision.tier,
            "rule": decision.rule,
        },
        tables=tables,
    )


class AskBody(BaseModel):
    model_config = {"extra": "forbid"}

    question: str = Field(min_length=0, max_length=4000)
    profile: str = "analyst"
    session_id: str | None = None
    answer: str | None = None
    qid: str | None = None
    tier: Literal["weak", "strong", "auto"] = "auto"
    # Run budget chosen in the console. One of the declared presets; an
    # unknown value falls back to the profile's own budget, never to an
    # arbitrary caller-supplied ceiling.
    context: Literal["100k", "300k", "600k"] | None = None
    # Lane override. auto asks the semantic router; plan/single bypass
    # it — useful when the caller already knows the task needs steps.
    plan: Literal["auto", "plan", "single"] = "auto"


class ApproveBody(BaseModel):
    model_config = {"extra": "forbid"}

    decision: Literal["approve", "deny"]


def _pending_approval(events: Sequence[Any]) -> dict[str, Any] | None:
    if not any(event.kind == "approval_requested" for event in events):
        return None
    states = derive_approvals(events)
    ticket = last_ticket(events)
    if states.get(ticket.ticket_id) != "pending":
        return None
    return ticket.event_payload()


def _clarification_options(events: Sequence[Any]) -> list[dict[str, Any]]:
    for event in reversed(list(events)):
        if event.kind == "clarification_requested":
            return [dict(option) for option in event.payload.get("options", ())]
    return []


def _sse(
    generator: AsyncIterator[str], *, headers: Mapping[str, str] | None = None
) -> StreamingResponse:
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


class RunCoordinator:
    """Runs one agent call in a thread and tails its log into frames.

    The agent is synchronous by design; the SSE boundary is the first
    place in the book where waiting for a model and serving a reader
    must happen at once. The split stays honest: the thread owns the
    run, the generator owns the reading, and the only thing they share
    is the append-only file — which is also the only thing a second
    process would need in order to serve the same session."""

    def __init__(self, rig: Rig, session_id: str) -> None:
        self._rig = rig
        self._session_id = session_id
        self._path = rig.sessions.path(session_id)

    async def stream(
        self,
        work: Any,
        *,
        begin: str,
        decision: RouteDecision | None = None,
    ) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, work)
        offset = 0
        yield begin
        while True:
            lines, offset = _read_new_lines(self._path, offset)
            for line in lines:
                yield _event_frame(line)
            if future.done():
                break
            await asyncio.sleep(0.02)
        while True:
            lines, offset = _read_new_lines(self._path, offset)
            if not lines:
                break
            for line in lines:
                yield _event_frame(line)
        try:
            outcome = future.result()
        except Exception as exc:  # a raised HTTPException included: the
            # stream has begun, so the failure is a frame, not a status
            outcome = exc
        if isinstance(outcome, Exception):
            yield _frame("error", kind=type(outcome).__name__, message=str(outcome))
            return
        run, assembly = outcome
        decision = decision or RouteDecision(run.question, "-", "strong", "-")
        yield _result_frame(
            run,
            decision,
            assembly,
            tables=_collect_tables(self._rig, run, assembly),
        )
        events = self._rig.sessions.load(run.session_id).events
        approval = _pending_approval(events)
        if approval is not None:
            yield _frame("approval", ticket=approval)
        options = _clarification_options(events)
        if run.stopped == "needs_clarification" and options:
            yield _frame("clarification", options=options)


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def create_app(config: ServerConfig | None = None, rig: Rig | None = None) -> FastAPI:
    cfg = config or ServerConfig()
    if cfg.auth_mode == "oidc" and (not cfg.oidc_issuer or not cfg.oidc_audience):
        raise ValueError("oidc 模式必须同时配置 issuer 与 audience")
    cfg.sessions_root.mkdir(parents=True, exist_ok=True)
    cfg.state_root.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="agentdatum", version="1")
    # The service has exactly one face: the API. The console is deployed
    # as its own origin and reaches this service over CORS; nothing is
    # hosted here, so the trust boundary stays where the auth checks are.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-API-Key",
            "Idempotency-Key",
        ],
        # The replay marker must be readable from the console origin, or
        # a retried request would be indistinguishable from a fresh one.
        expose_headers=["Idempotency-Replayed"],
        max_age=600,
    )
    rig = rig or Rig(cfg)
    app.state.rig = rig

    def authenticated(request: Request) -> Principal:
        try:
            principal = rig.verify_principal(request)
            rig.check_subject(principal)
            ok, wait = rig.limiter.take(principal.actor)
            if not ok:
                raise HTTPException(
                    status_code=429,
                    detail={"kind": "rate_limited", "retry_after_s": round(wait, 2)},
                    headers={"Retry-After": str(max(1, int(wait) + 1))},
                )
            return principal
        except AuthError as exc:
            raise HTTPException(
                status_code=401,
                detail={"kind": exc.kind, "message": str(exc), "hint": exc.hint},
            ) from exc

    def acquire_session(session_id: str) -> AbstractContextManager[bool]:
        """Cross-process serialisation for one session's log. Held for
        the whole stream — released by the generator's finally, not by
        the handler returning."""
        return rig.backend.lock(f"session:{session_id}", ttl_s=120.0, wait_s=1.0)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, object]:
        problems: list[str] = []
        if not rig.profiles:
            problems.append("no profiles loaded")
        try:
            rig.backend.store("readyz:probe", "1", ttl_s=5.0)
        except StateError as exc:
            problems.append(f"state backend: {exc.kind}")
        response.status_code = 200 if not problems else 503
        return {"ready": not problems, "problems": problems}

    @app.get("/sessions/{session_id}/events")
    def session_events(
        session_id: str, follow: bool = False, idle_s: float = 30.0
    ) -> StreamingResponse:
        path = rig.sessions.path(session_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="unknown session")

        async def replay() -> AsyncIterator[str]:
            offset = 0
            stopped: str | None = None
            idle_deadline = time.monotonic() + idle_s
            while True:
                lines, offset = _read_new_lines(path, offset)
                for line in lines:
                    event = json.loads(line)
                    if event.get("kind") == "session_finished":
                        stopped = str(event.get("payload", {}).get("stopped"))
                    yield _event_frame(line)
                if stopped is not None:
                    yield _frame("end", stopped=stopped)
                    return
                if not follow or time.monotonic() > idle_deadline:
                    yield _frame("end", stopped=None)
                    return
                await asyncio.sleep(0.05)

        return _sse(replay())

    def execute_ask(principal: Principal, body: AskBody, session_id: str) -> Any:
        """The synchronous half: route, assemble, run. Returns
        (AgentRun, Assembly), or the exception for the frame layer to
        report verbatim — an SSE stream that already began cannot change
        its status code, so failures past this point are frames, not
        HTTP errors."""
        try:
            classified = rig.router.classify(body.question)
            tier: str = classified.tier if body.tier == "auto" else body.tier
            assembly = rig.assemble(body.profile, rig.tiers.build(tier), principal)
            # The console dial resolves against the profile's own default:
            # a preset raises the ceiling, an unknown value changes nothing.
            budget = budget_for_context(body.context, assembly.profile.budget_default)
            forced = {"plan": True, "single": False}.get(body.plan)
            if body.session_id and rig.sessions.path(body.session_id).is_file():
                # A follow-up inherits the session's own budget from its
                # log; the console dial applies to a fresh conversation.
                run = assembly.agent.followup(
                    body.session_id,
                    body.question,
                    qid=body.qid,
                    answer=body.answer,
                )
            else:
                run = assembly.agent.answer(
                    body.question,
                    qid=body.qid,
                    session_id=session_id,
                    budget=budget,
                    multi=forced,
                )
            # The result frame is transient: a follow-up replays the
            # session log, not the frames of earlier runs. Persist the
            # sheets alongside the answer so the earlier charts survive
            # that replay (and a /sessions/{id}/events reload).
            tables = _collect_tables(rig, run, assembly)
            if tables and rig.sessions.path(run.session_id).is_file():
                rig.sessions.load(run.session_id).append(
                    "result_tables", {"tables": tables}
                )
            return run, assembly
        except HTTPException:
            raise
        except Exception as exc:
            return exc

    @app.post("/ask")
    async def ask(body: AskBody, request: Request) -> Response:
        principal = authenticated(request)
        if body.profile not in rig.profiles:
            raise HTTPException(
                status_code=404,
                detail=f"未登记的形态 {body.profile!r}；可选 {sorted(rig.profiles)}",
            )
        session_id = body.session_id or uuid.uuid4().hex[:12]
        idem_key = request.headers.get("idempotency-key", "")
        fingerprint = request_fingerprint(
            principal.actor,
            body.question,
            body.profile,
            body.answer or "",
            body.qid or "",
            body.context or "",
            body.plan,
        )
        if idem_key:
            outcome, record = rig.idempotency.begin(
                principal.actor, idem_key, fingerprint
            )
            if outcome == REPLAY and record is not None:

                async def replayed() -> AsyncIterator[str]:
                    # The stored frame is replayed verbatim — including
                    # its own `replayed: false`, which was true when it
                    # was recorded. The replay fact travels in the
                    # response header, so the frame stays byte-identical
                    # and diffable.
                    yield record.response

                return _sse(
                    replayed(),
                    headers={"Idempotency-Replayed": "true"},
                )
            if outcome == CONFLICT and record is not None:
                # The stored response is an SSE frame; a 409 body is
                # JSON, so the frame's data line is unwrapped. An empty
                # response means the first attempt is still in flight —
                # reported as such rather than as an empty answer.
                original: Any = None
                if record.response:
                    original = json.loads(
                        record.response.removeprefix("data: ").strip()
                    )
                return JSONResponse(
                    status_code=409,
                    content={
                        "kind": "idempotency_conflict",
                        "message": (
                            "该幂等键已被另一个请求体使用"
                            if record.response
                            else "该幂等键的首次请求仍在执行"
                        ),
                        "in_flight": not bool(record.response),
                        "fingerprint_of_record": record.fingerprint,
                        "original_response": original,
                    },
                )

        lock = acquire_session(session_id)
        if not lock.__enter__():
            lock.__exit__(None, None, None)
            raise HTTPException(
                status_code=409,
                detail={"kind": "session_busy", "message": "该会话正在被写入"},
            )
        classified = rig.router.classify(body.question)
        begin = _frame(
            "begin",
            session_id=session_id,
            profile=body.profile,
            route={
                "task_class": classified.task_class,
                "tier": classified.tier,
                "rule": classified.rule,
            },
            idempotent=bool(idem_key),
        )
        rig.record_run_index(
            session_id,
            profile=body.profile,
            tier=body.tier if body.tier != "auto" else classified.tier,
            actor=principal.actor,
        )

        def work() -> Any:
            return execute_ask(principal, body, session_id)

        async def pipeline() -> AsyncIterator[str]:
            frames: list[str] = []
            try:
                coordinator = RunCoordinator(rig, session_id)
                async for frame in coordinator.stream(work, begin=begin):
                    frames.append(frame)
                    yield frame
            finally:
                lock.__exit__(None, None, None)
            if idem_key:
                result = next((f for f in frames if '"type": "result"' in f), None)
                if result is not None:
                    rig.idempotency.complete(
                        principal.actor, idem_key, fingerprint, result
                    )

        return _sse(pipeline())

    @app.post("/sessions/{session_id}/approve")
    async def approve(session_id: str, body: ApproveBody, request: Request) -> Response:
        principal = authenticated(request)
        path = rig.sessions.path(session_id)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="unknown session")
        index = rig.run_index(session_id)
        if index is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "kind": "no_run_index",
                    "message": "该会话没有服务侧运行索引",
                    "hint": "只有经过本服务的 /ask 才能在这里闭合审批",
                },
            )
        events = rig.sessions.load(session_id).events
        ticket = _pending_approval(events)
        if ticket is None:
            raise HTTPException(
                status_code=409,
                detail={"kind": "no_pending_approval", "message": "该会话没有待决审批"},
            )
        lock = acquire_session(session_id)
        if not lock.__enter__():
            lock.__exit__(None, None, None)
            raise HTTPException(
                status_code=409,
                detail={"kind": "session_busy", "message": "该会话正在被写入"},
            )
        begin = _frame(
            "begin",
            session_id=session_id,
            approval=ticket["ticket_id"],
            decision=body.decision,
        )
        tier = str(index.get("tier", "strong"))
        profile_name = str(index.get("profile", "analyst"))

        def work() -> Any:
            try:
                assembly = rig.assemble(profile_name, rig.tiers.build(tier), principal)
                run = assembly.agent.resume_approval(
                    session_id,
                    # The approver is the verified caller. A request body
                    # that could name the approver would let any caller
                    # forge the audit row.
                    approver=principal.actor,
                    approve=body.decision == "approve",
                )
                return run, assembly
            except HTTPException:
                raise
            except Exception as exc:
                return exc

        async def pipeline() -> AsyncIterator[str]:
            try:
                coordinator = RunCoordinator(rig, session_id)
                async for frame in coordinator.stream(work, begin=begin):
                    yield frame
            finally:
                lock.__exit__(None, None, None)

        return _sse(pipeline())

    # -- the four read-only mechanism views ------------------------------

    @app.get("/api/meta")
    def api_meta(request: Request) -> dict[str, Any]:
        """The console's choice lists: what the assembly actually knows,
        not a hand-written copy of it. A dropdown fed from here cannot
        offer a metric the contract does not carry."""
        authenticated(request)
        skills = [
            {
                "name": skill.name,
                "description": skill.description,
                "when_to_use": skill.when_to_use or "",
                "mode": skill.mode,
            }
            for skill in skill_library()
        ]
        return {
            "profiles": sorted(rig.profiles),
            "metrics": [metric.name for metric in rig.manifest.metrics],
            "models": [model.name for model in rig.manifest.models],
            "skills": skills,
            "subjects": sorted(rig.known_subjects),
            "tiers": {
                "weak": rig.tiers.names["weak"],
                "strong": rig.tiers.names["strong"],
            },
            # Console dials. The numbers are the same Budget objects the
            # service actually applies, so a label on screen cannot drift
            # from the ceiling the run enforces.
            "contexts": {
                name: {
                    "max_turns": preset.max_turns,
                    "max_tokens": preset.max_tokens,
                    "max_tool_calls": preset.max_tool_calls,
                    "wall_clock_s": preset.wall_clock_s,
                }
                for name, preset in CONTEXT_PRESETS.items()
            },
            "default_context": DEFAULT_CONTEXT,
            "plans": ["auto", "plan", "single"],
            "plan_enabled": rig.config.plan,
        }

    @app.post("/api/compile")
    def api_compile(body: dict[str, Any], request: Request) -> dict[str, Any]:
        authenticated(request)
        from agentdatum.semantic.compile import CompileError, compile_intent
        from agentdatum.semantic.graph import RelationshipGraph
        from agentdatum.semantic.plan import render_plan
        from agentdatum.semantic.sqlgen import generate, transpile

        graph = RelationshipGraph(rig.manifest)
        try:
            plan = compile_intent(rig.manifest, body, graph=graph)
        except CompileError as exc:
            # 口径校验失败是调用方的问题：按控制台识别的 detail 结构
            # 带回 kind/message 和修正提示，而不是落成 500 的服务端错误。
            message = exc.render()
            raise HTTPException(
                status_code=400,
                detail={"kind": exc.kind, "message": message},
            ) from exc
        generated = generate(plan, rig.manifest)
        from agentdatum.semantic.sqlgen import SUPPORTED_DIALECTS

        return {
            "plan_text": render_plan(plan),
            "path": list(plan.path()),
            "canonical": generated.canonical,
            "dialects": {
                name: transpile(generated.canonical, name)
                for name in SUPPORTED_DIALECTS
            },
            "plan": plan.to_dict(),
        }

    @app.post("/api/dryplan")
    def api_dryplan(body: dict[str, Any], request: Request) -> dict[str, Any]:
        authenticated(request)
        from agentdatum.connectors import get_connector
        from agentdatum.semantic.graph import RelationshipGraph
        from agentdatum.tools import make_planner

        conn = connect_for_contract(rig.config.manifest_path)
        planner = make_planner(
            get_connector("duckdb", conn),
            rig.manifest,
            RelationshipGraph(rig.manifest),
        )
        assert planner is not None
        report = planner.check(str(body.get("sql", "")))
        return {"render": report.render(), "report": report.to_dict()}

    @app.post("/api/contract")
    def api_contract(body: dict[str, Any], request: Request) -> dict[str, Any]:
        authenticated(request)
        from agentdatum.connectors import get_connector
        from agentdatum.semantic.contract import check_output
        from agentdatum.semantic.truth import build_sqlite, rows_of, same_multiset

        conn = connect_for_contract(rig.config.manifest_path)
        sql = str(body.get("sql", ""))
        report = check_output(
            sql, rig.manifest, connector=get_connector("duckdb", conn)
        )
        tables = tuple(model.table_reference for model in rig.manifest.models)
        try:
            left = rows_of(conn, sql)
            sqlite = build_sqlite(conn, tables)
            right = rows_of(sqlite, sql)
            verdict = same_multiset(left, right)
            duck_rows = [list(row) for row in left]
            sqlite_rows = [list(row) for row in right]
            error = ""
        except Exception as exc:  # a statement the second engine refuses
            verdict = None
            duck_rows = []
            sqlite_rows = []
            error = f"{type(exc).__name__}: {exc}"
        return {
            "render": report.render(),
            "report": report.to_dict(),
            "truth": {
                "equal": verdict,
                "duckdb_rows": duck_rows,
                "sqlite_rows": sqlite_rows,
                "error": error,
            },
        }

    def skill_library() -> tuple:
        """The skill library when some profile's face actually names
        use_skill; otherwise empty — a mechanism view must describe what
        the assembly can run, not what happens to ship on disk."""
        if not any("use_skill" in profile.tools for profile in rig.profiles.values()):
            return ()
        from agentdatum.skills import load_skills

        return load_skills(Path(__file__).resolve().parent / "skills")

    @app.get("/api/skills")
    def api_skills(request: Request) -> dict[str, Any]:
        authenticated(request)
        return {
            "skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "when_to_use": skill.when_to_use or "",
                    "mode": skill.mode,
                    "references": list(skill.references),
                }
                for skill in skill_library()
            ]
        }

    @app.get("/api/skills/{name}")
    def api_skill_detail(name: str, request: Request) -> dict[str, Any]:
        authenticated(request)
        for skill in skill_library():
            if skill.name == name:
                return {
                    "name": skill.name,
                    "description": skill.description,
                    "when_to_use": skill.when_to_use or "",
                    "mode": skill.mode,
                    "references": list(skill.references),
                    "body": skill.body,
                }
        raise HTTPException(status_code=404, detail=f"未登记的技能 {name!r}")

    @app.get("/api/replay")
    def api_replay(session: str, request: Request) -> dict[str, Any]:
        authenticated(request)
        path = rig.sessions.path(session)
        if not path.is_file():
            raise HTTPException(status_code=404, detail="unknown session")
        from agentdatum.trace import derive_spans, render_terminal

        events = rig.sessions.load(session).events
        tree = derive_spans(events, session_id=session)
        return {
            "render": render_terminal(tree, kind="overview"),
            "lineage": render_terminal(tree, kind="lineage"),
            "events": len(events),
            "spans": len(tree.spans),
        }

    return app


def config_from_env() -> ServerConfig:
    """Assemble one config from the process environment.

    Uvicorn workers re-import the app by string, so every deployment
    decision crosses the exec boundary as an environment variable. The
    CLI uses the same function: `ask` and `serve` must see one contract,
    one profile set and one state backend.
    """
    import os

    def path_var(name: str, default: Path) -> Path:
        value = os.environ.get(name, "")
        return Path(value) if value else default

    issuer = os.environ.get("AGENTDATUM_OIDC_ISSUER", "")
    audience = os.environ.get("AGENTDATUM_OIDC_AUDIENCE", "")
    api_keys: dict[str, tuple[str, str]] = {}
    for entry in os.environ.get("AGENTDATUM_DEV_KEYS", "").split(";"):
        if not entry.strip():
            continue
        key, _, persona = entry.partition("=")
        actor, _, subject = persona.partition(":")
        api_keys[key] = (actor, subject or "admin")
    # Local-only fallback: an asking persona and the reviewer an approval
    # rule actually names. Production sets AGENTDATUM_DEV_KEYS or OIDC.
    api_keys = api_keys or {
        "dev-key": ("developer", "admin"),
        "review-key": ("reviewer_li", "admin"),
    }
    governance = os.environ.get("AGENTDATUM_GOVERNANCE", "")
    grounding = os.environ.get("AGENTDATUM_GROUNDING", "on").strip().lower()
    plan = os.environ.get("AGENTDATUM_PLAN", "on").strip().lower()
    cors = os.environ.get("AGENTDATUM_CORS_ORIGINS", "")
    cors_origins = tuple(item.strip() for item in cors.split(",") if item.strip())
    return ServerConfig(
        auth_mode="oidc" if issuer and audience else "dev",
        api_keys=api_keys,
        oidc_issuer=issuer,
        oidc_audience=audience,
        manifest_path=path_var("AGENTDATUM_MANIFEST", DEFAULT_MANIFEST),
        profiles_path=path_var("AGENTDATUM_PROFILES", DEFAULT_PROFILES),
        governance_path=None
        if governance == "none"
        else Path(governance)
        if governance
        else DEFAULT_GOVERNANCE,
        grounding=grounding not in {"none", "off", "0", "false"},
        plan=plan not in {"none", "off", "0", "false"},
        sessions_root=path_var(
            "AGENTDATUM_SESSIONS_ROOT", ROOT / "var" / "server" / "sessions"
        ),
        state_root=path_var("AGENTDATUM_STATE_ROOT", ROOT / "var" / "server" / "state"),
        state_spec=os.environ.get("AGENTDATUM_STATE") or None,
        mcp=os.environ.get("AGENTDATUM_MCP", "none"),  # type: ignore[arg-type]
        cors_origins=cors_origins or DEFAULT_CORS_ORIGINS,
    )


def build_app_from_env() -> FastAPI:
    """The import-string entry uvicorn workers use.

    Per-worker construction from one environment keeps every worker on
    the same manifest, the same profiles and the same front door; the
    only state a worker does not share — the in-memory rate buckets —
    is documented as per-instance in `RateLimiter`."""
    return create_app(config_from_env())


__all__ = [
    "APIKeyVerifier",
    "AskBody",
    "AuthError",
    "OIDCVerifier",
    "Principal",
    "RateLimiter",
    "Rig",
    "RunCoordinator",
    "ServerConfig",
    "build_app_from_env",
    "config_from_env",
    "create_app",
]
