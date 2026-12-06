"""Context is assembled, not piled.

The model does not see everything; it sees what was chosen. A question
arrives, candidates are scored against it, the survivors are fit to a
token budget and laid out by a position policy. Three decisions — what
to select, how much to keep, where to put it — and each is measurable.

Retrieval is injected. The production retriever is dense-vector
embedding (sentence-transformers); on a platform where torch has no
wheel the same interface falls back to BM25 lexical retrieval, so the
loop still runs without the embedding extra. Tests stay hermetic —
BM25 still works with no model and no network. Tokens are counted by a
real BPE tokenizer (cl100k_base, the proxy for Anthropic's unpublished
tokenizer), with a character fallback when the encoding data is
unavailable.

The glossary is a first-class source, not a prompt fragment: business
definitions live in a file, are diff-able, and link to the tables they
govern — the precursor to a semantic model.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import yaml

if TYPE_CHECKING:
    # Annotation-only: memory imports tokenize from this module, so the
    # import direction is one-way and runtime stays cycle-free.
    from agentdatum.memory import MemoryStore

CHARS_PER_TOKEN_FALLBACK = 4
_CJK = r"一-鿿"

Position = str  # "head" | "middle" | "tail"


def _fingerprint(text: str) -> str:
    """Context blocks are prose, not result sets, so they take the
    opaque-string branch of the trace's hash rule (strip, then digest).
    Keeping the same digest here lets a reader compare a declared block
    against the block that actually reached the system prompt."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ContextEntry:
    """One selected candidate: where it came from, what it says, how it
    scored, what it costs in tokens."""

    source: str  # "schema:orders" | "glossary:营收" | "sample:orders" | "fewshot:Q5"
    text: str
    score: float
    tokens: int


@dataclass(frozen=True)
class ContextBrief:
    """The assembled product: the text the model reads, the entries in
    placement order, the provenance list, and the per-position layout."""

    question: str
    text: str
    entries: list[ContextEntry]
    sources: list[str]
    layout: list[tuple[Position, str]]
    tokens: int


def tokenize(text: str) -> list[str]:
    """Chinese 2-grams plus lowercased English words. Single characters
    are too noisy; 2-grams catch 订单/退款/客户 while English words catch
    paid/refunds. Used by the lexical retriever and the glossary alias
    matcher (which needs overlap, not exact substring, so 新增客户 still
    hits 新增了多少客户)."""
    cleaned = re.sub(rf"[^\w{_CJK}]", " ", text)
    tokens: list[str] = []
    cjk_run = ""
    lat_run = ""

    def flush_cjk() -> None:
        nonlocal cjk_run
        if len(cjk_run) >= 2:
            tokens.extend(cjk_run[i : i + 2] for i in range(len(cjk_run) - 1))
        cjk_run = ""

    def flush_lat() -> None:
        nonlocal lat_run
        if lat_run:
            tokens.append(lat_run.lower())
        lat_run = ""

    for ch in cleaned:
        if re.match(rf"[{_CJK}]", ch):
            flush_lat()
            cjk_run += ch
        elif ch.isalnum():
            flush_cjk()
            lat_run += ch
        else:
            flush_cjk()
            flush_lat()
    flush_cjk()
    flush_lat()
    return tokens


class Tokenizer:
    """A real BPE tokenizer when its encoding is available; a character
    estimate when it is not. Both count what will be billed — one
    exactly, one approximately, and the difference is labeled."""

    def __init__(self) -> None:
        self._enc = None
        self._fallback = False
        try:
            import tiktoken  # noqa: PLC0415

            self._enc = tiktoken.get_encoding("cl100k_base")
        except Exception:
            self._fallback = True

    def count(self, text: str) -> int:
        if self._enc is not None:
            return len(self._enc.encode(text))
        return len(text) // CHARS_PER_TOKEN_FALLBACK

    @property
    def is_fallback(self) -> bool:
        return self._fallback


class Retriever(Protocol):
    """One station: score candidate texts against a question."""

    def score(self, question: str, candidates: list[str]) -> list[float]: ...


