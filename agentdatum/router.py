"""Cost routing: which tier of model answers which question.

A service that answers heterogeneous traffic with one model pays for the
strongest question in every question. Routing by task class is the
visible half of that decision: the rules are data — a table with a name,
a pattern and a tier — so a misroute can be named, tested and reverted,
which a learned router cannot offer at this book's scale.

The classification vocabulary deliberately reuses the multi-step signals
the ch12 `RuleRouter` already owns: a question that names two quantities
to compare is a multi-step task wherever it is answered, and inventing a
second vocabulary would let the two routers disagree about the same
question. The tiers themselves are factories, not instances: a
`ScriptedModel` cursor advanced by two concurrent sessions would splice
two scripts into one trajectory, and an HTTP adapter holds a connection
pool whose lifetime belongs to the deployment, not to the router.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from agentdatum.model import AgentModel

Tier = Literal["weak", "strong"]

# The multi-step markers the ch12 rule router reacts to, quoted here so
# the two tables age together: editing one without the other is a silent
# disagreement between "needs a plan" and "needs the strong model".
_MULTI_STEP_MARKERS = (
    "对比",
    "相比",
    "排名",
    "占比",
    "走势",
    "细分",
    "拆分",
)

# Questions that only read shape, not numbers — a schema reading or a
# value-domain scan is one tool call on one table, which is exactly what
# the weak tier is for.
_READING_MARKERS = (
    "有哪些列",
    "取值",
    "说明",
    "探查",
    "什么单位",
)

_RULES: tuple[tuple[str, re.Pattern[str], Tier], ...] = (
    (
        "multi_step",
        re.compile("|".join(map(re.escape, _MULTI_STEP_MARKERS))),
        "strong",
    ),
    ("schema_reading", re.compile("|".join(map(re.escape, _READING_MARKERS))), "weak"),
)


@dataclass(frozen=True)
class RouteDecision:
    """One classified question. `rule` names the winning rule — or the
    default — so an audit row can say why a question paid for the tier
    it paid for, and a misroute is a diff against a named rule."""

    question: str
    task_class: str
    tier: Tier
    rule: str

    def render(self) -> str:
        return (
            f"  {self.task_class:<16} -> {self.tier:<6} by {self.rule}"
            f"  {self.question!r}"
        )


class CostRouter:
    """A fixed rule table; the safe default is the strong tier.

    A misroute has two directions with asymmetric costs: a simple
    question on the strong tier wastes money, a multi-step question on
    the weak tier loses the answer. Correctness is the default; cost is
    the optimisation.
    """

    def __init__(self) -> None:
        self._compiled = _RULES

    def classify(self, question: str) -> RouteDecision:
        for name, pattern, tier in self._compiled:
            if pattern.search(question):
                return RouteDecision(question, name, tier, name)
        return RouteDecision(question, "default", "strong", "safe_default")

    def route(self, question: str) -> Tier:
        return self.classify(question).tier

    def render(self, question: str) -> str:
        return self.classify(question).render()


@dataclass(frozen=True)
class ModelTiers:
    """Two tiers, each a factory. Building the adapter per request keeps
    a scripted cursor per session and an HTTP pool per worker lifetime a
    decision of the host, not a hidden singleton in the router."""

    weak: Callable[[], AgentModel]
    strong: Callable[[], AgentModel]
    names: Mapping[Tier, str]

    def build(self, tier: Tier) -> AgentModel:
        return (self.weak if tier == "weak" else self.strong)()


__all__ = [
    "CostRouter",
    "ModelTiers",
    "RouteDecision",
    "Tier",
]
