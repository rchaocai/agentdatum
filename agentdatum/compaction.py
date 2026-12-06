"""Compaction: the working set shrinks, the log does not.

Long sessions grow the context linearly — every turn pays again for
every earlier turn. Compaction folds the turns that fell out of the
keep window into a summary, pins the calibers the user clarified, and
archives the originals. The log keeps every event; only the working
set that rides to the model is rewritten.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from agentdatum.context import Tokenizer, tokenize
from agentdatum.errors import call_with_retry
from agentdatum.messages import Message
from agentdatum.model import AgentModel, Usage, to_wire

# ---------------------------------------------------------------------------
# Metering: what the window actually holds
# ---------------------------------------------------------------------------

_CHARS_PER_TOKEN = 4  # the estimator of last resort, same yardstick as ch08


class TokenMeter:
    """Context size in tokens, counted on the wire form.

    The budget of ch08 meters cumulative spend; compaction cares about
    one request's size. Both count the same artifact — the wire JSON —
    so the two ledgers never disagree about what a turn costs.
    """

    def __init__(self, tokenizer: Tokenizer | None = None) -> None:
        self._tokenizer = tokenizer or Tokenizer()

    def count(self, messages: list[Message]) -> int:
        wire = json.dumps(to_wire(messages), ensure_ascii=False)
        return self._tokenizer.count(wire)


# ---------------------------------------------------------------------------
# Policy: when to fold, how much to keep, how deep to go
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompactionPolicy:
    """Four gates, each with one job.

    trigger — fold when the context passes this share of its limit.
    material — a fold must digest at least ``min_fold_turns`` complete
        turns; re-summarizing the previous summary alone is churn, not
        compaction.
    hysteresis — a fold should buy back a full dead band: it recurses
        (up to ``max_levels``, halving the keep window) until the
        context falls below ``rearm_ratio``. A fold that cannot get
        below the rearm line leaves the trigger latched off — the kept
        set itself is the problem, and the budget should say so.
    breaker — after ``max_failures`` consecutive failed summaries,
        compaction stands down for the rest of the session.
    """

    context_limit: int = 6000
    trigger_ratio: float = 0.7
    rearm_ratio: float = 0.5
    recent_k: int = 4
    min_fold_turns: int = 2
    max_summary_tokens: int = 250
    max_levels: int = 2
    max_failures: int = 3

    def __post_init__(self) -> None:
        if self.context_limit <= 0:
            raise ValueError("context_limit must be positive")
        if not 0 < self.rearm_ratio < self.trigger_ratio <= 1:
            raise ValueError("need 0 < rearm_ratio < trigger_ratio <= 1")
        if self.recent_k < 1:
            raise ValueError("recent_k must keep at least one turn")
        if self.min_fold_turns < 1 or self.max_levels < 1 or self.max_failures < 1:
            raise ValueError("min_fold_turns / max_levels / max_failures floor: 1")
        if self.max_summary_tokens <= 0:
            raise ValueError("max_summary_tokens must be positive")

    @property
    def trigger_tokens(self) -> int:
        return int(self.context_limit * self.trigger_ratio)

    @property
    def rearm_tokens(self) -> int:
        return int(self.context_limit * self.rearm_ratio)

    def should_compact(
        self,
        context_tokens: int,
        *,
        last_post: int | None = None,
        foldable_turns: int = 0,
        consecutive_failures: int = 0,
    ) -> bool:
        if consecutive_failures >= self.max_failures:
            return False
        if context_tokens < self.trigger_tokens:
            return False
        if foldable_turns < self.min_fold_turns:
            return False
        if last_post is not None and last_post >= self.rearm_tokens:
            return False
        return True


# ---------------------------------------------------------------------------
# Partition: turns are the unit of folding
# ---------------------------------------------------------------------------


def split_turns(messages: list[Message]) -> list[list[Message]]:
    """Split at user messages; a leading system message attaches to the
    turn that follows it. Tool calls never straddle a boundary, so every
    kept turn stays wire-valid on its own."""
    turns: list[list[Message]] = []
    current: list[Message] = []
    for m in messages:
        if m.kind == "user" and any(x.kind == "user" for x in current):
            turns.append(current)
            current = []
        current.append(m)
    if current:
        turns.append(current)
    return turns


def partition(
    messages: list[Message], *, recent_k: int
) -> tuple[list[Message], list[Message]]:
    """(foldable, kept): everything before the last ``recent_k`` turns
    folds; the newest system message survives even when its turn folds —
    it is the agent's standing instructions, not history."""
    turns = split_turns(messages)
    if recent_k >= len(turns):
        return [], list(messages)
    boundary = sum(len(t) for t in turns[: len(turns) - recent_k])
    foldable, kept = list(messages[:boundary]), list(messages[boundary:])
    sys_pos = max(
        (i for i, m in enumerate(messages) if m.kind == "system"), default=None
    )
    if sys_pos is not None and sys_pos < boundary:
        kept = [messages[sys_pos], *kept]
        foldable = foldable[:sys_pos] + foldable[sys_pos + 1 :]
    return foldable, kept


