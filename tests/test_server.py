"""ch30: the boundary — identity, retries, concurrency, streaming.

The kernel behind these tests is entirely scripted; what is under test
is the state and trust model the service adds. Identity refusals carry a
`kind` (an operator reacts differently to a wrong audience than to a
malformed token); a retry with the same key replays the recorded frame
and executes nothing; a second request naming a live session is refused
rather than interleaved; the approval ticket closes from a request that
carries a declared approver's credential.

JWKS, discovery and token signing run against an in-process mock
transport with real RSA keys — no network, no IdP, real signatures.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from agentdatum.model import ResumableScriptedModel
from agentdatum.router import ModelTiers
from agentdatum.server import (
    APIKeyVerifier,
    AuthError,
    OIDCVerifier,
    ServerConfig,
    create_app,
)
from agentdatum.session import SessionStore

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ASK_FIXTURE = FIXTURES / "ask_answer.jsonl"
APPROVAL_FIXTURE = FIXTURES / "approval.jsonl"
ROUTE_FIXTURE = FIXTURES / "route.jsonl"
QUESTION = "按类目统计销售额。"
ASK = {"question": QUESTION, "profile": "analyst", "qid": "ok"}
AUTH = {"X-API-Key": "dev-key"}


@pytest.fixture()
def world(tmp_path: Path):
    def factory(strong: Path = ASK_FIXTURE, weak: Path = ROUTE_FIXTURE, **kwargs):
        config_kwargs: dict = {
            "api_keys": {"dev-key": ("developer", "admin")},
            "sessions_root": tmp_path / "sessions",
            "state_root": tmp_path / "state",
            "mcp": "inprocess",
            "tiers": ModelTiers(
                lambda: ResumableScriptedModel(weak),
                lambda: ResumableScriptedModel(strong),
                {"weak": weak.name, "strong": strong.name},
            ),
        }
        config_kwargs.update(kwargs)
        return create_app(ServerConfig(**config_kwargs))

    return factory


def frames(text: str) -> list[dict]:
    return [
        json.loads(block[6:])
        for block in text.split("\n\n")
        if block.startswith("data: ")
    ]


def result_frame(text: str) -> dict:
    return next(f for f in frames(text) if f["type"] == "result")


def ask(client: TestClient, body: dict | None = None, session: str = "s1", **headers):
    payload = {**ASK, **(body or {}), "session_id": session}
    return client.post("/ask", json=payload, headers={**AUTH, **headers})


# ---------------------------------------------------------------------------
# health, readiness and the no-hosting contract
# ---------------------------------------------------------------------------


def test_healthz_open_readyz_checks_state(world) -> None:
    app = world()
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["ready"] is True


def test_service_hosts_no_console(world) -> None:
    app = world()
    with TestClient(app) as client:
        assert client.get("/").status_code == 404
        assert client.get("/static/app.js").status_code == 404


# ---------------------------------------------------------------------------
# identity
# ---------------------------------------------------------------------------


def test_api_key_verifier_dev_only() -> None:
    verifier = APIKeyVerifier({"k1": ("alice", "admin")})
    principal = verifier.verify("k1")
    assert (principal.actor, principal.subject, principal.channel) == (
        "alice",
        "admin",
        "api_key",
    )
    with pytest.raises(AuthError) as caught:
        verifier.verify("nope")
    assert caught.value.kind == "unknown_key"


def test_unknown_subject_refused_at_the_door(world) -> None:
    app = world(api_keys={"dev-key": ("developer", "ghost")})
    with TestClient(app) as client:
        response = client.get("/api/meta", headers=AUTH)
        assert response.status_code == 403
        assert response.json()["detail"]["kind"] == "unknown_subject"


def test_no_credentials_and_unknown_key_kinds(world) -> None:
    app = world()
    with TestClient(app) as client:
        none = client.get("/api/meta")
        assert none.status_code == 401
        assert none.json()["detail"]["kind"] == "no_credentials"
        unknown = client.get("/api/meta", headers={"X-API-Key": "wrong"})
        assert unknown.json()["detail"]["kind"] == "unknown_key"


def test_rate_limit_is_per_actor(world) -> None:
    app = world(rate_burst=2, rate_refill_per_s=0.0)
    with TestClient(app) as client:
        first = client.get("/api/meta", headers=AUTH)
        second = client.get("/api/meta", headers=AUTH)
        third = client.get("/api/meta", headers=AUTH)
        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 429
        assert third.json()["detail"]["kind"] == "rate_limited"
        assert "retry-after" in {k.lower() for k in third.headers}


class IdP:
    """A real RS256 signer behind a mock transport: discovery, JWKS with
    rotation, and tokens signed by whichever key the test chooses."""

    ISSUER = "https://idp.example"

    def __init__(self) -> None:
        self.keys = {
            "k1": rsa.generate_private_key(public_exponent=65537, key_size=2048)
        }
        self.served = ["k1"]

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self._route), base_url=self.ISSUER
        )

    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("openid-configuration"):
            return httpx.Response(200, json={"jwks_uri": f"{self.ISSUER}/jwks.json"})
        if path.endswith("jwks.json"):
            return httpx.Response(
                200, json={"keys": [self._jwk(kid) for kid in self.served]}
            )
        raise AssertionError(path)

    def _jwk(self, kid: str) -> dict:
        numbers = self.keys[kid].public_key().public_numbers()
        size = (numbers.n.bit_length() + 7) // 8
        encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()  # noqa: E731
        return {
            "kty": "RSA",
            "kid": kid,
            "n": encode(numbers.n.to_bytes(size, "big")),
            "e": encode(numbers.e.to_bytes(3, "big")),
        }

    def token(self, claims: dict, kid: str = "k1") -> str:
        encode = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()  # noqa: E731
        header = {"alg": "RS256", "kid": kid}
        encoded_header = encode(json.dumps(header).encode())
        encoded_claims = encode(json.dumps(claims).encode())
        signing = f"{encoded_header}.{encoded_claims}"
        signature = self.keys[kid].sign(
            signing.encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return f"{signing}.{encode(signature)}"

    def claims(self, **over) -> dict:
        now = time.time()
        base = {
            "iss": self.ISSUER,
            "aud": "agentdatum-api",
            "sub": "zhang.san@corp",
            "agentdatum_subject": "admin",
            "exp": int(now + 600),
            "nbf": int(now - 10),
        }
        return {**base, **over}


@pytest.fixture()
def idp() -> IdP:
    return IdP()


@pytest.fixture()
def oidc_world(tmp_path: Path, idp: IdP):
    def factory():
        config = ServerConfig(
            auth_mode="oidc",
            oidc_issuer=IdP.ISSUER,
            oidc_audience="agentdatum-api",
            oidc_client=idp.client(),
            api_keys={"dev-key": ("developer", "admin")},
            sessions_root=tmp_path / "sessions",
            state_root=tmp_path / "state",
            mcp="inprocess",
            tiers=ModelTiers(
                lambda: ResumableScriptedModel(ROUTE_FIXTURE),
                lambda: ResumableScriptedModel(ASK_FIXTURE),
                {"weak": "w", "strong": "s"},
            ),
        )
        return create_app(config)

    return factory


def test_oidc_accepts_valid_token(oidc_world, idp: IdP) -> None:
    with TestClient(oidc_world()) as client:
        response = client.get(
            "/api/meta", headers={"Authorization": f"Bearer {idp.token(idp.claims())}"}
        )
        assert response.status_code == 200
        assert "analyst" in response.json()["profiles"]


@pytest.mark.parametrize(
    "over,expected_kind",
    [
        ({"exp": int(time.time() - 600)}, "expired"),
        ({"nbf": int(time.time() + 600)}, "not_yet_valid"),
        ({"aud": "other-api"}, "bad_audience"),
        ({"iss": "https://other.example"}, "bad_issuer"),
    ],
)
def test_oidc_claim_refusals(oidc_world, idp: IdP, over, expected_kind) -> None:
    with TestClient(oidc_world()) as client:
        response = client.get(
            "/api/meta",
            headers={"Authorization": f"Bearer {idp.token(idp.claims(**over))}"},
        )
        assert response.status_code == 401
        assert response.json()["detail"]["kind"] == expected_kind


def test_oidc_clock_skew_leeway(oidc_world, idp: IdP) -> None:
    verifier = OIDCVerifier(
        IdP.ISSUER, "agentdatum-api", client=idp.client(), leeway_s=60.0
    )
    principal = verifier.verify(idp.token(idp.claims(exp=int(time.time() - 30))))
    assert principal.actor == "zhang.san@corp"
    assert principal.channel == "oidc"


def test_oidc_jwks_rotation_picks_up_new_kid(idp: IdP) -> None:
    idp.keys["k2"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = OIDCVerifier(
        IdP.ISSUER, "agentdatum-api", client=idp.client(), leeway_s=60.0
    )
    with pytest.raises(AuthError) as caught:
        verifier.verify(idp.token(idp.claims(), kid="k2"))
    assert caught.value.kind == "unknown_kid"
    idp.served.append("k2")
    assert verifier.verify(idp.token(idp.claims(), kid="k2")).actor == "zhang.san@corp"


def test_oidc_missing_subject_claim(oidc_world, idp: IdP) -> None:
    claims = idp.claims()
    claims.pop("agentdatum_subject")
    with TestClient(oidc_world()) as client:
        response = client.get(
            "/api/meta", headers={"Authorization": f"Bearer {idp.token(claims)}"}
        )
        assert response.json()["detail"]["kind"] == "no_subject_claim"


def test_static_key_refused_in_oidc_mode(oidc_world) -> None:
    with TestClient(oidc_world()) as client:
        response = client.get("/api/meta", headers=AUTH)
        assert response.status_code == 401
        assert response.json()["detail"]["kind"] == "dev_key_in_prod"


def test_tampered_signature_refused(oidc_world, idp: IdP) -> None:
    token = idp.token(idp.claims())
    header, payload, _ = token.split(".")
    forged = f"{header}.{payload}.QUFBQQ"
    with TestClient(oidc_world()) as client:
        response = client.get(
            "/api/meta", headers={"Authorization": f"Bearer {forged}"}
        )
        assert response.json()["detail"]["kind"] == "bad_signature"


# ---------------------------------------------------------------------------
# asking: frames, replay, isolation, locks, idempotency
# ---------------------------------------------------------------------------


def test_ask_streams_typed_frames(world) -> None:
    app = world()
    with TestClient(app) as client:
        response = ask(client)
    assert response.headers["content-type"].startswith("text/event-stream")
    sequence = frames(response.text)
    kinds = [f["type"] for f in sequence]
    assert kinds[0] == "begin"
    assert "event" in kinds
    assert kinds[-1] == "result"
    result = result_frame(response.text)
    assert result["stopped"] == "answered"
    assert result["tables"], "the result frame carries the checked result sets"
    events = [f for f in sequence if f["type"] == "event"]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    # The durable log holds exactly what the wire showed, plus full text.
    logged = SessionStore(app.state.rig.config.sessions_root).load("s1").events
    assert len(logged) == len(events)


def test_long_strings_capped_in_frames_not_in_log(world) -> None:
    app = world()
    long_question = QUESTION + "（背景：" + "长" * 3000 + "）"
    with TestClient(app) as client:
        response = ask(client, body={"question": long_question})
    started = next(
        f
        for f in frames(response.text)
        if f["type"] == "event" and f["kind"] == "session_started"
    )
    wire_question = started["payload"]["question"]
    assert "…[截断" in wire_question
    assert len(wire_question) < len(long_question)
    logged = SessionStore(app.state.rig.config.sessions_root).load("s1").events
    assert logged[0].payload["question"] == long_question


def test_sessions_events_replays_and_ends(world) -> None:
    app = world()
    with TestClient(app) as client:
        ask(client)
        response = client.get("/sessions/s1/events", headers=AUTH)
        replayed = [f for f in frames(response.text) if f["type"] == "event"]
        ended = [f for f in frames(response.text) if f["type"] == "end"]
    assert len(replayed) > 0
    assert ended and ended[0]["stopped"] == "answered"


def test_unknown_session_events_404(world) -> None:
    app = world()
    with TestClient(app) as client:
        assert client.get("/sessions/nope/events", headers=AUTH).status_code == 404


def test_fifty_concurrent_sessions_do_not_cross(world) -> None:
    app = world(rate_burst=64)
    count = 50

    async def fire() -> list[str]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://srv"
        ) as client:

            async def one(index: int) -> str:
                response = await client.post(
                    "/ask",
                    json={
                        "question": f"{QUESTION}（并发 {index}）",
                        "profile": "analyst",
                        "qid": "ok",
                        "session_id": f"iso-{index:02d}",
                    },
                    headers=AUTH,
                )
                return result_frame(response.text)["stopped"]

            return list(await asyncio.gather(*(one(i) for i in range(count))))

    assert all(s == "answered" for s in asyncio.run(fire()))
    store = SessionStore(app.state.rig.config.sessions_root)
    for index in range(count):
        events = store.load(f"iso-{index:02d}").events
        started = [e for e in events if e.kind == "session_started"]
        assert len(started) == 1
        assert started[0].payload["question"] == f"{QUESTION}（并发 {index}）"
        text = (
            app.state.rig.config.sessions_root / f"iso-{index:02d}.jsonl"
        ).read_text(encoding="utf-8")
        foreign = [
            other
            for other in range(count)
            if other != index and f"并发 {other}）" in text
        ]
        assert not foreign


def test_concurrent_same_session_is_refused(world) -> None:
    app = world()
    with TestClient(app) as client:
        first = ask(client, session="lock-1")
        assert first.status_code == 200
        # The lock is released when the stream ends, so a sequential
        # second request is legitimate; the refusal under test is the
        # concurrent window, covered by holding the lock manually below.
    from agentdatum.state import FileStateBackend

    backend = FileStateBackend(Path(app.state.rig.config.state_root))
    with backend.lock("session:lock-2", ttl_s=30.0, wait_s=0.1):
        with TestClient(app) as client:
            response = ask(client, session="lock-2")
        assert response.status_code == 409
        assert response.json()["detail"]["kind"] == "session_busy"


def test_idempotency_replay_executes_nothing(world) -> None:
    app = world()
    headers = {**AUTH, "Idempotency-Key": "order-42"}
    with TestClient(app) as client:
        first = client.post(
            "/ask", json={**ASK, "session_id": "idem-1"}, headers=headers
        )
        replay = client.post(
            "/ask", json={**ASK, "session_id": "idem-2"}, headers=headers
        )
    assert first.status_code == replay.status_code == 200
    assert replay.headers.get("idempotency-replayed") == "true"
    assert json.dumps(result_frame(first.text)) == json.dumps(result_frame(replay.text))
    assert not (app.state.rig.config.sessions_root / "idem-2.jsonl").exists()


def test_idempotency_conflict_returns_original(world) -> None:
    app = world()
    headers = {**AUTH, "Idempotency-Key": "order-43"}
    with TestClient(app) as client:
        client.post("/ask", json={**ASK, "session_id": "c-1"}, headers=headers)
        conflict = client.post(
            "/ask",
            json={
                "question": "另一个问题。",
                "profile": "analyst",
                "qid": "ok",
                "session_id": "c-2",
            },
            headers=headers,
        )
    assert conflict.status_code == 409
    body = conflict.json()
    assert body["kind"] == "idempotency_conflict"
    assert body["original_response"]["stopped"] == "answered"


def test_idempotency_in_flight_conflict(world) -> None:
    app = world()
    begin = app.state.rig.idempotency.begin
    outcome, _ = begin("developer", "k", "fingerprint-a")
    assert outcome == "fresh"
    outcome, record = begin("developer", "k", "fingerprint-a")
    assert outcome == "conflict"
    assert record is not None and record.response == ""
    app.state.rig.idempotency.complete(
        "developer", "k", "fingerprint-a", 'data: {"type": "result"}\n\n'
    )
    outcome, record = begin("developer", "k", "fingerprint-a")
    assert outcome == "replay"
    assert record is not None and '"result"' in record.response


def test_unknown_profile_is_404_before_streaming(world) -> None:
    app = world()
    with TestClient(app) as client:
        response = ask(client, body={"profile": "nope"})
        assert response.status_code == 404
        assert "nope" in response.json()["detail"]


# ---------------------------------------------------------------------------
# the approval closes from another request
# ---------------------------------------------------------------------------


@pytest.fixture()
def approval_world(world):
    return world(
        strong=APPROVAL_FIXTURE,
        api_keys={
            "dev-key": ("developer", "admin"),
            "review-key": ("reviewer_li", "admin"),
        },
    )


def test_approval_grant_and_resume_over_http(approval_world) -> None:
    app = approval_world
    with TestClient(app) as client:
        suspended = client.post(
            "/ask",
            json={
                "question": "按城市给出订单数与序号。",
                "profile": "analyst",
                "qid": "gov1",
                "session_id": "ap-1",
            },
            headers=AUTH,
        )
        result = result_frame(suspended.text)
        assert result["stopped"] == "needs_approval"
        ticket = next(f for f in frames(suspended.text) if f["type"] == "approval")
        assert ticket["ticket"]["rule"] == "r_cross_model_aggregate"
        resumed = client.post(
            "/sessions/ap-1/approve",
            json={"decision": "approve"},
            headers={"X-API-Key": "review-key"},
        )
        assert result_frame(resumed.text)["stopped"] == "answered"


def test_approval_denial_refuses_without_executing(approval_world) -> None:
    app = approval_world
    with TestClient(app) as client:
        client.post(
            "/ask",
            json={
                "question": "按城市给出订单数与序号。",
                "profile": "analyst",
                "qid": "gov1",
                "session_id": "ap-2",
            },
            headers=AUTH,
        )
        denied = client.post(
            "/sessions/ap-2/approve",
            json={"decision": "deny"},
            headers={"X-API-Key": "review-key"},
        )
    result = result_frame(denied.text)
    assert result["stopped"] == "refused"
    events = SessionStore(app.state.rig.config.sessions_root).load("ap-2").events
    assert not any(e.kind == "tool_result" for e in events)


def test_approval_needs_declared_approver_identity(approval_world) -> None:
    app = approval_world
    with TestClient(app) as client:
        client.post(
            "/ask",
            json={
                "question": "按城市给出订单数与序号。",
                "profile": "analyst",
                "qid": "gov1",
                "session_id": "ap-3",
            },
            headers=AUTH,
        )
        wrong = client.post(
            "/sessions/ap-3/approve", json={"decision": "approve"}, headers=AUTH
        )
    error = next(f for f in frames(wrong.text) if f["type"] == "error")
    assert "not a declared approver" in error["message"]


def test_governance_none_runs_the_approval_question_to_answered(world) -> None:
    # The deployment-side switch: no governance face assembled, so the
    # question that suspends every other deployment simply answers. It
    # is a startup decision, not a per-request escape hatch.
    app = world(strong=APPROVAL_FIXTURE, governance_path=None)
    with TestClient(app) as client:
        response = client.post(
            "/ask",
            json={
                "question": "按城市给出订单数与序号。",
                "profile": "analyst",
                "qid": "gov1",
                "session_id": "free-1",
            },
            headers=AUTH,
        )
    result = result_frame(response.text)
    assert result["stopped"] == "answered"
    assert not any(f["type"] == "approval" for f in frames(response.text))


def test_approve_without_pending_ticket_is_409(world) -> None:
    app = world()
    with TestClient(app) as client:
        ask(client, session="done-1")
        response = client.post(
            "/sessions/done-1/approve", json={"decision": "approve"}, headers=AUTH
        )
        assert response.status_code == 409
        assert response.json()["detail"]["kind"] == "no_pending_approval"


def test_principal_binds_audit_identity(world) -> None:
    app = world()
    with TestClient(app) as client:
        ask(client, session="who-1")
    events = SessionStore(app.state.rig.config.sessions_root).load("who-1").events
    binding = next(e for e in events if e.kind == "principal_bound")
    assert binding.payload["actor"] == "developer"
    assert binding.payload["channel"] == "http:api_key"
    assert binding.payload["subject"] == "admin"
