"""Result sheets must outlive the result frame that first carried them.

A follow-up re-derives the transcript from the session log. Before the
result_tables event existed, the earlier answer came back without its
charts — the sheets lived only in the transient result frame of the
earlier run.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from agentdatum.model import ResumableScriptedModel
from agentdatum.router import ModelTiers
from agentdatum.server import ServerConfig, create_app
from agentdatum.session import SessionStore

ASK_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ask_answer.jsonl"
AUTH = {"X-API-Key": "dev-key"}
SESSION = "chart-followup-1"


def _frames(text: str) -> list[dict]:
    return [json.loads(b[6:]) for b in text.split("\n\n") if b.startswith("data: ")]


def test_result_tables_survive_followup_and_replay(tmp_path: Path) -> None:
    transcript = tmp_path / "ask_ext.jsonl"
    lines = ASK_FIXTURE.read_text(encoding="utf-8").splitlines()
    # The follow-up replays earlier turns before seeking its own qid, so
    # the scripted model needs extra turns for the second question.
    extra = json.dumps(
        {"type": "turn", "qid": "ok", "text": "已补充说明。"}, ensure_ascii=False
    )
    lines.extend(extra for _ in range(3))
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

    def ask(client: TestClient, question: str) -> list[dict]:
        response = client.post(
            "/ask",
            json={
                "question": question,
                "profile": "analyst",
                "qid": "ok",
                "session_id": SESSION,
            },
            headers=AUTH,
        )
        return _frames(response.text)

    with TestClient(app) as client:
        first = ask(client, "按城市给出订单数与序号。")
        original = next(f for f in first if f["type"] == "result")["tables"]
        assert original

        store = SessionStore(tmp_path / "sessions")
        persisted = [e for e in store.load(SESSION).events if e.kind == "result_tables"]
        assert len(persisted) == 1
        assert persisted[0].payload["tables"] == original
        # The annotation is a presentation record, not loop state.
        assert store.load(SESSION).replay().stopped == "answered"

        followup = ask(client, "再解释一下这份结果。")
        restored = [
            f for f in followup if f["type"] == "event" and f["kind"] == "result_tables"
        ]
        assert len(restored) == 1
        assert restored[0]["payload"]["tables"] == original

        replayed = _frames(client.get(f"/sessions/{SESSION}/events", headers=AUTH).text)
        assert [
            f["payload"]["tables"]
            for f in replayed
            if f["type"] == "event" and f["kind"] == "result_tables"
        ] == [original]
