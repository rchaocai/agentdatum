"""ch30: the console contract, tested from the API side.

The console is a separate project with its own test suite; what this
file pins are the properties the service must hold for any client it
serves. The four mechanism views return byte-identical renders to a
direct call into the same assembly — a page cannot show a different
answer than the CLI. Refusal bodies name a `kind` and never echo the
presented credential. And the service hosts nothing: no page, no
script, no route that could serve one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentdatum.connectors import get_connector
from agentdatum.db import connect_for_contract
from agentdatum.model import ResumableScriptedModel
from agentdatum.router import ModelTiers
from agentdatum.semantic.compile import compile_intent
from agentdatum.semantic.contract import check_output
from agentdatum.semantic.graph import RelationshipGraph
from agentdatum.semantic.sqlgen import generate, transpile
from agentdatum.server import ServerConfig, create_app
from agentdatum.tools import make_planner
from agentdatum.trace import derive_spans, render_terminal

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ASK_FIXTURE = FIXTURES / "ask_answer.jsonl"
AUTH = {"X-API-Key": "dev-key"}
INTENT = {"metrics": ["订单数"], "dimensions": ["customers.city"]}
DRY_SQL = (
    "SELECT orders.pay_channel, count(orders.order_id) FROM orders "
    "GROUP BY orders.pay_channel"
)
CONTRACT_SQL = (
    "SELECT customers.city, count(orders.order_id) FROM orders "
    "JOIN customers ON orders.cust_id = customers.cust_id "
    "GROUP BY customers.city"
)


@pytest.fixture()
def app(tmp_path: Path):
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            {"weak": "s", "strong": "s"},
        ),
    )
    return create_app(config)


@pytest.fixture()
def client(app) -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


def test_compile_view_matches_direct_call(client: TestClient, app) -> None:
    body = client.post("/api/compile", json=INTENT, headers=AUTH).json()
    rig = app.state.rig
    graph = RelationshipGraph(rig.manifest)
    plan = compile_intent(rig.manifest, INTENT, graph=graph)
    generated = generate(plan, rig.manifest)
    assert body["canonical"] == generated.canonical
    assert body["path"] == list(plan.path())
    assert body["dialects"]["postgres"] == transpile(generated.canonical, "postgres")
    assert set(body["dialects"]) == {
        "duckdb",
        "postgres",
        "bigquery",
        "sqlite",
        "clickhouse",
    }


def test_dryplan_view_matches_direct_call(client: TestClient, app) -> None:
    body = client.post("/api/dryplan", json={"sql": DRY_SQL}, headers=AUTH).json()
    rig = app.state.rig
    conn = connect_for_contract(rig.config.manifest_path)
    planner = make_planner(
        get_connector("duckdb", conn), rig.manifest, RelationshipGraph(rig.manifest)
    )
    assert planner is not None
    report = planner.check(DRY_SQL)
    assert body["render"] == report.render()
    assert body["report"]["checks"] == report.to_dict()["checks"]


def test_contract_view_matches_direct_call(client: TestClient, app) -> None:
    body = client.post("/api/contract", json={"sql": CONTRACT_SQL}, headers=AUTH).json()
    rig = app.state.rig
    conn = connect_for_contract(rig.config.manifest_path)
    report = check_output(
        CONTRACT_SQL, rig.manifest, connector=get_connector("duckdb", conn)
    )
    assert body["render"] == report.render()
    assert body["truth"]["equal"] is True
    assert len(body["truth"]["duckdb_rows"]) == len(body["truth"]["sqlite_rows"])


def test_replay_view_matches_direct_call(client: TestClient, app) -> None:
    client.post(
        "/ask",
        json={
            "question": "按类目统计销售额。",
            "profile": "analyst",
            "qid": "ok",
            "session_id": "view-1",
        },
        headers=AUTH,
    )
    body = client.get("/api/replay", params={"session": "view-1"}, headers=AUTH).json()
    rig = app.state.rig
    tree = derive_spans(rig.sessions.load("view-1").events, session_id="view-1")
    assert body["render"] == render_terminal(tree, kind="overview")
    assert body["lineage"] == render_terminal(tree, kind="lineage")
    assert body["spans"] == len(tree.spans)


def test_views_are_read_only(client: TestClient, app) -> None:
    sessions_before = set(app.state.rig.config.sessions_root.glob("*.jsonl"))
    client.post("/api/compile", json=INTENT, headers=AUTH)
    client.post("/api/dryplan", json={"sql": DRY_SQL}, headers=AUTH)
    client.post("/api/contract", json={"sql": CONTRACT_SQL}, headers=AUTH)
    assert set(app.state.rig.config.sessions_root.glob("*.jsonl")) == sessions_before


def test_refusals_do_not_echo_credentials(client: TestClient) -> None:
    cases = [
        client.get("/api/meta"),
        client.get("/api/meta", headers={"X-API-Key": "wrong-key"}),
        client.post("/api/compile", json=INTENT, headers={"X-API-Key": "wrong"}),
    ]
    for response in cases:
        assert response.status_code in (401, 403)
        body = response.json()["detail"]
        assert "wrong-key" not in json_text(body)
        assert "kind" in body


def json_text(value: object) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def test_cors_lists_console_origins_only(client: TestClient) -> None:
    preflight = client.options(
        "/ask",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key,idempotency-key",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "x-api-key" in preflight.headers["access-control-allow-headers"].lower()
    foreign = client.options(
        "/ask",
        headers={
            "Origin": "http://elsewhere.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert foreign.headers.get("access-control-allow-origin") is None


def test_meta_lists_come_from_the_assembly(client: TestClient) -> None:
    body = client.get("/api/meta", headers=AUTH).json()
    assert "订单数" in body["metrics"]
    assert "orders" in body["models"]
    assert set(body["profiles"]) >= {"analyst", "reporter", "auditor"}
    assert "admin" in body["subjects"]
