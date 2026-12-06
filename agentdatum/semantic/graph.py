"""Relationship graph: a join path is found, not generated.

The manifest declares five relationships once. Read as a graph, models
are vertices and relationships are edges; a question that mentions a
measure on orders and a dimension on customers is then a reachability
question on that graph. Nothing about it is a language task. The model
says *what* it wants (ch07's intent contract); the solver says *how*
the tables connect, or refuses when the graph does not decide.

Two refusals are built into construction, both learned from silently
wrong joins: endpoints the manifest never declared, and two different
relationships between the same pair of models, which leave the solver
with no way to choose a correct ON clause. Both die here rather than
at query time with a plausible-looking result.

A relationship that loops back to its own model is allowed. It does
not connect two distinct vertices, so it stays out of ordinary path
search; `self_join_path` expands it on demand into aliased instances,
one hop per level, up to a declared depth. Arbitrary recursion
(recursive CTEs) remains outside the plan's expressive power, so the
depth is a checked limit rather than an unbounded walk.

Search is BFS for distances, then a walk over the shortest-path DAG for
every shortest path. Keeping those two steps apart is what makes
ambiguity observable: one shortest path is a fact, two equally short
ones are a question for a human. Distances also make cycles harmless —
a walk only follows an edge that increases the distance by one, so it
can never go around a loop.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

from agentdatum.semantic.model import Manifest
from agentdatum.semantic.plan import (
    ColumnRef,
    Direction,
    JoinCondition,
)

GraphErrorKind = Literal[
    "missing_model",
    "parallel_edges",
    "unknown_model",
    "path_explosion",
    "unknown_self_reference",
    "ambiguous_self_reference",
    "depth_exceeded",
]

# Two candidates already prove ambiguity; enumerating a combinatorial
# number of equally short paths would add no information and could
# stall a caller that only needs to be told to disambiguate.
_MAX_CANDIDATES = 16
_MAX_DEPTH = 32

# A self-reference is unrolled one aliased hop at a time. The cap is a
# declared expressive limit, not a performance guess: beyond it the
# query needs a recursive CTE, which this plan cannot represent.
SELF_JOIN_MAX_DEPTH = 4


class GraphError(ValueError):
    """A graph that cannot honestly answer a path query: the kind says
    which construction rule was broken, and the hint says what to edit
    in the manifest. Structured rather than a string so callers can
    branch on `kind` without parsing prose."""

    def __init__(self, kind: GraphErrorKind, message: str, hint: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class PathStep:
    """One directed hop. `source` is the model the walk leaves and
    `target` the one it reaches; on a reverse hop the declared key pair
    is flipped to keep `condition.left` on the source side. `fanout`
    records whether this hop can multiply the source's rows."""

    relationship: str
    source: str
    target: str
    conditions: tuple[JoinCondition, ...]
    cardinality: str
    direction: Direction
    fanout: bool

    def render(self) -> str:
        keys = " AND ".join(c.render() for c in self.conditions)
        return (
            f"{self.source}->{self.target} [{self.relationship} "
            f"{self.direction}/{self.cardinality}"
            f"{'/fanout' if self.fanout else ''}] ON {keys}"
        )


@dataclass(frozen=True)
class PathFound:
    steps: tuple[PathStep, ...] = ()
    kind: Literal["found"] = "found"


@dataclass(frozen=True)
class PathAmbiguous:
    """Both candidates are real and equally short. Picking the first
    one would turn a deterministic compiler into a hidden bet, so the
    paths travel up to the caller for a decision."""

    source: str = ""
    target: str = ""
    candidates: tuple[tuple[PathStep, ...], ...] = ()
    kind: Literal["ambiguous"] = "ambiguous"

    def render(self) -> str:
        lines = [
            f"从 {self.source} 到 {self.target} 有 {len(self.candidates)} 条等长路径："
        ]
        for i, path in enumerate(self.candidates, start=1):
            chain = " -> ".join([path[0].source, *(s.target for s in path)])
            lines.append(f"  {i}. {chain}")
            lines.append("     " + " | ".join(s.render() for s in path))
        return "\n".join(lines)


@dataclass(frozen=True)
class PathNotFound:
    source: str = ""
    target: str = ""
    reached: tuple[str, ...] = ()
    kind: Literal["not_found"] = "not_found"


PathResult = PathFound | PathAmbiguous | PathNotFound


def _fanout(cardinality: str, direction: Direction) -> bool:
    """Cardinality reads left-to-right in the manifest. Reversing a hop
    swaps 'many' and 'one', so a many_to_one walked backwards is the
    one-to-many direction that inflates row counts."""
    if cardinality == "one_to_one":
        return False
    if cardinality == "many_to_many":
        return True
    if cardinality == "one_to_many":
        return direction == "forward"
    return direction == "reverse"  # many_to_one