def render_marker(
    summary: str, pinned: tuple[str, ...], *, level: int, recent_k: int
) -> str:
    """The fold marker: what the model reads in place of the folded
    turns. Rebuilt verbatim from the event payload on replay."""
    header = (
        f"[会话压缩 L{level} | 保留最近 {recent_k} 轮"
        " | 以下为前文摘要，原文已归档可检索]"
    )
    lines = [header, summary.strip()]
    if pinned:
        lines.append("[钉住事实 | 不可折叠]")
        lines.extend(f"- {fact}" for fact in pinned)
    return "\n".join(lines)


def apply_fold(
    messages: list[Message],
    *,
    summary: str,
    pinned: tuple[str, ...],
    level: int,
    recent_k: int,
) -> list[Message]:
    """The shared fold path: the same function builds the new working
    set at runtime and rebuilds it on replay.

    The marker is a user message merged with the next turn's question —
    one user voice on the wire, and the marker becomes part of that
    turn: folding it later always folds it together with a real turn,
    never alone."""
    foldable, kept = partition(messages, recent_k=recent_k)
    if not foldable:
        return list(messages)
    marker = render_marker(summary, pinned, level=level, recent_k=recent_k)
    out: list[Message] = []
    rest = list(kept)
    if rest and rest[0].kind == "system":
        out.append(rest.pop(0))
    if rest and rest[0].kind == "user":
        merged = Message("user", text=marker + "\n\n" + (rest[0].text or ""))
        out.append(merged)
        rest = rest[1:]
    else:
        out.append(Message("user", text=marker))
    return out + rest


def render_for_summary(foldable: list[Message]) -> str:
    """A compact rendering of the folded turns for the summarizer: full
    user and assistant texts, tool calls as one-liners, tool results
    truncated — the schema matters to the summary, the 20-row dumps do
    not."""
    lines: list[str] = []
    for m in foldable:
        if m.kind == "system":
            continue  # standing instructions are not history to fold
        if m.kind in ("user", "assistant"):
            lines.append(f"[{'用户' if m.kind == 'user' else '助手'}] {m.text}")
        elif m.kind == "tool_call" and m.tool_call is not None:
            args = json.dumps(
                m.tool_call.args or {}, ensure_ascii=False, sort_keys=True
            )
            lines.append(f"[调用] {m.tool_call.name}({args[:160]})")
        elif m.kind == "tool_result" and m.tool_result is not None:
            lines.append(f"[结果] {(m.tool_result.output or '')[:160]}")
    return "\n".join(lines)


def fold_key(foldable: list[Message]) -> str:
    """A content hash of the fold region: the same region compacted
    twice yields the same key, and the stored summary is reused instead
    of billed again."""
    parts = [
        {
            "kind": m.kind,
            "text": m.text,
            "tool_call": asdict(m.tool_call) if m.tool_call else None,
            "tool_result": asdict(m.tool_result) if m.tool_result else None,
        }
        for m in foldable
    ]
    blob = json.dumps(parts, ensure_ascii=False, sort_keys=True)
    return "fold:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# The summarizer: an adapter, not a second model stack
