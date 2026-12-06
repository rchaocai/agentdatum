"""Schema linking as a tool: search_models over the same index the
brief uses.

What is guarded: rank() orders models by the retriever's own score;
the tool serves names plus one coverage line each — never full schema
text, so a few-hundred-model contract cannot blow the context through
the tool's own answer; a miss names every model instead of leaving the
caller guessing; and the registration is conditional on the index
existing — a face that lists a tool it cannot serve would be a
documented bypass waiting for a caller.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pytest

from agentdatum.connectors import get_connector
from agentdatum.context import _offline_hint_if_cached
from agentdatum.messages import ToolCall
from agentdatum.profiles import ROOT, _context_builder_for
from agentdatum.semantic.dryplan import TableStats
from agentdatum.semantic.model import load_manifest
from agentdatum.tools import (
    ToolRegistry,
    default_registry,
    search_models,
)

MANIFEST_PATH = ROOT / "fixtures" / "semantic" / "ch24.manifest.yaml"


@pytest.fixture()
def manifest():
    # load_manifest, not assemble_manifest: these tests guard retrieval
    # and the tool face, not the catalog gate — no live engine needed.
    return load_manifest(MANIFEST_PATH)


@pytest.fixture()
def builder(manifest):
    return _context_builder_for(manifest)


def test_namespaced_model_cache_enables_offline(monkeypatch, tmp_path) -> None:
    """A bare model name is resolved under sentence-transformers/ by the
    hub; a warm cache must still suppress remote HEAD retries."""
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    (tmp_path / "models--sentence-transformers--mini").mkdir(parents=True)
    _offline_hint_if_cached("mini")
    assert os.environ["HF_HUB_OFFLINE"] == "1"


def test_rank_orders_models_by_question_relevance(builder) -> None:
    """退款问题命中 refunds；薪资问题命中 hr_salary——检索按问题文本
    选模型，与 brief 注入用同一套打分。"""
    assert builder.rank("上个月退款金额是多少", k=3)[0] == "refunds"
    assert builder.rank("各部门薪资水平", k=3)[0] == "hr_salary"


def test_rank_caps_at_k(builder) -> None:
    assert len(builder.rank("订单 客户 退款 商品 明细", k=2)) == 2


def test_search_models_returns_pointers_not_full_schema(manifest, builder) -> None:
    text = search_models("退款原因有哪些", 5, manifest=manifest, builder=builder)
    assert "refunds" in text
    # 摘要是名字+列清单，不是整块 schema 文本：工具自己的答案必须
    # 是指针，完整口径由 get_schema(tables=[...]) 按需取。
    assert "语义模型" not in text
    assert "指标（表达式即口径" not in text
    assert "get_schema(tables=" in text


def test_search_models_miss_names_every_model(manifest, builder) -> None:
    text = search_models("量子纠缠", 5, manifest=manifest, builder=builder)
    assert "没有命中相关模型" in text
    for model in manifest.models:
        assert model.name in text


def test_search_models_refuses_without_index(manifest) -> None:
    with pytest.raises(Exception, match="没有装配检索索引"):
        search_models("退款", 5, manifest=manifest, builder=None)


def _registry(manifest, builder: object | None) -> ToolRegistry:
    conn = duckdb.connect()
    return default_registry(
        get_connector("duckdb", conn),
        manifest=manifest,
        table_stats=TableStats.empty(),
        builder=builder,
    )


def test_registry_registers_search_models_only_with_index(manifest, builder) -> None:
    names_with = {spec.name for spec in _registry(manifest, builder).specs()}
    names_without = {spec.name for spec in _registry(manifest, None).specs()}
    assert "search_models" in names_with
    assert "search_models" not in names_without


def test_registry_invoke_returns_ranked_models(manifest, builder) -> None:
    result = _registry(manifest, builder).invoke(
        ToolCall(id="t1", name="search_models", args={"question": "退款金额"})
    )
    assert result.ok
    assert "refunds" in result.output


def test_assembly_uses_hybrid_and_falls_back_to_bm25(manifest, monkeypatch) -> None:
    """装配侧接线守卫：向量可用时两路检索合并，缺依赖时只留 BM25。"""
    from agentdatum import profiles
    from agentdatum.context import BM25Retriever, HybridRetriever

    class StubRetriever:
        score_floor = 0.9

        def score(self, question: str, candidates: list[str]) -> list[float]:
            return [0.0] * len(candidates)

    monkeypatch.setattr(
        profiles, "_embedding_retriever_if_available", lambda: StubRetriever()
    )
    with_embedding = profiles._context_builder_for(manifest)
    retriever = with_embedding._retriever
    assert isinstance(retriever, HybridRetriever)
    assert isinstance(retriever._dense, StubRetriever)
    assert isinstance(retriever._lexical, BM25Retriever)
    assert retriever._dense_floor == profiles.SCHEMA_DENSE_FLOOR
    assert with_embedding._score_floor == 0.0

    monkeypatch.setattr(profiles, "_embedding_retriever_if_available", lambda: None)
    without_embedding = profiles._context_builder_for(manifest)
    assert isinstance(without_embedding._retriever, BM25Retriever)
    assert without_embedding._score_floor == 0.0


def test_hybrid_keeps_lexical_hits_ahead_of_dense_only_hits() -> None:
    """两路合并的排序守卫：精确命中排前面，同义命中排后面，两边都没
    命中就一条都不放进去——合并不能把噪声也一起放进来。"""
    from agentdatum.context import HybridRetriever

    class Static:
        def __init__(self, scores: list[float], floor: float = 0.0) -> None:
            self._scores = scores
            self.score_floor = floor

        def score(self, question: str, candidates: list[str]) -> list[float]:
            assert len(candidates) == len(self._scores)
            return list(self._scores)

    hybrid = HybridRetriever(
        Static([0.0, 2.0, 0.0]), Static([0.8, 0.1, 0.02]), dense_floor=0.24
    )
    scores = hybrid.score("q", ["a", "b", "c"])
    assert scores[1] > scores[0] > scores[2] == 0.0

    quiet = HybridRetriever(Static([0.0, 0.0]), Static([0.1, 0.02]))
    assert quiet.score("q", ["a", "b"]) == [0.0, 0.0]


def test_offline_hint_flips_only_when_model_is_cached(
    tmp_path: Path, monkeypatch
) -> None:
    """缓存守卫：权重在本地缓存时装配切 hub 离线（跳过远端 HEAD 校验），
    未缓存时保持在线让首次加载能下载；显式设置过的环境变量不被覆盖。"""
    from agentdatum.context import _offline_hint_if_cached

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)

    # 未缓存：不动环境。
    _offline_hint_if_cached("org/model")
    assert os.environ.get("HF_HUB_OFFLINE") is None

    # 缓存命中：置 1。
    (tmp_path / "hub" / "models--org--model").mkdir(parents=True)
    _offline_hint_if_cached("org/model")
    assert os.environ["HF_HUB_OFFLINE"] == "1"

    # 显式 0 是宿主的决定，不被提示覆盖。
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    _offline_hint_if_cached("org/model")
    assert os.environ["HF_HUB_OFFLINE"] == "0"
