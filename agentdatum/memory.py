"""Memory: what one session learned, the next session starts with.

Compaction kept a long session coherent; it kept nothing between
sessions. The calibers a user confirmed last week — which month is the
churn base, what counts as active — lived in that session's log, and a
new session opens with none of them. Memory is the store those
clarifications land in when the session ends.

The design rests on one distinction: writing is cheap, retrieval is
the bottleneck. Anybody can append a line to a file; what makes the
line memory rather than storage is that the next question finds it. So
the store is a retrieval system first — the same coverage scorer the
glossary uses, plus a recency weight — and an entry that cannot be
found by the questions it was written for is, for answering purposes,
not there.

Four scopes, one visibility rule. An entry carries the scope it was
written at: session (visible only to the session that wrote it), task
(visible to sessions bound to the same task), project (visible to
every session of this repository — the file is diff-able, reviewable),
persistent (the same code over a user-level root, surviving a change
of project). Visibility is a filter, not a copy: nothing is moved
between scopes, and a session-tier entry is invisible the moment the
identity stops matching.

Writing is deliberately narrow. Only confirmed calibers (terms),
corrections that supersede them, operator-seeded facts, and
reflections over existing entries enter the store — the transcript
itself stays in the session log, which already keeps it. Corrections
invalidate by superseding, not by deletion: the superseded entry stays
in the file, and validity is derived from it, so the audit trail of a
changed caliber reads like the log it came from.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol

from agentdatum.context import tokenize
from agentdatum.errors import call_with_retry
from agentdatum.messages import Message
from agentdatum.model import AgentModel

# ---------------------------------------------------------------------------
# Entries and scopes
# ---------------------------------------------------------------------------

Kind = Literal["term", "correction", "fact", "reflection"]
_KINDS: tuple[Kind, ...] = ("term", "correction", "fact", "reflection")


class MemoryScope(Enum):
    """One axis: who may still see the entry. Lifecycle follows from the
    scope — a session-tier entry is dead the moment another session
    asks, which is enforcement enough at this scale."""

    session = "session"
    task = "task"
    project = "project"
    persistent = "persistent"


@dataclass(frozen=True)
class MemoryEntry:
    """One remembered statement, with the provenance that lets a reader
    discount it: who confirmed it, when, how certainly, and which
    entries it replaced."""

    id: str
    scope: MemoryScope
    kind: Kind
    content: str
    created_at: datetime
    source_session: str
    term: str | None = None  # the business word a term/correction fixes
    task: str | None = None  # the task label a task-scoped entry belongs to
    confidence: float = 1.0  # 1.0 = user-confirmed; derived entries carry less
    supersedes: tuple[str, ...] = ()  # entries this one replaces
    sources: tuple[str, ...] = ()  # entries a reflection was consolidated from

    def to_dict(self) -> dict:
        return {
            "record": "entry",
            "id": self.id,
            "scope": self.scope.value,
            "kind": self.kind,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
            "source_session": self.source_session,
            "term": self.term,
            "task": self.task,
            "confidence": self.confidence,
            "supersedes": list(self.supersedes),
            "sources": list(self.sources),
        }

    @classmethod
    def from_dict(cls, rec: dict) -> MemoryEntry:
        if rec.get("record") != "entry":
            raise ValueError(f"not an entry record: {rec.get('record')!r}")
        return cls(
            id=rec["id"],
            scope=MemoryScope(rec["scope"]),
            kind=rec["kind"],
            content=rec["content"],
            created_at=datetime.fromisoformat(rec["created_at"]),
            source_session=rec["source_session"],
            term=rec.get("term"),
            task=rec.get("task"),
            confidence=float(rec.get("confidence", 1.0)),
            supersedes=tuple(rec.get("supersedes", ())),
            sources=tuple(rec.get("sources", ())),
        )


@dataclass(frozen=True)
class ScoredMemory:
    """Why one entry ranked where it did: the coverage that admitted it,
    the recency that ordered it, and their product."""

    entry: MemoryEntry
    score: float
    relevance: float
    recency: float


def now_utc() -> datetime:
    return datetime.now(UTC)


def age_days(at: datetime, now: datetime) -> int:
    return max(0, (now - at).days)


def age_label(at: datetime, now: datetime) -> str:
    """今天 / 昨天 / N 天前 — a model reads 「12 天前」 as staleness;
    a raw ISO timestamp reads as fact. The label is the honest form."""
    days = age_days(at, now)
    if days == 0:
        return "今天"
    if days == 1:
        return "昨天"
    return f"{days} 天前"


_KIND_LABELS: dict[Kind, str] = {
    "term": "用户确认口径",
    "correction": "口径纠正",
    "fact": "数据事实",
    "reflection": "反思结论",
}


def render_entry(entry: MemoryEntry, *, now: datetime) -> str:
    """The text the context assembler supplies for one entry: the
    statement first, the provenance under it — kind, source session,
    age, confidence. A caliber the model cannot date or attribute is a
    caliber it cannot discount."""
    lines = [entry.content]
    bits = [f"{_KIND_LABELS[entry.kind]}", f"来源会话 {entry.source_session}"]
    bits.append(
        f"写于 {entry.created_at.date().isoformat()}，"
        f"{age_label(entry.created_at, now)}"
    )
    if entry.confidence < 1.0:
        bits.append(f"置信 {entry.confidence:g}")
    if entry.sources:
        bits.append(f"归纳自 {','.join(entry.sources)}")
    lines.append("（" + " | ".join(bits) + "）")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The store: one JSONL file, atomically replaced
# ---------------------------------------------------------------------------

COVERAGE_BAR = 0.5  # the glossary's alias rule, applied to memory terms
HALF_LIFE_DAYS = 30.0


class MemoryStore:
    """A JSONL file holding entries and invalidation records.

    The session log appends because every event is an independent
    fact; this file rewrites itself atomically (temp file in the same
    directory, then rename) because a mutation must never leave a
    half-written store behind. Superseded and invalidated entries stay
    in the file — validity is derived on load, so the audit trail of a
    changed caliber is the file itself.
    """

    def __init__(
        self,
        path: Path,
        *,
        half_life_days: float = HALF_LIFE_DAYS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._half_life = half_life_days
        self._clock = clock or now_utc
        self._entries: list[MemoryEntry] = []
        self._invalidated: dict[str, str] = {}  # id -> reason
        self._load()

    def now(self) -> datetime:
        """The store's clock — injectable so a demo or test can fix it
        and print the same numbers on every run."""
        return self._clock()

    # --- persistence -----------------------------------------------------

    def _load(self) -> None:
        if not self._path.exists():
            return
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            kind = rec.get("record")
            if kind == "entry":
                self._entries.append(MemoryEntry.from_dict(rec))
            elif kind == "invalidate":
                self._invalidated[rec["id"]] = rec.get("reason", "")
            else:
                # A record this code cannot fold must fail loudly, not
                # be silently dropped from the derived state.
                raise ValueError(f"unknown memory record: {kind!r}")

    def _flush(self) -> None:
        fd, tmp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=self._path.name, suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for entry in self._entries:
                    fh.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
                for mid, reason in self._invalidated.items():
                    fh.write(
                        json.dumps(
                            {"record": "invalidate", "id": mid, "reason": reason},
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            # os.replace is atomic within one filesystem; the temp file
            # was created in the target's directory for exactly that.
            os.replace(tmp_name, self._path)
        except BaseException:
            os.unlink(tmp_name)
            raise

    # --- reads ------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    def entries(self) -> list[MemoryEntry]:
        return list(self._entries)

    def superseded_ids(self) -> set[str]:
        return {sid for e in self._entries for sid in e.supersedes}

    def valid_entries(self) -> list[MemoryEntry]:
        # Superseding is a recorded fact, not a deletion: the flat rule
        # keeps a superseded entry invalid even if its corrector is
        # later invalidated — reviving an old caliber should be a new,
        # explicit clarification, never a side effect of removing one.
        dead = self.superseded_ids() | set(self._invalidated)
        return [e for e in self._entries if e.id not in dead]

    def _visible(
        self, entry: MemoryEntry, *, session_id: str | None, task: str | None
    ) -> bool:
        if entry.scope is MemoryScope.session:
            return entry.source_session == session_id
        if entry.scope is MemoryScope.task:
            return task is not None and entry.task == task
        return True  # project / persistent: identity-free

    def visible(
        self, *, session_id: str | None = None, task: str | None = None
    ) -> list[MemoryEntry]:
        """The identity filter, on its own — what a caller may see before
        any question is asked."""
        return [
            e
            for e in self.valid_entries()
            if self._visible(e, session_id=session_id, task=task)
        ]

    # --- scoring ----------------------------------------------------------

    @staticmethod
    def _coverage(question_grams: set[str], text: str) -> float:
        grams = set(tokenize(text))
        if not grams:
            return 0.0
        ratio = len(grams & question_grams) / len(grams)
        return ratio if ratio >= COVERAGE_BAR else 0.0

    def _relevance(self, question_grams: set[str], entry: MemoryEntry) -> float:
        """The glossary's rule, pointed at memory: the term name matches
        (one bigram, hit or miss), the content sentence almost never
        covers half of itself. A term entry is found by the word it
        fixes; a fact is found by whatever short handle it was given."""
        texts = [t for t in (entry.term, entry.content) if t]
        return max((self._coverage(question_grams, t) for t in texts), default=0.0)

    def _recency(self, entry: MemoryEntry, now: datetime) -> float:
        return 0.5 ** (age_days(entry.created_at, now) / self._half_life)

    def search(
        self,
        query: str,
        *,
        k: int = 5,
        scopes: tuple[MemoryScope, ...] | None = None,
        session_id: str | None = None,
        task: str | None = None,
        now: datetime | None = None,
    ) -> list[ScoredMemory]:
        """Coverage is the gate, recency is the order.

        An entry whose coverage sits below the bar scores zero no
        matter how fresh it is — a new irrelevant caliber is still
        irrelevant. Among the entries that pass, recency breaks the
        ties coverage leaves: two calibers for the same word, and the
        newer confirmation ranks first. Reflections ride the relevance
        of the entries they consolidate (the same ride a table sample
        takes on its parent schema block); a reflection whose sources
        are all gone falls back to matching on its own content.
        """
        now = now or self.now()
        qgrams = set(tokenize(query))
        pool = [
            e
            for e in self.valid_entries()
            if self._visible(e, session_id=session_id, task=task)
            and (scopes is None or e.scope in scopes)
        ]
        relevance: dict[str, float] = {}
        for e in pool:
            if e.kind != "reflection":
                relevance[e.id] = self._relevance(qgrams, e)
        for e in pool:
            if e.kind != "reflection":
                continue
            riding = [relevance[s] for s in e.sources if relevance.get(s, 0) > 0]
            relevance[e.id] = max(riding) if riding else self._relevance(qgrams, e)
        scored = [
            ScoredMemory(
                e,
                relevance[e.id] * self._recency(e, now),
                relevance[e.id],
                self._recency(e, now),
            )
            for e in pool
            if relevance[e.id] > 0
        ]
        scored.sort(key=lambda s: (-s.score, s.entry.id))
        return scored[:k]

    # --- writes -----------------------------------------------------------

    def _next_id(self) -> str:
        numbers = [int(e.id[1:]) for e in self._entries if e.id.startswith("m")]
        return f"m{max(numbers, default=0) + 1}"

    def write(
        self,
        *,
        scope: MemoryScope,
        kind: Kind,
        content: str,
        source_session: str,
        created_at: datetime | None = None,
        term: str | None = None,
        task: str | None = None,
        confidence: float = 1.0,
        supersedes: tuple[str, ...] = (),
        sources: tuple[str, ...] = (),
    ) -> MemoryEntry:
        """The one write path. It validates the narrow surface — four
        kinds, terms required where a term is what gets matched, no
        phantom supersede chains — then assigns the id and rewrites the
        file atomically."""
        if kind not in _KINDS:
            raise ValueError(f"unknown memory kind: {kind!r}")
        if kind in ("term", "correction") and not term:
            raise ValueError(f"kind {kind!r} fixes a term; term is required")
        if not content.strip():
            raise ValueError("content must not be empty")
        if not 0 < confidence <= 1:
            raise ValueError("confidence must be in (0, 1]")
        known = {e.id for e in self._entries}
        for sid in supersedes:
            if sid not in known:
                raise ValueError(f"cannot supersede unknown entry {sid!r}")
        if scope is MemoryScope.task and not task:
            raise ValueError("task-scoped entries need a task label")
        entry = MemoryEntry(
            id=self._next_id(),
            scope=scope,
            kind=kind,
            content=content.strip(),
            created_at=created_at or self._clock(),
            source_session=source_session,
            term=term,
            task=task if scope is MemoryScope.task else None,
            confidence=confidence,
            supersedes=tuple(supersedes),
            sources=tuple(sources),
        )
        self._entries.append(entry)
        self._flush()
        return entry

    def supersede(self, old_id: str, **kwargs) -> MemoryEntry:
        """The single-entry convenience around the entry-carried field:
        the new entry lists the old one, the old one stays in the file."""
        return self.write(supersedes=(old_id,), **kwargs)

    def invalidate(self, entry_id: str, reason: str = "") -> None:
        """Retire an entry by id. The record stays in the file — removal
        is a change of validity, not of history."""
        if entry_id not in {e.id for e in self._entries}:
            raise ValueError(f"unknown entry {entry_id!r}")
        self._invalidated[entry_id] = reason
        self._flush()


# ---------------------------------------------------------------------------
# Ingestion: the session log is the source, the store is the destination
# ---------------------------------------------------------------------------


def ingest_session(
    store: MemoryStore,
    events,
    *,
    session_id: str,
    scope: MemoryScope = MemoryScope.project,
    task: str | None = None,
    now: datetime | None = None,
) -> list[MemoryEntry]:
    """Fold a finished session's clarified_term events into the store.

    Only clarifications enter — the transcript, the tool calls, the
    intermediate results already have their permanent home in the
    session log, and copying them here would grow the store faster
    than any question could search it. Re-clarifying a term with new
    words is a correction: the new entry supersedes every valid entry
    for that term; re-clarifying it with the same words writes
    nothing, so ingesting the same session twice is free.
    """
    now = now or store.now()
    written: list[MemoryEntry] = []
    seen: set[tuple[str, str]] = set()
    for event in events:
        if event.kind != "clarified_term":
            continue
        term = event.payload["term"]
        fact = event.payload["fact"]
        if (term, fact) in seen:
            continue
        seen.add((term, fact))
        existing = [m for m in store.valid_entries() if m.term == term]
        if any(m.content == fact for m in existing):
            continue
        conflicting = tuple(m.id for m in existing if m.content != fact)
        written.append(
            store.write(
                scope=scope,
                kind="correction" if conflicting else "term",
                content=fact,
                term=term,
                task=task,
                source_session=session_id,
                created_at=now,
                supersedes=conflicting,
            )
        )
    return written


# ---------------------------------------------------------------------------
# Reflection: consolidation, not free generation
# ---------------------------------------------------------------------------

REFLECT_SYSTEM = (
    "你是记忆反思器。输入是一组业务口径与事实条目（带 id），做两件事：\n"
    "1. 归纳：把同一主题的条目合并为更高层的结论；结论里的每个事实都要能在"
    "来源条目里找到，不新增、不推断。\n"
    "2. 矛盾：发现互相冲突的条目，指出应失效的条目 id。\n"
    '输出 JSON：{"reflections": [{"content": "…", "sources": ["m1", …]}],'
    ' "conflicts": ["m3", …]}。sources 与 conflicts 只能使用输入里的 id；'
    "无把握输出空列表。"
)


@dataclass(frozen=True)
class ReflectionDraft:
    """One consolidation the summarizer proposes; the reflector checks
    it against the window before anything is written."""

    content: str
    sources: tuple[str, ...]
    conflicts: tuple[str, ...] = ()


class ReflectionSummarizer(Protocol):
    def reflect(self, window: list[MemoryEntry]) -> list[ReflectionDraft]: ...


def render_window(window: list[MemoryEntry]) -> str:
    lines = []
    for e in window:
        head = f"{e.id} [{e.kind}] {e.term or ''}".rstrip()
        lines.append(f"{head}: {e.content}")
    return "\n".join(lines)


def _parse_drafts(text: str) -> list[ReflectionDraft]:
    # Fences first: models like to wrap JSON in ```json even when told
    # not to, and the reflector's contract is the JSON, not the fence.
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.DOTALL)
    data = json.loads(body)
    drafts = []
    for item in data.get("reflections", []):
        drafts.append(
            ReflectionDraft(
                content=str(item.get("content", "")),
                sources=tuple(str(s) for s in item.get("sources", [])),
                conflicts=tuple(str(c) for c in item.get("conflicts", [])),
            )
        )
    for cid in data.get("conflicts", []):
        drafts.append(ReflectionDraft(content="", sources=(), conflicts=(str(cid),)))
    return drafts


class ModelReflectionSummarizer:
    """Reflection rides the same adapter as the loop — one transport,
    one credential, zero tools: the reflector reads entries, it does
    not query the database."""

    def __init__(self, model: AgentModel) -> None:
        self._model = model

    def reflect(self, window: list[MemoryEntry]) -> list[ReflectionDraft]:
        reply = call_with_retry(
            lambda: self._model.ask_turn(
                [
                    Message("system", text=REFLECT_SYSTEM),
                    Message("user", text=render_window(window)),
                ],
                [],
            )
        )
        return _parse_drafts(reply.text)


class ScriptedReflectionSummarizer:
    """Authored drafts served on every call — re-serving is the point:
    reflection idempotency is exactly the property under test."""

    def __init__(self, drafts: list[ReflectionDraft]) -> None:
        self._drafts = list(drafts)
        self.calls = 0

    def reflect(self, window: list[MemoryEntry]) -> list[ReflectionDraft]:
        self.calls += 1
        return list(self._drafts)


def reflection_key(content: str, sources: tuple[str, ...]) -> str:
    """Same window, same conclusion, same key: a reflection already on
    file is not written (or billed) again — the fold key's rule, on
    conclusions instead of turns."""
    blob = json.dumps([sorted(sources), content], ensure_ascii=False)
    return "reflect:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class ReflectionReport:
    written: tuple[MemoryEntry, ...]
    rejected: tuple[str, ...]
    invalidated: tuple[tuple[str, str], ...]
    skipped: tuple[str, ...]
    error: str | None


class Reflector:
    """Consolidate the newest entries of one scope into reflections.

    A draft is checked before it lands: its sources must exist in the
    window it claims to consolidate, and a draft with no sources is
    refused outright — an unsourced reflection is free generation, and
    free generation is how a memory store fills with conclusions
    nobody confirmed. Conflicts retire the losing entry through the
    store's normal invalidation, with the reflection as the reason.
    """

    def __init__(
        self,
        summarizer: ReflectionSummarizer,
        *,
        window: int = 8,
        confidence: float = 0.8,
    ) -> None:
        self._summarizer = summarizer
        self._window = window
        self._confidence = confidence

    def reflect(
        self,
        store: MemoryStore,
        *,
        scope: MemoryScope = MemoryScope.project,
        task: str | None = None,
        now: datetime | None = None,
    ) -> ReflectionReport:
        now = now or store.now()
        pool = [
            e
            for e in store.valid_entries()
            if e.scope is scope and (task is None or e.task == task)
        ]
        window_entries = sorted(pool, key=lambda e: (e.created_at, e.id))[
            -self._window :
        ]
        try:
            drafts = self._summarizer.reflect(window_entries)
        except Exception as exc:  # noqa: BLE001 — degrading to a no-op report
            reason = f"{type(exc).__name__}: {exc}"[:200]
            return ReflectionReport((), (), (), (), reason)
        known = {e.id for e in window_entries}
        existing_keys = {
            reflection_key(e.content, e.sources)
            for e in store.entries()
            if e.kind == "reflection"
        }
        written: list[MemoryEntry] = []
        rejected: list[str] = []
        skipped: list[str] = []
        invalidated: list[tuple[str, str]] = []
        for draft in drafts:
            unknown = [s for s in draft.sources if s not in known]
            if not draft.sources:
                rejected.append(f"no sources: {draft.content[:60]}")
                continue
            if unknown:
                rejected.append(f"unknown sources {unknown}: {draft.content[:60]}")
                continue
            if not draft.content.strip():
                if draft.conflicts:
                    for cid in draft.conflicts:
                        if cid in known and cid not in store._invalidated:
                            store.invalidate(cid, reason="反思判定矛盾（独立冲突项）")
                            invalidated.append((cid, "反思判定矛盾"))
                continue
            key = reflection_key(draft.content, draft.sources)
            if key in existing_keys:
                skipped.append(key)
                continue
            entry = store.write(
                scope=scope,
                kind="reflection",
                content=draft.content,
                source_session="reflector",
                created_at=now,
                task=task,
                confidence=self._confidence,
                sources=tuple(draft.sources),
            )
            existing_keys.add(key)
            written.append(entry)
            for cid in draft.conflicts:
                if cid in known and cid not in store._invalidated:
                    store.invalidate(cid, reason=f"反思 {entry.id} 判定矛盾")
                    invalidated.append((cid, f"反思 {entry.id} 判定矛盾"))
        return ReflectionReport(
            tuple(written), tuple(rejected), tuple(invalidated), tuple(skipped), None
        )


__all__ = [
    "COVERAGE_BAR",
    "HALF_LIFE_DAYS",
    "Kind",
    "MemoryEntry",
    "MemoryScope",
    "MemoryStore",
    "ModelReflectionSummarizer",
    "ReflectionDraft",
    "ReflectionReport",
    "ReflectionSummarizer",
    "Reflector",
    "ScriptedReflectionSummarizer",
    "age_days",
    "age_label",
    "ingest_session",
    "now_utc",
    "reflection_key",
    "render_entry",
    "render_window",
]