# ---------------------------------------------------------------------------

SUMMARY_SYSTEM = (
    "你是会话压缩器。把一段多轮数据问答的前史压缩成摘要，供后续对话当作前情使用。"
    "输出分五节，节名固定：\n"
    "[任务] 用户在分析什么，目标是什么\n"
    "[口径] 已确认的业务定义与澄清，逐条原样保留，不得改写\n"
    "[结论] 已得出的数字结论及其口径，保留数值与查询要点\n"
    "[数据] 用过的表、列与注意到的数据事实（单位、大小写、空值）\n"
    "[未决] 提出过但尚未回答的问题\n"
    "要求：不编造，没把握的写「不详」；工具调用的中间过程只保留对结论有用的部分。"
)


class Summarizer(Protocol):
    """Folded text in, summary and its spend out."""

    def summarize(
        self, folded_text: str, *, max_tokens: int
    ) -> tuple[str, Usage | None]: ...  # pragma: no cover


class ModelSummarizer:
    """The summary rides the same adapter as the loop — one transport,
    one credential, one retry policy. Tool use stays at zero: the
    summarizer reads, it does not query."""

    def __init__(self, model: AgentModel) -> None:
        self._model = model

    def summarize(
        self, folded_text: str, *, max_tokens: int
    ) -> tuple[str, Usage | None]:
        prompt = (
            f"{folded_text}\n\n"
            f"把以上前史压缩为摘要，不超过 {max_tokens} 个 token，"
            "按系统提示的分节输出。"
        )
        reply = call_with_retry(
            lambda: self._model.ask_turn(
                [
                    Message("system", text=SUMMARY_SYSTEM),
                    Message("user", text=prompt),
                ],
                [],
            )
        )
        return reply.text, reply.usage


class ScriptedSummarizer:
    """Authored summaries served in file order — the mechanism track's
    stand-in for a live summarizer. It counts calls, so tests and the
    demo can prove reuse instead of asserting it."""

    def __init__(self, summaries: list[str]) -> None:
        self._summaries = list(summaries)
        self._cursor = 0
        self.calls = 0

    def summarize(
        self, folded_text: str, *, max_tokens: int
    ) -> tuple[str, Usage | None]:
        if self._cursor >= len(self._summaries):
            raise ValueError("scripted summaries exhausted: check the test fixtures")
        self.calls += 1
        text = self._summaries[self._cursor]
        self._cursor += 1
        estimate = Usage(
            input_tokens=len(folded_text) // _CHARS_PER_TOKEN,
            output_tokens=len(text) // _CHARS_PER_TOKEN,
        )
        return text, estimate


# ---------------------------------------------------------------------------
# The archive: folded, not lost
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchivedFold:
    """One fold's originals, retrievable by id or keyword."""

    archive_id: str
    session_id: str
    idempotency_key: str
    level: int
    folded_turns: int
    summary: str
    texts: tuple[str, ...] = field(default_factory=tuple)


