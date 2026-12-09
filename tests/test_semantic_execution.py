"""The four SQLite execution-path failures the BIRD 2026-11-30 run paid for.

Every case is the smallest shape that used to break: a reserved-word model
name, a mixed-case physical table, a lowercased column address and the
wrong physical catalog. The point is to keep the execution exit honest —
the semantic front end binds and exports, SQLite executes, and a model
written against the contract must reach a real row.
"""

from __future__ import annotations

from pathlib import Path

from agentdatum.connectors import get_connector
from agentdatum.semantic.dflane import (
    DualLanePool,
    canonicalize_case,
    normalize_dialect_expressions,
)
from agentdatum.semantic.dfview import build_views, sql_identifier
from agentdatum.semantic.model import Column, Manifest, SemanticModel
from agentdatum.semantic.policy import Subject
from agentdatum.semantic.pushdown import TARGET_DIALECTS
from agentdatum.tools import get_schema

ROOT = Path(__file__).resolve().parent.parent


def _manifest() -> Manifest:
    return Manifest(
        name="sqlite_exit",
        models=(
            SemanticModel(
                "Order",
                "Order",
                (Column("OrderID", "integer"), Column("Amount", "integer")),
            ),
            SemanticModel("client", "client", (Column("client_id", "integer"),)),
            SemanticModel(
                "yearmonth",
                "yearmonth",
                (Column("CustomerID", "varchar"),),
            ),
        ),
        relationships=(),
        metrics=(),
    )


def test_sqlite_is_a_live_pushdown_dialect() -> None:
    assert "sqlite" in TARGET_DIALECTS
    dialect = sql_identifier("order")
    assert dialect.sql() == '"order"'
    assert sql_identifier("client").sql() == "client"


def test_reserved_and_mixed_case_names_are_quoted_in_views() -> None:
    manifest = _manifest()
    views = build_views(manifest, Subject("admin"))
    assert views.ok
    order_view = next(v for v in views.views if v.name == "Order")
    assert '"__physical_Order"' in order_view.sql
    assert '"Order"."OrderID"' in order_view.sql


def test_lowercased_column_address_is_canonicalized() -> None:
    manifest = _manifest()
    views = build_views(manifest, Subject("admin"))
    sql = "SELECT Order.orderid FROM Order"
    canonical = canonicalize_case(sql, views)
    assert '"OrderID"' in canonical
    assert "Order.orderid" not in canonical
    # A table alias still names the view's columns.
    aliased = "SELECT f.customerid FROM yearmonth AS f"
    canonical = canonicalize_case(aliased, views)
    assert 'f."CustomerID"' in canonical
    # Correct case is not enough when the name is bare: DataFusion would
    # still normalize `f.CustomerID` to `f.customerid`.
    assert 'f."CustomerID"' in canonicalize_case(
        "SELECT f.CustomerID FROM yearmonth AS f", views
    )
    # A CTE alias is not a view column and must be left alone.
    cte = "WITH t AS (SELECT Order.orderid FROM Order) SELECT t.orderid FROM t"
    assert "t.orderid" in canonicalize_case(cte, views)


def test_sqlite_export_and_execution_roundtrip() -> None:
    """The full path: bind a contract query, render SQLite, execute it."""
    import sqlite3
    import tempfile

    tmp = Path(tempfile.mkdtemp()) / "exit.sqlite"
    conn = sqlite3.connect(tmp)
    conn.execute('CREATE TABLE "Order" ("OrderID" INTEGER, "Amount" INTEGER)')
    conn.execute('INSERT INTO "Order" VALUES (1, 40), (2, 60)')
    conn.commit()

    connector = get_connector("sqlite", None, sqlite_path=tmp)
    manifest = _manifest()
    session = DualLanePool(connector, manifest).session(Subject("admin"))
    bound, batch = session.run(
        'SELECT Order."Amount" FROM Order WHERE Order."OrderID" = 2', row_cap=5
    )
    assert batch.rows == ((60,),)
    exported = session.unparse(bound.sql)
    assert exported.dialect == "sqlite"
    assert 'FROM "Order"' in exported.sql