class BM25Retriever:
    """Okapi BM25 over the candidate corpus — the industrial lexical
    baseline (Lucene, Elasticsearch). Pure
    stdlib, hermetic, deterministic: tests run on it."""

    score_floor = 0.0  # any nonzero match is worth supplying

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self._k1 = k1
        self._b = b

    def score(self, question: str, candidates: list[str]) -> list[float]:
        docs = [tokenize(c) for c in candidates]
        n = len(docs)
        if n == 0:
            return []
        df = Counter()
        for d in docs:
            for t in set(d):
                df[t] += 1
        avgdl = sum(len(d) for d in docs) / n
        qterms = set(tokenize(question))
        scores: list[float] = []
        for d in docs:
            dl = len(d)
            freq = Counter(d)
            s = 0.0
            for t in qterms:
                if t not in freq:
                    continue
                # BM25+ IDF: never negative for common terms.
                idf = math.log((n - df[t] + 0.5) / (df[t] + 0.5) + 1)
                f = freq[t]
                denom = f + self._k1 * (1 - self._b + self._b * dl / (avgdl or 1))
                s += idf * (f * (self._k1 + 1)) / denom
            scores.append(s)
        return scores


class EmbeddingRetriever:
    """Dense-vector retrieval with sentence-transformers. Lazy import:
    the module imports without torch; only construction needs it. Cosine
    on L2-normalized embeddings, which reduces to a dot product."""

    score_floor = 0.35  # cosine relevance on short Chinese terms: the
    # relevant/irrelevant margin of the default model sits around 0.25
    # (noise) to 0.38 (relevant), so the bar lands between them. The
    # token budget remains the real selector; this only drops noise.

    def __init__(
        self, model_name: str = "paraphrase-multilingual-MiniLM-L12-v2"
    ) -> None:
        # Weights already in the local cache are immutable for a frozen
        # deployment, yet sentence-transformers still HEAD-checks the
        # remote on every load — on a machine without network access
        # that costs five retries of backoff per assembly before it
        # degrades to the cache anyway. When the snapshot exists locally,
        # flip hub offline before the (first) import reads the env; an
        # explicit HF_HUB_OFFLINE=0 from the host still wins.
        _offline_hint_if_cached(model_name)
        from sentence_transformers import SentenceTransformer  # noqa: PLC0415

        self._model = SentenceTransformer(model_name)

    def score(self, question: str, candidates: list[str]) -> list[float]:
        if not candidates:
            return []
        emb = self._model.encode(
            [question, *candidates], normalize_embeddings=True, show_progress_bar=False
        )
        q = emb[0]
        return [float(q @ c) for c in emb[1:]]


def _hf_cache_root() -> Path:
    """The hub cache root, resolved the way huggingface_hub resolves it:
    HF_HUB_CACHE overrides, HF_HOME shifts the base, otherwise the
    user cache. Duplicating the three-step lookup here keeps the
    offline hint honest without importing the hub in a runtime that
    may not have it."""
    if custom := os.environ.get("HF_HUB_CACHE"):
        return Path(custom)
    if home := os.environ.get("HF_HOME"):
        return Path(home) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _offline_hint_if_cached(model_name: str) -> None:
    """Cache present → hub offline; cache absent → stay online so the
    first load can still download. setdefault keeps an explicit host
    decision (either direction) authoritative over this hint."""
    # sentence-transformers resolves a bare short name such as
    # `paraphrase-multilingual-MiniLM-L12-v2` to
    # `sentence-transformers/<name>` before asking the hub, and the hub
    # cache uses that namespaced id. Check both spellings so a warm cache
    # really skips the remote HEAD checks.
    names = (
        {model_name}
        if "/" in model_name
        else {model_name, f"sentence-transformers/{model_name}"}
    )
    if any(
        (_hf_cache_root() / f"models--{name.replace('/', '--')}").is_dir()
        for name in names
    ):
        os.environ.setdefault("HF_HUB_OFFLINE", "1")


def _fill_band(
    out: list[float], idx: list[int], scores: list[float], *, lo: float, hi: float
) -> None:
    """Keep one channel's order, but move it into its own score band."""
    if not idx:
        return
    low, high = min(scores[i] for i in idx), max(scores[i] for i in idx)
    for i in idx:
        if high - low < 1e-9:
            out[i] = hi
        else:
            out[i] = lo + (hi - lo) * (scores[i] - low) / (high - low)