class ArchiveStore:
    """A JSONL archive beside the session log. The log answers «what
    happened»; the archive answers «what exactly was folded» — the
    auditor's copy, outside the working set."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)

    def _path(self, session_id: str) -> Path:
        return self._root / f"{session_id}.jsonl"

    def write(
        self,
        session_id: str,
        *,
        idempotency_key: str,
        level: int,
        folded_turns: int,
        summary: str,
        foldable: list[Message],
    ) -> str:
        path = self._path(session_id)
        existing = sum(1 for _ in open(path, encoding="utf-8")) if path.exists() else 0
        record = {
            "archive_id": f"a{existing + 1}",
            "session_id": session_id,
            "idempotency_key": idempotency_key,
            "level": level,
            "folded_turns": folded_turns,
            "summary": summary,
            "messages": [
                {
                    "kind": m.kind,
                    "text": m.text,
                    "tool_call": asdict(m.tool_call) if m.tool_call else None,
                    "tool_result": asdict(m.tool_result) if m.tool_result else None,
                }
                for m in foldable
            ],
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record["archive_id"]

    def _records(self, session_id: str) -> list[dict]:
        path = self._path(session_id)
        if not path.exists():
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def get(self, session_id: str, archive_id: str) -> ArchivedFold | None:
        for rec in self._records(session_id):
            if rec["archive_id"] == archive_id:
                return self._fold(rec)
        return None

    def search(self, session_id: str, keyword: str) -> list[ArchivedFold]:
        """Bigram overlap on the folded texts — the same yardstick the
        glossary retriever uses, applied to history instead of specs."""
        want = set(tokenize(keyword))
        if not want:
            return []
        scored: list[tuple[int, ArchivedFold]] = []
        for rec in self._records(session_id):
            have: set[str] = set()
            for m in rec["messages"]:
                have |= set(tokenize(m.get("text") or ""))
                if m.get("tool_call"):
                    have |= set(tokenize(m["tool_call"].get("name") or ""))
            overlap = len(want & have)
            if overlap:
                scored.append((overlap, self._fold(rec)))
        return [fold for _, fold in sorted(scored, key=lambda p: -p[0])]

    @staticmethod
    def _fold(rec: dict) -> ArchivedFold:
        return ArchivedFold(
            archive_id=rec["archive_id"],
            session_id=rec["session_id"],
            idempotency_key=rec["idempotency_key"],
            level=rec["level"],
            folded_turns=rec["folded_turns"],
            summary=rec["summary"],
            texts=tuple(m.get("text") or "" for m in rec["messages"]),
        )


# ---------------------------------------------------------------------------
# The compactor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompactionResult:
    """Everything the compacted event needs, and nothing it can recompute."""

    messages: list[Message]
    summary: str | None
    pinned: tuple[str, ...]
    level: int
    recent_k: int
    pre_tokens: int
    post_tokens: int
    folded_turns: int
    folded_messages: int
    idempotency_key: str | None
    summary_id: str | None
    reused: bool
    failed: bool
    error: str | None
    usage: Usage | None


def scan_compactions(events) -> tuple[int | None, int]:
    """(last successful post_tokens, trailing consecutive failures) —
    both derived from the log, so a resumed process latches exactly
    like the one that wrote it."""
    last_post: int | None = None
    failures = 0
    for event in events:
        if event.kind != "compacted":
            continue
        if event.payload.get("failed"):
            failures += 1
        else:
            failures = 0
            post = event.payload.get("post_tokens")
            last_post = post if post is not None else last_post
    return last_post, failures


def compaction_payload(result: CompactionResult) -> dict:
    """The compacted event: the fold instruction the log carries. Replay
    rebuilds the working set from these fields alone."""
    return {
        "trigger": "threshold",
        "failed": result.failed,
        "error": result.error,
        "level": result.level,
        "recent_k": result.recent_k,
        "pre_tokens": result.pre_tokens,
        "post_tokens": result.post_tokens,
        "folded_turns": result.folded_turns,
        "folded_messages": result.folded_messages,
        "summary": result.summary,
        "pinned": list(result.pinned),
        "summary_id": result.summary_id,
        "idempotency_key": result.idempotency_key,
        "reused": result.reused,
        "summary_input_tokens": result.usage.input_tokens if result.usage else 0,
        "summary_output_tokens": result.usage.output_tokens if result.usage else 0,
    }


class Compactor:
    """Threshold-triggered folding with pinned facts, an archive, and an
    idempotence cache. Pure with respect to its inputs: given the same
    messages and the same summarizer answers, it folds the same way."""

    def __init__(
        self,
        policy: CompactionPolicy,
        summarizer: Summarizer,
        archive: ArchiveStore | None = None,
        *,
        tokenizer: Tokenizer | None = None,
    ) -> None:
        self.policy = policy
        self._summarizer = summarizer
        self._archive = archive
        self._meter = TokenMeter(tokenizer)
        self._cache: dict[str, str] = {}

    def context_tokens(self, messages: list[Message]) -> int:
        return self._meter.count(messages)

    def foldable_turns(self, messages: list[Message]) -> int:
        return max(0, len(split_turns(messages)) - self.policy.recent_k)

    def check(self, events, messages: list[Message]) -> bool:
        """Trigger + materiality + hysteresis + breaker, all read off
        the log — no latch state survives outside it."""
        last_post, failures = scan_compactions(events)
        return self.policy.should_compact(
            self.context_tokens(messages),
            last_post=last_post,
            foldable_turns=self.foldable_turns(messages),
            consecutive_failures=failures,
        )

    def compact(
        self,
        messages: list[Message],
        *,
        pinned: tuple[str, ...] = (),
        session_id: str = "session",
    ) -> CompactionResult:
        pre = self.context_tokens(messages)
        working = list(messages)
        window = self.policy.recent_k
        level = 0
        key: str | None = None
        summary = ""
        usage_in = usage_out = 0
        reused = False
        while True:
            if len(split_turns(working)) - window < self.policy.min_fold_turns:
                break  # not enough material at this window
            foldable, _kept = partition(working, recent_k=window)
            level += 1
            key = fold_key(foldable)
            if key in self._cache:
                summary, reused = self._cache[key], True
            else:
                folded_text = render_for_summary(foldable)
                try:
                    summary, usage = self._summarizer.summarize(
                        folded_text, max_tokens=self.policy.max_summary_tokens
                    )
                except Exception as exc:  # noqa: BLE001 — the fallback is the contract
                    return CompactionResult(
                        messages=list(messages),
                        summary=None,
                        pinned=tuple(pinned),
                        level=level,
                        recent_k=window,
                        pre_tokens=pre,
                        post_tokens=pre,
                        folded_turns=len(split_turns(working)) - window,
                        folded_messages=len(foldable),
                        idempotency_key=key,
                        summary_id=None,
                        reused=False,
                        failed=True,
                        error=f"{type(exc).__name__}: {exc}"[:200],
                        usage=None,
                    )
                self._cache[key] = summary
                reused = False
                if usage is not None:
                    usage_in += usage.input_tokens
                    usage_out += usage.output_tokens
                else:
                    usage_in += len(folded_text) // _CHARS_PER_TOKEN
                    usage_out += len(summary) // _CHARS_PER_TOKEN
            working = apply_fold(
                working, summary=summary, pinned=pinned, level=level, recent_k=window
            )
            post = self.context_tokens(working)
            if (
                post < self.policy.rearm_tokens
                or level >= self.policy.max_levels
                or window <= 1
            ):
                break
            window = max(1, window // 2)
        if level == 0:
            return CompactionResult(
                messages=list(messages),
                summary=None,
                pinned=tuple(pinned),
                level=0,
                recent_k=window,
                pre_tokens=pre,
                post_tokens=pre,
                folded_turns=0,
                folded_messages=0,
                idempotency_key=None,
                summary_id=None,
                reused=False,
                failed=False,
                error=None,
                usage=None,
            )
        # The archive holds the originals the final window no longer
        # keeps — recomputed on the input, not on the folded working set.
        folded_final, _kept_final = partition(messages, recent_k=window)
        summary_id = None
        if self._archive is not None and folded_final:
            summary_id = self._archive.write(
                session_id,
                idempotency_key=key or "",
                level=level,
                folded_turns=len(split_turns(messages)) - window,
                summary=summary,
                foldable=folded_final,
            )
        return CompactionResult(
            messages=working,
            summary=summary,
            pinned=tuple(pinned),
            level=level,
            recent_k=window,
            pre_tokens=pre,
            post_tokens=self.context_tokens(working),
            folded_turns=len(split_turns(messages)) - window,
            folded_messages=len(folded_final),
            idempotency_key=key,
            summary_id=summary_id,
            reused=reused,
            failed=False,
            error=None,
            usage=Usage(input_tokens=usage_in, output_tokens=usage_out),
        )
