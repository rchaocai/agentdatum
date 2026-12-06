"""The grounding boundary must ignore prose structure, not data numbers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentdatum.agent import SYSTEM_BODY, answer_body_for_grounding
from agentdatum.grounding import Claim, render_slots_for_delivery, verify_claims
from agentdatum.model import ResumableScriptedModel
from agentdatum.router import ModelTiers
from agentdatum.server import ServerConfig, create_app
from agentdatum.session import SessionStore

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ASK_FIXTURE = FIXTURES / "ask_answer.jsonl"
AUTH = {"X-API-Key": "dev-key"}


def test_ordered_list_markers_are_not_unsourced_numbers() -> None:
    answer = (
        "我是数据查询助手：\n\n"
        "1. **了解数据结构**：先确认口径。\n"
        "2. 执行查询：提交只读 SELECT。\n"
        "3. 探索性任务：可派子 agent。\n"
        "4. 遵守约束：不自行补数。\n"
    )
    verdict = verify_claims(answer, ())
    assert verdict.ok, verdict.unsourced


def test_bare_number_still_flagged() -> None:
    verdict = verify_claims("一共有 22 条订单。", ())
    assert not verdict.ok
    assert [item.token for item in verdict.unsourced] == ["22"]


def test_list_marker_does_not_hide_a_real_number() -> None:
    verdict = verify_claims("1. 一共有 22 条订单。", ())
    assert not verdict.ok
    assert [item.token for item in verdict.unsourced] == ["22"]


def test_delivered_answer_names_its_unsourced_numbers() -> None:
    verdict = verify_claims("合计 22 单，环比 3%。", ())
    delivered = verdict.render_delivered()
    assert "22、3%" in delivered.splitlines()[0]
    assert delivered.endswith("合计 22 单，环比 3%。")


def test_delivery_renders_known_slots_and_drops_unknown() -> None:
    claim = Claim("c1", "21", "21", 0, "order_count", "hash")
    assert (
        render_slots_for_delivery("首个 {c1} 单，另有 {c9}。", (claim,))
        == "首个 21 单，另有 。"
    )


def test_grounding_off_prompt_asks_for_literal_numbers() -> None:
    gated = answer_body_for_grounding(SYSTEM_BODY, True)
    ungated = answer_body_for_grounding(SYSTEM_BODY, False)
    assert "{c1}" in gated and "槽位编号" in gated
    assert "{c1}" not in ungated and "槽位编号" not in ungated
    assert "实际数值" in ungated
    # The no-fabrication anchor is shared by both answer faces.
    assert "不要自行相加、换算、取整或补写结果集里没有的数字" in ungated


# ---------------------------------------------------------------------------
# the answer boundary through the assembled service
# ---------------------------------------------------------------------------


@pytest.fixture()
def world(tmp_path: Path):
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            {"weak": ASK_FIXTURE.name, "strong": ASK_FIXTURE.name},
        ),
    )
    return create_app(config)


def ask(client: TestClient, qid: str, session: str, question: str):
    return client.post(
        "/ask",
        json={
            "question": question,
            "profile": "analyst",
            "qid": qid,
            "session_id": session,
        },
        headers=AUTH,
    )


def result_frame(text: str) -> dict:
    return next(
        json.loads(block[6:])
        for block in text.split("\n\n")
        if block.startswith("data: ") and '"result"' in block
    )


def event_kinds(app, session: str) -> list[str]:
    return [
        event.kind
        for event in SessionStore(app.state.rig.config.sessions_root)
        .load(session)
        .events
    ]


def test_answer_without_result_cells_skips_the_gate(world) -> None:
    app = world
    with TestClient(app) as client:
        response = ask(client, "schema", "skip-1", "数据库有哪些数据？")
    frame = result_frame(response.text)
    assert frame["stopped"] == "answered"
    assert "7 个模型" in frame["final"]
    kinds = event_kinds(app, "skip-1")
    assert "grounding_skipped" in kinds
    assert "grounding_failed" not in kinds


def test_exhausted_restatements_deliver_the_answer_with_a_warning(world) -> None:
    app = world
    with TestClient(app) as client:
        response = ask(client, "ungrounded", "ug-1", "各城市合计多少单？")
    frame = result_frame(response.text)
    assert frame["stopped"] == "ungrounded"
    assert frame["final"] is not None
    assert "未能溯源" in frame["final"]
    assert frame["final"].endswith("合计 22 单。")


def test_grounding_can_be_disabled_at_deployment(tmp_path: Path) -> None:
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        grounding=False,
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            {"weak": ASK_FIXTURE.name, "strong": ASK_FIXTURE.name},
        ),
    )
    app = create_app(config)
    with TestClient(app) as client:
        response = ask(client, "ungrounded", "ug-off-1", "各城市合计多少单？")
    frame = result_frame(response.text)
    assert frame["stopped"] == "answered"
    assert frame["final"] is not None
    assert "未能溯源" not in frame["final"]
    kinds = event_kinds(app, "ug-off-1")
    assert "grounding_failed" not in kinds
    assert "grounding_checked" not in kinds


def test_grounding_off_never_leaks_slot_tokens(tmp_path: Path) -> None:
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        grounding=False,
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            lambda: ResumableScriptedModel(ASK_FIXTURE),
            {"weak": ASK_FIXTURE.name, "strong": ASK_FIXTURE.name},
        ),
    )
    app = create_app(config)
    with TestClient(app) as client:
        response = ask(client, "offslot", "ug-off-slot-1", "各城市合计多少单？")
    frame = result_frame(response.text)
    assert frame["stopped"] == "answered"
    assert frame["final"] is not None
    assert "{c" not in frame["final"]
    assert any(char.isdigit() for char in frame["final"])


def test_ungrounded_session_can_be_continued(tmp_path: Path) -> None:
    # A follow-up replays the earlier turns, so the scripted model seeks
    # the new qid past those turns. Give "ok" enough turns to survive it.
    transcript = tmp_path / "ask_answer_extended.jsonl"
    lines = ASK_FIXTURE.read_text(encoding="utf-8").splitlines()
    extra_turn = json.dumps(
        {"type": "turn", "qid": "ok", "text": "已补充说明。"}, ensure_ascii=False
    )
    lines.extend(extra_turn for _ in range(2))
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    config = ServerConfig(
        api_keys={"dev-key": ("developer", "admin")},
        sessions_root=tmp_path / "sessions",
        state_root=tmp_path / "state",
        mcp="inprocess",
        tiers=ModelTiers(
            lambda: ResumableScriptedModel(transcript),
            lambda: ResumableScriptedModel(transcript),
            {"weak": transcript.name, "strong": transcript.name},
        ),
    )
    app = create_app(config)
    with TestClient(app) as client:
        first = ask(client, "ungrounded", "ug-follow-1", "各城市合计多少单？")
        assert result_frame(first.text)["stopped"] == "ungrounded"
        second = ask(client, "ok", "ug-follow-1", "再解释一下这份结果。")
    frame = result_frame(second.text)
    assert frame["stopped"] == "answered"
