"""Physical fan-out check for a compiled plan.

The compiler derives `Join.fanout` from the declared cardinality. A
declaration is only as good as the data behind it: a many_to_one
relationship whose "one" side actually repeats its key will multiply
rows just as a one_to_many would, and a plan that trusted the label
would produce an inflated SUM with a confident face.

This module asks DuckDB the one question that settles it — is the join
key on the target side unique? — and compares the answer with the
plan's label. It emits no business query and no result set: a count of
non-null keys and a count of distinct keys on a single table. The plan
stays a blueprint; this is a physical check of the blueprint's premise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from agentdatum.semantic.model import Manifest
from agentdatum.semantic.plan import LogicalPlan

if TYPE_CHECKING:
    import duckdb

# Identifiers come from a validated manifest, but a count query is still
# assembled as text; gate them here so a malformed contract cannot turn
# into an executable surprise.
_IDENT = re.compile(r"^[A-Za-z_]\w*$")


@dataclass(frozen=True)
class HopProbe:
    """One join hop, declared versus observed. `observed_fanout` is the
    physical fact: a repeated target key means one source row can match
    more than one target row."""

    relationship: str
    target: str
    key: str
    non_null_keys: int
    distinct_keys: int
    declared_fanout: bool
    observed_fanout: bool

    @property
    def agrees(self) -> bool:
        return self.declared_fanout == self.observed_fanout

    @property
    def growth(self) -> float:
        """Average multiplicity of the target key. 1.0 means no fan-out."""
        if self.distinct_keys == 0:
            return 0.0
        return self.non_null_keys / self.distinct_keys

    def render(self) -> str:
        return (
            f"{self.relationship} {self.target}.{self.key}: "
            f"rows={self.non_null_keys} distinct={self.distinct_keys} "
            f"growth={self.growth:.2f} declared={self.declared_fanout} "
            f"observed={self.observed_fanout} agree={self.agrees}"
        )


def probe_joins(
    conn: duckdb.DuckDBPyConnection,
    manifest: Manifest,
    plan: LogicalPlan,
) -> tuple[HopProbe, ...]:
    """Check every hop's target-side key against the live tables."""
    probes: list[HopProbe] = []
    for join in plan.joins:
        if not join.conditions:
            continue
        # condition.right belongs to step.target, i.e. the model the walk
        # entered. Its key is the one whose uniqueness decides fan-out.
        column = join.conditions[0].right.column
        model = manifest.model(join.right)
        if (
            model is None
            or not _IDENT.match(column)
            or not _IDENT.match(model.table_reference)
        ):
            continue
        rows, distinct = conn.execute(
            f"SELECT count({column}), count(DISTINCT {column}) "
            f"FROM {model.table_reference}"
        ).fetchone()
        non_null, unique = int(rows), int(distinct)
        probes.append(
            HopProbe(
                relationship=join.relationship,
                target=join.right,
                key=column,
                non_null_keys=non_null,
                distinct_keys=unique,
                declared_fanout=join.fanout,
                observed_fanout=unique < non_null,
            )
        )
    return tuple(probes)


def render_probes(probes: tuple[HopProbe, ...]) -> str:
    if not probes:
        return "  (no joins: single-model plan, no fan-out to check)"
    return "\n".join("  " + p.render() for p in probes)


__all__ = ["HopProbe", "probe_joins", "render_probes"]