class RelationshipGraph:
    """An immutable adjacency list over the manifest's relationships.

    Every relationship contributes two directed steps, one in each
    direction, because a path may enter a model from either side. The
    graph is built once at assembly; `find_path` is a pure function of
    that graph and two names."""

    def __init__(self, manifest: Manifest) -> None:
        self._manifest = manifest
        self._names = tuple(m.name for m in manifest.models)
        known = set(self._names)
        adjacency: dict[str, list[PathStep]] = {name: [] for name in self._names}
        seen_pairs: dict[frozenset[str], str] = {}
        declared: list[str] = []
        self_refs: dict[str, str] = {}

        for rel in manifest.relationships:
            missing = [name for name in (rel.left, rel.right) if name not in known]
            if missing:
                raise GraphError(
                    "missing_model",
                    f"关系 {rel.name!r} 引用了未声明的模型 {missing}",
                    "先在 manifest 里声明模型，或改正关系的两端",
                )
            declared.append(rel.name)
            if rel.left == rel.right:
                # A self-reference is a legal declaration. It cannot
                # join two distinct vertices, so it stays out of the
                # adjacency list and is unrolled on demand instead.
                previous = self_refs.get(rel.left)
                if previous is not None:
                    raise GraphError(
                        "parallel_edges",
                        f"模型 {rel.left!r} 上有两条自引用关系"
                        f"（{previous!r} 与 {rel.name!r}）",
                        "合并为一条；求解器无法判断按哪条键展开层级",
                    )
                self_refs[rel.left] = rel.name
                continue
            pair = frozenset({rel.left, rel.right})
            previous = seen_pairs.get(pair)
            if previous is not None:
                raise GraphError(
                    "parallel_edges",
                    f"模型 {rel.left!r} 与 {rel.right!r} 之间有两条关系"
                    f"（{previous!r} 与 {rel.name!r}）",
                    "合并为一个关系；两条不同的连接键会让 join 条件无法由求解器决定",
                )
            seen_pairs[pair] = rel.name

            forward_keys = tuple(
                JoinCondition(
                    ColumnRef(rel.left, k.left), ColumnRef(rel.right, k.right)
                )
                for k in rel.join_keys
            )
            reverse_keys = tuple(
                JoinCondition(
                    ColumnRef(rel.right, k.right), ColumnRef(rel.left, k.left)
                )
                for k in rel.join_keys
            )
            adjacency[rel.left].append(
                PathStep(
                    rel.name,
                    rel.left,
                    rel.right,
                    forward_keys,
                    rel.cardinality,
                    "forward",
                    _fanout(rel.cardinality, "forward"),
                )
            )
            adjacency[rel.right].append(
                PathStep(
                    rel.name,
                    rel.right,
                    rel.left,
                    reverse_keys,
                    rel.cardinality,
                    "reverse",
                    _fanout(rel.cardinality, "reverse"),
                )
            )

        self._adj = {name: tuple(steps) for name, steps in adjacency.items()}
        self._declared = tuple(declared)
        self._self_refs = self_refs

    @property
    def nodes(self) -> tuple[str, ...]:
        return self._names

    @property
    def relationships(self) -> tuple[str, ...]:
        return self._declared

    @property
    def self_references(self) -> tuple[str, ...]:
        """Names of relationships whose two endpoints are one model."""
        return tuple(self._self_refs.values())

    def self_reference_for(self, model: str) -> str | None:
        return self._self_refs.get(model)

    def self_join_path(self, relationship: str, depth: int) -> tuple[PathStep, ...]:
        """Unroll a self-referencing relationship into `depth` joins.

        Each hop gets its own instance alias (`employees#0`,
        `employees#1`, ...), so a plan can address the manager's row and
        the employee's row separately. The aliases live in PathStep's
        source/target and in the bound column references, which is all
        a downstream unparser needs to emit a table alias.

        Depth is bounded: a variable number of levels is a recursive
        CTE, not a join chain, and the plan has no node for one.
        """
        if relationship not in self._self_refs.values():
            raise GraphError(
                "unknown_self_reference",
                f"关系 {relationship!r} 不是自引用关系",
                f"可用自引用关系：{'、'.join(self.self_references) or '（无）'}",
            )
        if not 1 <= depth <= SELF_JOIN_MAX_DEPTH:
            raise GraphError(
                "depth_exceeded",
                f"自连接深度 {depth} 超出 1..{SELF_JOIN_MAX_DEPTH}",
                "有界层级按跳数展开；任意深度的递归层级需要递归 CTE，本计划不表达",
            )
        rel = next(r for r in self._manifest.relationships if r.name == relationship)
        model = rel.left
        steps: list[PathStep] = []
        for level in range(depth):
            left_alias = f"{model}#{level}"
            right_alias = f"{model}#{level + 1}"
            keys = tuple(
                JoinCondition(
                    ColumnRef(left_alias, k.left), ColumnRef(right_alias, k.right)
                )
                for k in rel.join_keys
            )
            steps.append(
                PathStep(
                    relationship,
                    left_alias,
                    right_alias,
                    keys,
                    rel.cardinality,
                    "forward",
                    _fanout(rel.cardinality, "forward"),
                )
            )
        return tuple(steps)

    def steps(self, model: str) -> tuple[PathStep, ...]:
        if model not in self._adj:
            raise GraphError(
                "unknown_model",
                f"模型 {model!r} 不在关系图里",
                f"可用模型：{'、'.join(self._names)}",
            )
        return self._adj[model]

    def describe(self) -> str:
        lines = [
            f"manifest={self._manifest.name} models={len(self._names)} "
            f"relationships={len(self._declared)} "
            f"directed_steps={sum(len(v) for v in self._adj.values())} "
            f"cycle={self.has_cycle()}"
        ]
        for rel in self._manifest.relationships:
            keys = ", ".join(
                f"{rel.left}.{k.left}={rel.right}.{k.right}" for k in rel.join_keys
            )
            tag = " [self-reference]" if rel.left == rel.right else ""
            lines.append(f"  {rel.name}: {keys} ({rel.cardinality}){tag}")
        return "\n".join(lines)

    def has_cycle(self) -> bool:
        """Undirected cycle detection over declared relationships. A
        cycle does not break the BFS — it is exactly the shape that can
        produce two equally short paths, which `find_path` reports."""
        visited: set[str] = set()

        def walk(node: str, parent: str) -> bool:
            visited.add(node)
            for step in self._adj[node]:
                nxt = step.target
                if nxt == parent:
                    continue  # the reverse step of the edge we arrived on
                if nxt in visited or walk(nxt, node):
                    return True
            return False

        return any(node not in visited and walk(node, "") for node in self._names)

    def distances(self, source: str) -> dict[str, int]:
        """BFS distances from `source` to every reachable model, in
        discovery order. Kept separate from the path walk so the walk
        can follow only edges that increase the distance by one."""
        if source not in self._adj:
            return {}
        distance: dict[str, int] = {source: 0}
        queue: deque[str] = deque([source])
        while queue:
            node = queue.popleft()
            for step in self._adj[node]:
                if step.target not in distance:
                    distance[step.target] = distance[node] + 1
                    queue.append(step.target)
        return distance

    def find_path(self, source: str, target: str) -> PathResult:
        """All shortest paths from `source` to `target`, as a result
        with three honest shapes.

        BFS first assigns a distance to every reachable model. A second
        walk then follows only edges whose target distance is exactly
        one greater, so every route it collects is shortest by
        construction and no route can loop. One route is an answer, two
        or more are an ambiguity, none is a not-found that also reports
        what the search could reach."""
        if source not in self._adj:
            return PathNotFound(source=source, target=target)
        if target not in self._adj:
            # An out-of-contract name has no vertex; report the vertices
            # that do exist so the caller can see the whitelist.
            return PathNotFound(source=source, target=target, reached=self._names)
        if source == target:
            return PathFound()

        distance = self.distances(source)
        if target not in distance:
            return PathNotFound(
                source=source, target=target, reached=tuple(sorted(distance))
            )

        best = distance[target]
        found: set[tuple[PathStep, ...]] = set()

        def walk(node: str, steps: tuple[PathStep, ...]) -> None:
            if len(steps) > _MAX_DEPTH:
                raise GraphError(
                    "path_explosion",
                    f"从 {source!r} 到 {target!r} 的路径超过 {_MAX_DEPTH} 跳",
                    "缩短关系链或收窄契约；本章不展开长链",
                )
            if len(found) >= _MAX_CANDIDATES:
                return
            if node == target:
                found.add(steps)
                return
            for step in self._adj[node]:
                if distance.get(step.target) == distance[node] + 1:
                    if len(steps) + 1 <= best:
                        walk(step.target, steps + (step,))

        walk(source, ())
        ordered = sorted(
            found,
            key=lambda path: tuple((s.relationship, s.source, s.target) for s in path),
        )
        if not ordered:
            return PathNotFound(
                source=source, target=target, reached=tuple(sorted(distance))
            )
        if len(ordered) == 1:
            return PathFound(steps=ordered[0])
        return PathAmbiguous(source=source, target=target, candidates=tuple(ordered))


__all__ = [
    "GraphError",
    "GraphErrorKind",
    "PathAmbiguous",
    "PathFound",
    "PathNotFound",
    "PathResult",
    "PathStep",
    "RelationshipGraph",
]
