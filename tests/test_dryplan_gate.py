"""The dry-plan gate's three calibers, directly asserted.

These construct the smallest manifest that exercises each rule, so a
failure names the rule, not the plumbing. The BIRD run of 2026-11-28
paid for these semantics: 26 refusals traced to assembly bugs and a
literal rule that refused ISO 8601 — every case below is the shape
that was wrongly refused then.
"""

from __future__ import annotations

from agentdatum.semantic.dryplan import DryPlanner, DryPolicy, TableStats
from agentdatum.semantic.graph import RelationshipGraph
from agentdatum.semantic.model import (
    Column,
    JoinKey,
    Manifest,
    Relationship,
    SemanticModel,
)


def _manifest() -> Manifest:
    models = (
        SemanticModel(
            "orders",
            "orders",
            (
                Column("id", "integer"),
                Column("cust_id", "integer"),
                Column("created_at", "timestamp"),
            ),
        ),
        SemanticModel(
            "customers",
            "customers",
            (
                Column("id", "integer"),
                Column("name", "varchar"),
                Column("signup_date", "date"),
            ),
        ),
        SemanticModel(
            "events",
            "events",
            (Column("event_id", "integer"), Column("session_id", "integer")),
        ),
    )
    rels = (
        Relationship(
            "orders__customers",
            "orders",
            "customers",
            (JoinKey("cust_id", "id"),),
            "many_to_one",
        ),
    )
    return Manifest(name="gate", models=models, relationships=rels)


def _planner(
    physical: frozenset[frozenset[str]] = frozenset(),
) -> DryPlanner:
    manifest = _manifest()
    base = DryPolicy()
    policy = DryPolicy(
        allowed_tables=frozenset({"orders", "customers", "events"})
        | base.allowed_tables,
        enum_domains=base.enum_domains,
        row_warning_threshold=base.row_warning_threshold,
        physical_join_pairs=physical,
    )
    return DryPlanner(manifest, policy, TableStats.empty(), RelationshipGraph(manifest))


def _kinds(report) -> list[str]:
    return [d.kind for d in report.diagnoses]


def test_iso_date_string_against_temporal_column_passes() -> None:
    """`created_at >= '2024-01-01'` is the spelling every engine and
    every golden SQL writes; the 2026-11-28 run refused it 12 times and
    its own hint (TIMESTAMP '...') is illegal SQLite — q1177 obeyed and
    scored 0 on a syntax error."""
    report = _planner().check(
        "SELECT customers.name FROM orders "
        "JOIN customers ON orders.cust_id = customers.id "
        "WHERE orders.created_at >= '2024-01-01'"
    )
    assert report.ok, report.render()
    report = _planner().check(
        "SELECT name FROM customers "
        "WHERE signup_date BETWEEN '2024-01-01' AND '2024-12-31'"
    )
    assert report.ok, report.render()
    # datetime form and the date-only form against a timestamp column
    report = _planner().check(
        "SELECT name FROM customers WHERE signup_date = '2024-01-01 00:00:00'"
    )
    assert report.ok, report.render()


def test_ambiguous_date_spelling_still_refused() -> None:
    """`24/08/2016` has no single reading; the gate must not bet on a
    locale. The hint must name a portable spelling, not a cast that
    fails on SQLite."""
    report = _planner().check(
        "SELECT name FROM customers WHERE signup_date = '24/08/2016'"
    )
    assert not report.ok
    assert "timestamp_literal" in _kinds(report)
    hint = report.diagnoses[0].hint
    assert "ISO 8601" in hint
    assert "TIMESTAMP" not in hint
    # prose dates are equally ambiguous
    report = _planner().check(
        "SELECT name FROM customers WHERE signup_date = 'Aug 2016'"
    )
    assert not report.ok and "timestamp_literal" in _kinds(report)


def test_join_on_declared_key_pair_passes() -> None:
    report = _planner().check(
        "SELECT customers.name FROM orders "
        "JOIN customers ON orders.cust_id = customers.id"
    )
    assert report.ok, report.render()
    assert report.soft_warnings == ()


def test_physical_key_pair_passes_without_manifest_relationship() -> None:
    """Parallel FKs (home and away team) are physical facts the graph
    cannot carry; the gate accepts them when the policy was given the
    physical set. BIRD q1074 was refused exactly here."""
    planner = _planner(
        physical=frozenset({frozenset({"events.session_id", "orders.id"})})
    )
    report = planner.check(
        "SELECT customers.name FROM events "
        "JOIN orders ON events.session_id = orders.id "
        "JOIN customers ON orders.cust_id = customers.id"
    )
    assert report.ok, report.render()


def test_contradicted_key_pair_still_refuses() -> None:
    """The pair orders/customers is declared; joining it on any other
    key pair contradicts the contract and must stay a refusal — this
    is the gate's real catch value, kept from the old behaviour."""
    report = _planner().check(
        "SELECT customers.name FROM orders JOIN customers ON orders.id = customers.id"
    )
    assert not report.ok
    assert "undeclared_join" in _kinds(report)


def test_silent_table_pair_warns_but_allows() -> None:
    """events/orders share no declared relationship: the gate's premise
    is absent, not contradicted. A refusal here would be enforcing a
    guess — the soft warning keeps the fact auditable instead
    (BIRD's transactions_1k, whose SQLite ships no FK at all)."""
    report = _planner().check(
        "SELECT customers.name FROM events "
        "JOIN orders ON events.event_id = orders.id "
        "JOIN customers ON orders.cust_id = customers.id"
    )
    assert report.ok, report.render()
    assert any("没有契约声明的关系" in w for w in report.soft_warnings)
    # the warning lands in the serialized payload an audit reads
    payload = report.to_dict()
    assert payload["ok"] is True
    assert any("没有契约声明的关系" in w for w in payload["warnings"])


def test_type_family_mismatch_on_a_declared_pair_still_refuses() -> None:
    report = _planner().check(
        "SELECT customers.name FROM orders "
        "JOIN customers ON orders.cust_id = customers.name"
    )
    assert not report.ok
    assert "undeclared_join" in _kinds(report)
    # the pair is declared, so this is a contradiction, not silence
    assert report.soft_warnings == ()


def test_table_alias_qualifier_resolves_to_its_table() -> None:
    """`FROM orders o` makes `o.cust_id` a reference to orders, not to
    an unknown owner. The 2026-11-28 gate refused every aliased
    statement — 72 of the 100 EX-correct raw SQLs, a refusal face
    larger than all the join-key cases combined."""
    report = _planner().check(
        "SELECT c.name FROM orders o JOIN customers c ON o.cust_id = c.id"
    )
    assert report.ok, report.render()
    # a qualifier the FROM never declared is still unknown
    report = _planner().check(
        "SELECT x.name FROM orders o JOIN customers c ON o.cust_id = c.id"
    )
    assert not report.ok
    assert "unknown_column" in _kinds(report)


def test_alias_star_projection_passes() -> None:
    """`t.*` has no column name to look up; the FROM already vouched
    for the table."""
    report = _planner().check("SELECT o.* FROM orders o WHERE o.cust_id = 1")
    assert report.ok, report.render()


def test_backquoted_identifier_parses() -> None:
    """SQLite/BIRD ship columns like `Charter School (Y/N)`; the DuckDB
    engine accepts the backquote spelling while the default parser
    reading does not. The parser must not be stricter than the engine."""
    report = _planner().check("SELECT o.`created_at` FROM orders o")
    assert report.ok, report.render()