def test_sqlite_connector_is_usable_from_a_tool_worker_thread() -> None:
    """Assembly creates the connection; agent tools execute on workers."""
    import sqlite3
    import tempfile
    from concurrent.futures import ThreadPoolExecutor

    tmp = Path(tempfile.mkdtemp()) / "threaded.sqlite"
    conn = sqlite3.connect(tmp)
    conn.execute("CREATE TABLE t (v INTEGER)")
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()
    conn.close()

    connector = get_connector("sqlite", None, sqlite_path=tmp)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: connector.execute("SELECT v FROM t"), range(4))
            )
        assert [result.rows for result in results] == [((7,),)] * 4
    finally:
        connector.close()


def test_lowercase_column_through_table_alias_reaches_sqlite() -> None:
    """The exact BIRD shape: `f.cdscode` must bind and export, not be
    rejected at the second bind inside unparse()."""
    import sqlite3
    import tempfile

    tmp = Path(tempfile.mkdtemp()) / "alias.sqlite"
    conn = sqlite3.connect(tmp)
    conn.execute('CREATE TABLE yearmonth ("CustomerID" TEXT)')
    conn.execute("INSERT INTO yearmonth VALUES ('A'), ('B')")
    conn.commit()
    conn.close()

    connector = get_connector("sqlite", None, sqlite_path=tmp)
    try:
        session = DualLanePool(connector, _manifest()).session(Subject("admin"))
        _, batch = session.run(
            "SELECT f.customerid FROM yearmonth AS f WHERE f.customerid = 'A'",
            row_cap=5,
        )
        assert batch.rows == (("A",),)
    finally:
        connector.close()


def test_unqualified_column_in_single_source_scope_is_resolved() -> None:
    """A bare name in a one-view scope binds to that view's policy address;
    an ambiguous bare name across a join is still refused."""
    import sqlite3
    import tempfile

    manifest = Manifest(
        name="bare",
        models=(
            SemanticModel(
                "sales",
                "sales",
                (Column("Amount", "integer"), Column("Tag", "varchar")),
            ),
            SemanticModel("labels", "labels", (Column("Name", "varchar"),)),
        ),
        relationships=(),
        metrics=(),
    )
    tmp = Path(tempfile.mkdtemp()) / "bare.sqlite"
    conn = sqlite3.connect(tmp)
    conn.execute('CREATE TABLE sales ("Amount" INTEGER, "Tag" TEXT)')
    conn.execute("INSERT INTO sales VALUES (40, 'x')")
    conn.commit()
    conn.close()

    connector = get_connector("sqlite", None, sqlite_path=tmp)
    try:
        session = DualLanePool(connector, manifest).session(Subject("admin"))
        # `Amount` is unqualified but sales is the only source.
        _, batch = session.run("SELECT Amount FROM sales", row_cap=5)
        assert batch.rows == ((40,),)
        # Two sources with a bare name must stay refused.
        from agentdatum.semantic.dflane import SemanticSQLError

        try:
            session.run("SELECT Amount FROM sales JOIN labels ON 1=1", row_cap=5)
        except SemanticSQLError as exc:
            assert exc.kind == "unqualified_column"
        else:
            raise AssertionError("ambiguous bare column was not refused")
    finally:
        connector.close()


