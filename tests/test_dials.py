"""Console dials: the run budget and the planning lane.

Two promises are tested here. First, the budget dial is a *ceiling
preset*, not a free-form number a caller can push past the profile:
unknown names keep the profile default. Second, the lane is decided
from the task's meaning by the model, with no keyword table, and a
caller can force either lane when it already knows better.
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agentdatum.agent import Agent
from agentdatum.budget import (
    CONTEXT_PRESETS,
    DEFAULT_TURN_OUTPUT_CEILING,
    Budget,
    budget_for_context,
    configured_turn_output_cap,
    turn_output_cap,
)
from agentdatum.model import Reply, ResumableScriptedModel
from agentdatum.planning import ROUTE_SYSTEM, ModelRouter
from agentdatum.router import ModelTiers
from agentdatum.server import ServerConfig, create_app
from agentdatum.session import SessionStore
from agentdatum.tools import ToolRegistry

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ask_answer.jsonl"
AUTH = {"X-API-Key": "dev-key"}


class _FixedModel:
    """A stand-in that returns one preset reply for any turn."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[list] = []

    def ask_turn(
        self, messages: list, tools: list, *, qid=None, max_tokens=None
    ) -> Reply:
        self.prompts.append(messages)
        return Reply(text=self.text)


def test_presets_are_monotonic_and_bounded() -> None:
    names = ["100k", "300k", "600k"]
    for field in ("max_turns", "max_tokens", "max_tool_calls", "wall_clock_s"):
        values = [getattr(CONTEXT_PRESETS[name], field) for name in names]
        assert values == sorted(values), f"{field} must grow with the dial"


def test_budget_resolution_keeps_profile_default_on_unknown() -> None:
    profile = Budget(max_turns=3, max_tokens=900, max_tool_calls=4, wall_clock_s=30)
    assert budget_for_context("600k", profile) is CONTEXT_PRESETS["600k"]
    assert budget_for_context(None, profile) is profile
    assert budget_for_context("9999t", profile) is profile


def test_route_prompt_is_semantic_not_a_keyword_table() -> None:
    # The old router keyed on a literal list of Chinese markers. The new
    # prompt must describe the *work* a task needs, so phrasing that was
    # never in any table still reaches the model.
    assert "分析" in ROUTE_SYSTEM
    assert "报告" in ROUTE_SYSTEM
    assert "先取数" in ROUTE_SYSTEM
    # A phrasing absent from the old marker list must still be covered:
    # the prompt reasons about work ("先取数、再基于结果"), not tokens.
    assert "拿不准时优先多步" in ROUTE_SYSTEM


def test_model_router_reads_the_reason() -> None:
    model = _FixedModel(
        '{"multi": true, "reason": "先取数再出报告"}',
    )
    router = ModelRouter(model)
    assert router.is_multi_step("查完最近的营销状况再出一份报告。", qid="q1")
    assert router.last_reason == "先取数再出报告"
    system = model.prompts[0][0]
    assert ROUTE_SYSTEM in system.text


def test_model_router_can_return_single() -> None:
    reply = '```json\n{"multi": false, "reason": "单条SQL"}\n```'
    router = ModelRouter(_FixedModel(reply))
    assert router.is_multi_step("上个月订单数是多少？") is False
    assert router.last_reason == "单条SQL"


def test_meta_exposes_dials_and_ask_accepts_them(tmp_path: Path) -> None:
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(FIXTURE),
            lambda: ResumableScriptedModel(FIXTURE),
            {"weak": "scripted", "strong": "scripted"},
        ),
    )
    app = create_app(config)
    with TestClient(app) as client:
        meta = client.get("/api/meta", headers=AUTH).json()
        assert set(meta["contexts"]) == {"100k", "300k", "600k"}
        assert meta["default_context"] == "300k"
        assert meta["plans"] == ["auto", "plan", "single"]
        # The new body fields must not be rejected by extra=forbid.
        response = client.post(
            "/ask",
            json={
                "question": "数据库有哪些数据？",
                "profile": "analyst",
                "qid": "schema",
                "context": "600k",
                "plan": "single",
            },
            headers=AUTH,
        )
    assert response.status_code == 200


class _TruncatingModel:
    """One gateway-cut turn, then a complete answer (or never)."""

    def __init__(self, *, always_truncated: bool = False) -> None:
        self.turns = 0
        self.caps: list[int | None] = []
        self._always = always_truncated

    def ask_turn(self, messages, tools, *, qid=None, max_tokens=None) -> Reply:
        self.turns += 1
        self.caps.append(max_tokens)
        if self._always or self.turns == 1:
            return Reply(text="", stop_reason="max_tokens")
        return Reply(text="最终答案 42")


def _agent(model, tmp_path: Path) -> Agent:
    return Agent(
        model,
        ToolRegistry(),
        SessionStore(tmp_path / "sessions"),
        budget=Budget(max_tokens=100_000, max_turns=24),
        grounding_enabled=False,
    )


def test_truncated_turn_is_not_exported_as_answered(tmp_path: Path) -> None:
    """An empty, cut-off turn used to become `answered` with final="".
    The agent must ask for a continuation and hand a real answer back."""
    model = _TruncatingModel()
    run = _agent(model, tmp_path).answer("问题", qid="q1", session_id="s1")
    assert run.stopped == "answered"
    assert run.final and "最终答案" in run.final
    assert model.turns == 2
    assert model.caps == [DEFAULT_TURN_OUTPUT_CEILING] * 2


def test_repeated_truncation_stops_cleanly(tmp_path: Path) -> None:
    model = _TruncatingModel(always_truncated=True)
    run = _agent(model, tmp_path).answer("问题", qid="q2", session_id="s2")
    assert run.stopped == "error"
    assert not run.final
    assert model.turns <= 4, "truncation retries must be bounded"


def test_turn_cap_tracks_the_session_budget() -> None:
    assert turn_output_cap(Budget(max_tokens=1000)) == 1000
    assert turn_output_cap(Budget(max_tokens=100_000)) == DEFAULT_TURN_OUTPUT_CEILING
    assert turn_output_cap(Budget(max_tokens=100_000), remaining=500) == 500
    assert turn_output_cap(Budget(max_tokens=100_000), remaining=0) == 1
    assert configured_turn_output_cap({}) == DEFAULT_TURN_OUTPUT_CEILING
    assert configured_turn_output_cap({"max_tokens": 4096}) == 4096