class HybridRetriever:
    """Lexical hits first, dense-only hits after them: one ranked list,
    two independent relevance bars.

    BM25 and cosine are not comparable — adding them raw lets whichever
    channel has the bigger numbers win. Each channel keeps its own
    survivors (BM25 > 0, cosine > dense_floor), normalized inside that
    channel and placed in a separate band. A model the question names
    outranks a merely similar one; a paraphrase with no lexical hit
    still reaches the pool instead of disappearing.
    """

    score_floor = 0.0  # each channel already applied its own bar

    def __init__(
        self,
        lexical: Retriever,
        dense: Retriever,
        *,
        dense_floor: float = 0.24,
    ) -> None:
        self._lexical = lexical
        self._dense = dense
        self._dense_floor = dense_floor

    def score(self, question: str, candidates: list[str]) -> list[float]:
        if not candidates:
            return []
        lexical = self._lexical.score(question, candidates)
        dense = self._dense.score(question, candidates)
        out = [0.0] * len(candidates)
        lex_idx = [
            i
            for i, s in enumerate(lexical)
            if s > getattr(self._lexical, "score_floor", 0.0)
        ]
        _fill_band(out, lex_idx, lexical, lo=0.5, hi=1.0)
        lex_set = set(lex_idx)
        dense_idx = [
            i for i, s in enumerate(dense) if s > self._dense_floor and i not in lex_set
        ]
        _fill_band(out, dense_idx, dense, lo=0.05, hi=0.3)
        return out


@lru_cache(maxsize=1)
def _embedding_retriever_if_available() -> EmbeddingRetriever | None:
    """One model per process: loading it costs seconds, the weights are
    immutable, and every assembled bundle wants the same index."""
    try:
        return EmbeddingRetriever()
    except Exception:
        return None