def test_output_alias_cannot_shadow_a_denied_column() -> None:
    """A SELECT-list spelling is a real column even when an output alias
    in the same SELECT shares its name. Only ORDER/GROUP/HAVING references
    may resolve to an alias and skip the policy door."""
    from agentdatum.semantic.dflane import SemanticSQLError, check_references
    from agentdatum.semantic.dfview import ViewSet
    from agentdatum.semantic.policy import Subject

    manifest = Manifest(
        name="shadow",
        models=(
            SemanticModel(
                "users", "users", (Column("id", "integer"), Column("secret", "varchar"))
            ),
        ),
        relationships=(),
        metrics=(),
    )
    views = build_views(manifest, Subject("admin"))

    class Denied(ViewSet):
        def denied_columns(self) -> frozenset[str]:  # type: ignore[override]
            return frozenset({"users.secret"})

    gated = Denied(views.subject, views.views, views.blocked, views.denials)
    # The projection's `secret` is a real denied column; the alias must not
    # launder it.
    try:
        check_references("SELECT id AS secret, secret FROM users", gated)
    except SemanticSQLError as exc:
        assert exc.kind == "column_denied"
    else:
        raise AssertionError("output alias shadowed a denied column")
    # A genuine ORDER BY alias reference still passes.
    check_references("SELECT id, COUNT(*) AS cnt FROM users ORDER BY cnt", gated)


def test_cte_projected_column_keeps_contract_case() -> None:
    """`y.customerid` from a CTE that selects CustomerID must be quoted."""
    manifest = _manifest()
    views = build_views(manifest, Subject("admin"))
    sql = "WITH y AS (SELECT CustomerID FROM yearmonth) SELECT y.customerid FROM y"
    canonical = canonicalize_case(sql, views)
    assert 'y."CustomerID"' in canonical


def test_boolean_sum_is_dialect_neutral() -> None:
    assert "CASE WHEN" in normalize_dialect_expressions("SELECT SUM(a = b) AS n FROM t")
    # SUM over a plain column needs no rewrite.
    assert "CASE WHEN" not in normalize_dialect_expressions("SELECT SUM(x) FROM t")


def test_date_columns_are_bindable_for_string_functions() -> None:
    """Contract date/timestamp families map to a text-affine shell type,
    so substr(dob, 1, 4) binds without a per-column CAST heuristic."""
    from agentdatum.semantic.catalog import contract_ddl

    model = SemanticModel(
        "people",
        "people",
        (Column("dob", "date"), Column("seen", "timestamp"), Column("age", "integer")),
    )
    ddl = contract_ddl(model)
    assert '"dob" VARCHAR' in ddl
    assert '"seen" VARCHAR' in ddl
    assert '"age" BIGINT' in ddl

    # End to end: a date column's substr binds and executes on SQLite.
    import sqlite3
    import tempfile

    tmp = Path(tempfile.mkdtemp()) / "dates.sqlite"
    conn = sqlite3.connect(tmp)
    conn.execute('CREATE TABLE people ("dob" TEXT, "seen" TEXT, "age" INTEGER)')
    conn.execute("INSERT INTO people VALUES ('1991-01-02', '2026-01-01', 35)")
    conn.commit()
    conn.close()
    manifest = Manifest(name="dates", models=(model,), relationships=(), metrics=())
    connector = get_connector("sqlite", None, sqlite_path=tmp)
    try:
        session = DualLanePool(connector, manifest).session(Subject("admin"))
        _, batch = session.run(
            'SELECT substr(people."dob", 1, 4) AS y FROM people', row_cap=5
        )
        assert batch.rows == (("1991",),)
    finally:
        connector.close()


def test_physical_face_accepts_a_caller_catalog() -> None:
    docs = {"Order": "Order(\n  OrderID INTEGER\n)"}
    assert get_schema(["Order"], True, table_docs=docs) == docs["Order"]
    # 无目录且无契约时如实提示，不再回落任何内置演示目录
    assert "未装配物理目录" in get_schema(["orders"], True)

    # 绑定了契约时，物理面从契约自身派生，两套面不会漂移
    from agentdatum.semantic.model import Manifest

    manifest = Manifest(name="c", models=(), relationships=(), metrics=())
    assert get_schema(["orders"], True, manifest=manifest) == ""