class ContextBuilder:
    """Score candidates against a question, expand through the glossary
    entity links, fit a token budget, and lay out by a position policy.

    Retrieval is injected; the default is the embedding retriever when
    its platform dependencies are present, BM25 otherwise. Memory, when
    a store is attached, is a source like the others — its hits compete
    for the same budget the schema and the glossary compete for.
    """

    def __init__(
        self,
        *,
        catalog: dict[str, str],
        glossary: dict[str, dict],
        synonyms: dict[str, str],
        table_keywords: dict[str, set[str] | list[str]],
        samples: dict[str, str] | None = None,
        fewshots: list[dict] | None = None,
        memory: MemoryStore | None = None,
        memory_k: int = 3,
        retriever: Retriever | None = None,
        tokenizer: Tokenizer | None = None,
        score_floor: float | None = None,
    ) -> None:
        self._catalog = catalog
        # The term name is its own canonical alias: a question that
        # names the term should match, whether or not it uses a synonym.
        self._glossary = {
            name: {**term, "aliases": [name, *term.get("aliases", [])]}
            for name, term in glossary.items()
        }
        self._memory = memory
        self._memory_k = memory_k
        self._synonyms = synonyms
        self._table_keywords = {t: set(k) for t, k in table_keywords.items()}
        self._samples = samples or {}
        self._fewshots = fewshots or []
        self._retriever = (
            retriever or _embedding_retriever_if_available() or BM25Retriever()
        )
        self._tokenizer = tokenizer or Tokenizer()
        # The floor is retriever-specific when not given: embeddings need
        # a cosine threshold (everything is somewhat similar), BM25 does
        # not (zero is a clean "matched nothing").
        self._score_floor = (
            score_floor
            if score_floor is not None
            else getattr(self._retriever, "score_floor", 0.0)
        )

    @classmethod
    def from_project(
        cls,
        glossary_path: Path,
        *,
        catalog: dict[str, str],
        samples: dict[str, str] | None = None,
        fewshots: list[dict] | None = None,
        memory: MemoryStore | None = None,
        memory_k: int = 3,
        retriever: Retriever | None = None,
        tokenizer: Tokenizer | None = None,
        score_floor: float | None = None,
    ) -> ContextBuilder:
        data = yaml.safe_load(glossary_path.read_text(encoding="utf-8"))
        return cls(
            catalog=catalog,
            glossary=data["terms"],
            synonyms=data["synonyms"],
            table_keywords=data["table_keywords"],
            samples=samples,
            fewshots=fewshots,
            memory=memory,
            memory_k=memory_k,
            retriever=retriever,
            tokenizer=tokenizer,
            score_floor=score_floor,
        )

    # --- candidate pool --------------------------------------------------

    def _candidate_pool(self, sources: tuple[str, ...]) -> list[tuple[str, str, str]]:
        """(source, scored_text, supplied_text) for each candidate.

        A candidate is matched on its metadata (name, aliases, keywords)
        and supplies its payload (the definition, the schema text, the
        SQL). Scoring the definition would let a common word like 本月
        match every time-related term; scoring the aliases does not.
        """
        pool: list[tuple[str, str, str]] = []
        if "schema" in sources:
            for table, text in self._catalog.items():
                kw = " ".join(sorted(self._table_keywords.get(table, set())))
                pool.append((f"schema:{table}", f"{table} {kw}", text))
        if "glossary" in sources:
            for name, term in self._glossary.items():
                # aliases[0] is the term name itself (prepended in
                # __init__), so skip it here to print it exactly once.
                aliases = " ".join(term["aliases"][1:])
                supplied = f"[{name}] 同义词：{aliases}\n{term['definition']}"
                pool.append((f"glossary:{name}", f"{name} {aliases}", supplied))
        if "samples" in sources:
            for table, text in self._samples.items():
                pool.append((f"sample:{table}", table, text))
        if "fewshot" in sources:
            for shot in self._fewshots:
                supplied = f"# {shot['question']}\n{shot['sql']}"
                pool.append((f"fewshot:{shot['qid']}", shot["question"], supplied))
        return pool

    # --- selection -------------------------------------------------------

    def candidates(
        self,
        question: str,
        *,
        sources: tuple[str, ...] = ("schema", "glossary", "memory"),
    ) -> list[ContextEntry]:
        """Score every candidate, by a strategy chosen per source type.

        Glossary terms ship with maintained aliases: an exact alias match is
        a high-precision signal, sharper than any embedding of a
        two-character term. Schema blocks and few-shot questions are
        free-form prose, where semantic similarity is the right signal.
        Memory entries carry their own score from the store — coverage
        against the term, discounted by age — and are searched in the
        identity-free tiers only: a session's own calibers reach it
        through the session log, not through the brief. Different
        sources, different indices: aliases, prose, and memory carry
        different match signals.
        """
        pool = self._candidate_pool(sources)
        # Batch the semantic candidates together so the retriever sees
        # one question and a list — one forward pass for the embedding
        # model, one corpus sweep for BM25.
        semantic_idx = [
            i
            for i, (src, _, _) in enumerate(pool)
            if not src.startswith(("glossary:", "sample:", "memory:"))
        ]
        sem_texts = [pool[i][1] for i in semantic_idx]
        sem_scores = self._retriever.score(question, sem_texts) if sem_texts else []
        scores: list[float] = [0.0] * len(pool)
        for j, i in enumerate(semantic_idx):
            scores[i] = sem_scores[j]
        if self._memory is not None and "memory" in sources:
            from agentdatum.memory import (  # noqa: PLC0415
                MemoryScope,
                render_entry,
            )

            # Memory is scored by its own store — the score encodes
            # coverage and age together, and neither is recomputable
            # from the text the builder sees.
            for hit in self._memory.search(
                question,
                k=self._memory_k,
                scopes=(MemoryScope.project, MemoryScope.persistent),
            ):
                pool.append(
                    (
                        f"memory:{hit.entry.id}",
                        hit.entry.term or hit.entry.content,
                        render_entry(hit.entry, now=self._memory.now()),
                    )
                )
                scores.append(hit.score)
        for i, (src, _, _) in enumerate(pool):
            if src.startswith("glossary:"):
                term = self._glossary.get(src.split(":", 1)[1], {})
                qtokens = set(tokenize(question))
                # An alias matches when at least half of its bigrams appear
                # in the question. The ratio keeps short terms alive (营收
                # is one bigram, hit or miss) and rejects family siblings
                # (新增客户 shares only 客户 with a 头部用户 question, 1/3
                # — below the bar). Overlap, not substring, so an
                # interrupting 了 does not break 新增了多少客户 (2/3).
                best = 0.0
                for alias in term.get("aliases", []):
                    grams = set(tokenize(alias))
                    if not grams:
                        continue
                    ratio = len(grams & qtokens) / len(grams)
                    best = max(best, ratio)
                scores[i] = best if best >= 0.5 else 0.0
            elif src.startswith("sample:"):
                # A sample rides its parent table's score: a sample of
                # `orders` is as relevant as the orders schema block.
                parent = f"schema:{src.split(':', 1)[1]}"
                parent_i = next((k for k, s in enumerate(pool) if s[0] == parent), None)
                if parent_i is not None:
                    scores[i] = scores[parent_i]
        ranked = sorted(
            (
                (src, supplied, sc)
                for (src, _, supplied), sc in zip(pool, scores, strict=True)
                # Memory passed its own coverage bar inside the store;
                # the retriever's floor would re-judge it with a metric
                # that knows nothing about age.
                if sc > self._score_floor or src.startswith("memory:")
            ),
            key=lambda t: (-t[2], t[0]),
        )
        entries = [
            ContextEntry(src, supplied, sc, self._tokenizer.count(supplied))
            for src, supplied, sc in ranked
        ]
        return self._expand_entities(entries)

    def _expand_entities(self, entries: list[ContextEntry]) -> list[ContextEntry]:
        """A selected glossary term (e.g. revenue) pulls in the tables its
        definition depends on (orders, refunds), at the term's score. This
        is what makes the glossary supply reach the tables (revenue pulls
        refunds even when refunds alone scored below the floor)."""
        existing = {e.source for e in entries}
        pulled: list[ContextEntry] = []
        for e in entries:
            if not e.source.startswith("glossary:"):
                continue
            term_name = e.source.split(":", 1)[1]
            term = self._glossary.get(term_name, {})
            for table in term.get("links", []):
                src = f"schema:{table}"
                if src in existing or any(p.source == src for p in pulled):
                    continue
                text = self._catalog.get(table, "")
                pulled.append(
                    ContextEntry(src, text, e.score, self._tokenizer.count(text))
                )
                existing.add(src)
        # Pulled tables ride at their term's score; keep stable order.
        return entries + pulled

    def select(
        self,
        question: str,
        *,
        sources: tuple[str, ...] = ("schema", "glossary", "memory"),
        token_budget: int = 1500,
    ) -> list[ContextEntry]:
        """Greedy fit by score, accounting for the assembled text — the
        `[source]` headers and joins are part of what the model reads, so
        they are part of what is billed. A candidate that does not fit is
        skipped, not truncated; smaller candidates later still get a
        chance."""
        chosen: list[ContextEntry] = []
        for entry in self.candidates(question, sources=sources):
            trial = chosen + [entry]
            text = "\n\n".join(f"[{e.source}]\n{e.text}" for e in trial)
            if chosen and self._tokenizer.count(text) > token_budget:
                continue
            chosen.append(entry)
        return chosen

    # --- assembly --------------------------------------------------------

    def assemble(
        self, entries: list[ContextEntry], *, position_policy: str = "head_tail"
    ) -> ContextBrief:
        if not entries:
            return ContextBrief("", "", [], [], [], 0)
        layout = self._layout(entries, position_policy)
        ordered = [self._find(entries, src) for _, src in layout]
        text = "\n\n".join(f"[{e.source}]\n{e.text}" for e in ordered)
        return ContextBrief(
            question="",
            text=text,
            entries=ordered,
            sources=[e.source for e in ordered],
            layout=layout,
            tokens=self._tokenizer.count(text),
        )

    def build(
        self,
        question: str,
        *,
        token_budget: int = 1500,
        sources: tuple[str, ...] = ("schema", "glossary", "memory"),
        position_policy: str = "head_tail",
    ) -> ContextBrief:
        brief = self.assemble(
            self.select(question, sources=sources, token_budget=token_budget),
            position_policy=position_policy,
        )
        return ContextBrief(
            question=question,
            text=brief.text,
            entries=brief.entries,
            sources=brief.sources,
            layout=brief.layout,
            tokens=brief.tokens,
        )

    def rank(
        self,
        question: str,
        *,
        k: int = 5,
        sources: tuple[str, ...] = ("schema",),
    ) -> list[str]:
        """The linking face: top-k schema candidates by retriever score.

        The brief answers "what should the model read before its first
        turn"; rank answers "which models does this question touch" —
        the same scoring, the same floor, but names instead of text, so
        a tool can hand the model a target list without re-ingesting
        every block. Memory is excluded by the default source set: a
        name list is an action plan, not an answer."""
        names: list[str] = []
        for entry in self.candidates(question, sources=sources):
            if not entry.source.startswith("schema:"):
                continue
            names.append(entry.source.split(":", 1)[1])
            if len(names) >= k:
                break
        return names

    def trace_facts(self, brief: ContextBrief, *, token_budget: int) -> dict:
        """The selection as a fact in the one log, not a second trace.

        The assembled text already rides inside the system prompt's
        message_added event, so the log holds the words the model read.
        What that event cannot answer is WHICH pieces were chosen, why
        they outranked the rest, and where each was placed. This records
        only that shape — sources, scores, costs, positions, and
        fingerprints — never a second copy of the text. A reader can
        then check each declared block against the system message the
        model actually received.
        """
        positions = {source: pos for pos, source in brief.layout}
        return {
            "gen_ai.operation.name": "retrieve",
            "token_budget": token_budget,
            "tokens": brief.tokens,
            "text_chars": len(brief.text),
            "text_hash": _fingerprint(brief.text),
            "retriever": type(self._retriever).__name__,
            "tokenizer": "chars" if self._tokenizer.is_fallback else "bpe",
            "score_floor": self._score_floor,
            "sources": list(brief.sources),
            "entries": [
                {
                    "source": entry.source,
                    "score": round(entry.score, 6),
                    "tokens": entry.tokens,
                    "position": positions.get(entry.source, "?"),
                    "chars": len(entry.text),
                    "hash": _fingerprint(entry.text),
                }
                for entry in brief.entries
            ],
        }

    def build_fixed(
        self, entries: list[ContextEntry], *, key_source: str, position: Position
    ) -> ContextBrief:
        """Place one designated entry at head/middle/tail, the rest around
        it — same content, same tokens, only the position differs. The
        utilization difference is a question for a real reader, not for
        this method: this assembles, it does not measure attention."""
        key = next(e for e in entries if e.source == key_source)
        rest = [e for e in entries if e.source != key_source]
        if position == "head":
            layout = (
                [("head", key.source)]
                + [("middle", e.source) for e in rest[:-1]]
                + ([("tail", rest[-1].source)] if rest else [])
            )
        elif position == "tail":
            layout = (
                ([("head", rest[0].source)] if rest else [])
                + [("middle", e.source) for e in rest[1:]]
                + [("tail", key.source)]
            )
        else:  # middle
            front = [("head", rest[0].source)] if rest else []
            mid = [("middle", key.source)] + [("middle", e.source) for e in rest[1:-1]]
            tail = [("tail", rest[-1].source)] if len(rest) > 1 else []
            layout = front + mid + tail
        ordered = [self._find(entries, src) for _, src in layout]
        text = "\n\n".join(f"[{e.source}]\n{e.text}" for e in ordered)
        return ContextBrief(
            question="",
            text=text,
            entries=ordered,
            sources=[e.source for e in ordered],
            layout=layout,
            tokens=self._tokenizer.count(text),
        )

    @staticmethod
    def _layout(entries: list[ContextEntry], policy: str) -> list[tuple[Position, str]]:
        sources = [e.source for e in entries]
        if len(sources) <= 2:
            slots = ["head"] + (["tail"] if len(sources) == 2 else [])
            return list(zip(slots, sources, strict=True))
        if policy == "natural":
            return [("head", sources[0])] + [("middle", s) for s in sources[1:]]
        # head_tail: entries arrive in score order, so the first takes the
        # head slot and the last takes the tail. Entity-linked tables are
        # appended at their term's score, which puts them at the tail.
        return (
            [("head", sources[0])]
            + [("middle", s) for s in sources[1:-1]]
            + [("tail", sources[-1])]
        )

    @staticmethod
    def _find(entries: list[ContextEntry], source: str) -> ContextEntry:
        return next(e for e in entries if e.source == source)


def load_glossary(path: Path) -> dict:
    """The glossary as a plain dict, for callers that need the raw map."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


__all__ = [
    "BM25Retriever",
    "CHARS_PER_TOKEN_FALLBACK",
    "ContextBrief",
    "ContextBuilder",
    "ContextEntry",
    "EmbeddingRetriever",
    "HybridRetriever",
    "Retriever",
    "Tokenizer",
    "load_glossary",
    "tokenize",
]
