"""The BIRD harness: official comparison, two arms, one diagnostic judge.

What is tested here is plumbing, not model skill: a stub model that
knows the golden SQL drives both arms end to end, so every failure
below is a harness failure — a loader, a manifest, a gate, or the
resume logic — never a wrong answer the harness failed to detect.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from agentdatum.bench import (
    BirdBench,
    BirdTask,
    bird_exec_match,
    bird_loose_match,
    bird_manifest,
    bird_table_docs,
    grade_bird,
    load_bird_dev,
    load_sqlite_into_duckdb,
    make_smoke,
    select_tasks,
)
from agentdatum.errors import RetryPolicy
from agentdatum.evalpack import EvalDataError, ScriptedJudgeModel
from agentdatum.model import Reply, ToolUse
from agentdatum.session import SessionStore


class _NetDeadModel:
    """Transport death at the model face — httpx 的连接超时，与真实
    网络故障同型（代理 502/SSL EOF 走同一条 FatalError 包装路径）。"""

    def __init__(self) -> None:
        self.calls = 0

    def ask_turn(self, messages, tools, *, qid=None, max_tokens=None):
        self.calls += 1
        raise httpx.ConnectTimeout("proxy burst")


class _ValueErrorModel:
    """非网络故障：模型面异常但传输完好，trial 必须照常记录。"""

    def ask_turn(self, messages, tools, *, qid=None, max_tokens=None):
        raise ValueError("bad request shape")


TASKS = (
    BirdTask(
        question_id=0,
        db_id="shop",
        question="现在一共有多少客户？",
        evidence="",
        golden_sql="SELECT COUNT(*) AS n FROM customers",
        difficulty="simple",
    ),
    BirdTask(
        question_id=1,
        db_id="shop",
        question="bronze 等级的客户有几个？",
        evidence="",
        golden_sql="SELECT COUNT(*) AS n FROM customers WHERE level = 'bronze'",
        difficulty="simple",
    ),
    BirdTask(
        question_id=2,
        db_id="shop",
        question="列出每个客户的订单数。",
        evidence="",
        golden_sql=(
            "SELECT c.id, COUNT(o.id) AS cnt FROM customers c "
            "LEFT JOIN orders o ON o.cust_id = c.id GROUP BY c.id ORDER BY c.id"
        ),
        difficulty="moderate",
    ),
    BirdTask(
        question_id=3,
        db_id="school",
        question="分数最高的学生叫什么？",
        evidence="",
        golden_sql="SELECT name FROM students ORDER BY score DESC LIMIT 1",
        difficulty="moderate",
    ),
    BirdTask(
        question_id=4,
        db_id="shop",
        question="哪些客户的订单金额超过 100？",
        evidence="",
        golden_sql=(
            "SELECT DISTINCT c.name FROM customers c "
            "JOIN orders o ON o.cust_id = c.id WHERE o.amt > 100"
        ),
        difficulty="challenging",
    ),
    BirdTask(
        question_id=5,
        db_id="school",
        question="全体学生的平均分是多少？",
        evidence="",
        golden_sql="SELECT AVG(score) FROM students",
        difficulty="challenging",
    ),
)


def _build_dataset(root: Path) -> Path:
    """A miniature BIRD layout: dev.json, dev_tables.json, and one
    folder per database holding <db_id>.sqlite plus the description
    csv. Two databases so the per-question switch is exercised."""
    root.mkdir(parents=True, exist_ok=True)

    shop_dir = root / "dev_databases" / "shop"
    shop_dir.mkdir(parents=True)
    conn = sqlite3.connect(shop_dir / "shop.sqlite")
    conn.executescript(
        """
        CREATE TABLE customers (
          id INTEGER PRIMARY KEY, name TEXT, level TEXT);
        CREATE TABLE orders (
          id INTEGER PRIMARY KEY,
          cust_id INTEGER REFERENCES customers(id), amt INTEGER);
        CREATE TABLE products (
          prod_id INTEGER PRIMARY KEY, price REAL);
        INSERT INTO customers VALUES (1, '甲', 'bronze'), (2, '乙', 'gold');
        INSERT INTO orders VALUES (10, 1, 500), (11, 1, 90), (12, 2, 150);
        INSERT INTO products VALUES (90, 500.0), (150, 90.0);
        """
    )
    conn.commit()
    conn.close()
    # The real benchmark ships one CSV per table under
    # database_description/, keyed by original_column_name — the
    # physical name, not the renaming in `column_name`. products has no
    # CSV on purpose: its notes must fall back to dev_tables.json.
    desc_dir = shop_dir / "database_description"
    desc_dir.mkdir()
    (desc_dir / "customers.csv").write_text(
        "original_column_name,column_name,column_description,data_format,"
        "value_description\n"
        "id,,主键,integer,\n"
        "name,,客户名,text,\n"
        "level,,会员等级,text,bronze/silver/gold\n",
        encoding="utf-8",
    )
    (desc_dir / "orders.csv").write_text(
        "original_column_name,column_name,column_description,data_format,"
        "value_description\n"
        "id,,主键,integer,\n"
        "cust_id,客户编号,外键：客户编号,integer,\n"
        "amt,,金额（分）,integer,\n",
        encoding="utf-8",
    )

    school_dir = root / "dev_databases" / "school"
    school_dir.mkdir(parents=True)
    conn = sqlite3.connect(school_dir / "school.sqlite")
    conn.executescript(
        """
        CREATE TABLE students (
          sid INTEGER PRIMARY KEY, name TEXT, score INTEGER);
        INSERT INTO students VALUES (1, '张三', 88), (2, '李四', 95);
        """
    )
    conn.commit()
    conn.close()

    (root / "dev.json").write_text(
        json.dumps(
            [
                {
                    "question_id": t.question_id,
                    "db_id": t.db_id,
                    "question": t.question,
                    "evidence": t.evidence,
                    "SQL": t.golden_sql,
                    "difficulty": t.difficulty,
                }
                for t in TASKS
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "dev_tables.json").write_text(
        json.dumps(
            [
                {
                    "db_id": "shop",
                    "table_names": ["customers", "orders", "products"],
                    "column_names": [
                        [-1, "*"],
                        [0, "id"],
                        [0, "name"],
                        [0, "level"],
                        [1, "id"],
                        [1, "cust_id"],
                        [1, "amt"],
                        [2, "prod_id"],
                        [2, "price"],
                    ],
                    "column_types": [
                        "text",
                        "integer",
                        "text",
                        "text",
                        "integer",
                        "integer",
                        "integer",
                        "integer",
                        "real",
                    ],
                    "column_descriptions": [
                        "*",
                        "主键",
                        "客户名",
                        "等级",
                        "主键",
                        "指向客户的编号",
                        "金额（分）",
                        "主键",
                        "商品价格",
                    ],
                },
                {
                    "db_id": "school",
                    "table_names": ["students"],
                    "column_names": [[-1, "*"], [0, "sid"], [0, "name"], [0, "score"]],
                    "column_types": ["text", "integer", "text", "integer"],
                    "column_descriptions": ["*", "主键", "姓名", "考试分数"],
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def _shop_entry(root: Path) -> dict:
    entries = json.loads((root / "dev_tables.json").read_text(encoding="utf-8"))
    return next(e for e in entries if e["db_id"] == "shop")


class _AnswerModel:
    """One preset final answer per question, keyed by the question text:
    the first user message of the first turn. No tools are called —
    this stub drives the loop, not the tool face."""

    def __init__(self, answers: dict[str, str]) -> None:
        self._answers = answers

    def ask_turn(self, messages, tools, *, qid=None, max_tokens=None) -> Reply:
        for message in messages:
            if message.kind == "user":
                sql = self._answers[message.text]
                return Reply(text=f"结论：见 SQL。\n```sql\n{sql}\n```\n")
        raise AssertionError("no user message to answer")


class _TwoTurnModel:
    """Turn 1 calls the named tool with a join the contract never declared;
    turn 2 delivers the corrected SQL. This drives the gate
    and the rejection feedback loop the way a real model would.
    `probe_tool` 让同一套 stub 可以测两个臂：raw 臂调 run_sql、
    semantic 臂调 semantic_sql_query 分别在各自的拒绝点被拦截。"""

    def __init__(
        self, probe_sql: str, final_sql: str, probe_tool: str = "run_sql"
    ) -> None:
        self._probe = probe_sql
        self._final = final_sql
        self._tool = probe_tool
        self.turns = 0

    def ask_turn(self, messages, tools, *, qid=None, max_tokens=None) -> Reply:
        self.turns += 1
        if self.turns == 1:
            return Reply(
                text="",
                tool_uses=(ToolUse("t1", self._tool, {"sql": self._probe}),),
            )
        return Reply(text=f"结论：见 SQL。\n```sql\n{self._final}\n```\n")


@pytest.fixture()
def dataset(tmp_path: Path) -> Path:
    return _build_dataset(tmp_path / "bird")


def test_load_bird_dev_validates_and_orders(dataset: Path) -> None:
    tasks = load_bird_dev(dataset / "dev.json")
    assert [t.question_id for t in tasks] == [0, 1, 2, 3, 4, 5]
    assert tasks[0].qid == "bird-0"
    bad = dataset / "bad.json"
    bad.write_text(
        json.dumps(
            [
                {
                    "question_id": 1,
                    "db_id": "shop",
                    "question": "q",
                    "SQL": "SELECT 1",
                    "difficulty": "impossible",
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(EvalDataError):
        load_bird_dev(bad)


def test_bird_exec_match_is_official_set_semantics() -> None:
    assert bird_exec_match([(1,), (2,)], [(2,), (1,)])  # order is irrelevant
    assert bird_exec_match([(1,), (1,)], [(1,)])  # duplicates collapse
    assert bird_exec_match([], [])  # empty == empty passes
    assert bird_exec_match([(1,)], [(1.0,)])  # 1 == 1.0 by Python equality
    assert not bird_exec_match([(1,)], [(2,)])


def test_sqlite_to_duckdb_roundtrip(dataset: Path) -> None:
    path = dataset / "dev_databases" / "shop" / "shop.sqlite"
    conn = load_sqlite_into_duckdb(path)
    try:
        duck_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
    finally:
        conn.close()
    source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    sqlite_count = source.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    source.close()
    assert duck_count == sqlite_count == 3
    assert tables == {"customers", "orders", "products"}


def test_loader_widens_declared_type_mismatches(tmp_path: Path) -> None:
    """european_football_2 ships `height` declared INTEGER holding
    floats; DuckDB's strict conversion refuses it. The loader must
    widen by what the column actually stores, not what the DDL
    claims — a table that cannot load is a blind spot the model hits
    on every question about it."""
    db_dir = tmp_path / "mixed"
    db_dir.mkdir()
    path = db_dir / "mixed.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE people (id INTEGER PRIMARY KEY, height INTEGER, note TEXT);
        INSERT INTO people VALUES (1, 182.88, 'a'), (2, 170, 'b');
        """
    )
    conn.commit()
    conn.close()
    loaded = load_sqlite_into_duckdb(path)
    try:
        typeof = loaded.execute("SELECT typeof(height) FROM people LIMIT 1").fetchone()[
            0
        ]
        avg = loaded.execute("SELECT AVG(height) FROM people").fetchone()[0]
    finally:
        loaded.close()
    assert typeof == "DOUBLE"
    assert avg == pytest.approx(176.44)


def test_bird_table_docs_shape(dataset: Path) -> None:
    docs = bird_table_docs(
        dataset / "dev_databases" / "shop" / "shop.sqlite", _shop_entry(dataset)
    )
    assert set(docs) == {"customers", "orders", "products"}
    assert "CREATE TABLE" not in docs["orders"]  # curated blocks, not raw DDL
    assert "cust_id" in docs["orders"]
    assert "→ customers.id" in docs["orders"]  # the FK arrow
    # the per-table description CSV wins over dev_tables.json
    assert "外键：客户编号" in docs["orders"]
    assert "指向客户的编号" not in docs["orders"]
    # value_description is the benchmark's enum semantics — it joins the note
    assert "会员等级（取值：bronze/silver/gold）" in docs["customers"]
    assert "主键" in docs["customers"]
    # a table without its own CSV falls back to dev_tables.json
    assert "商品价格" in docs["products"]


def test_bird_manifest_builds_from_fk(dataset: Path) -> None:
    manifest, physical = bird_manifest(
        dataset / "dev_databases" / "shop" / "shop.sqlite", _shop_entry(dataset)
    )
    assert manifest.name == "shop"
    assert [m.name for m in manifest.models] == ["customers", "orders", "products"]
    assert manifest.metrics == ()
    orders = manifest.model("orders")
    cust_id = orders.column("cust_id")
    assert cust_id is not None and cust_id.type == "integer"
    assert cust_id.note == "外键：客户编号"  # the description CSV wins
    assert len(manifest.relationships) == 1
    rel = manifest.relationships[0]
    assert (rel.left, rel.right, rel.cardinality) == (
        "orders",
        "customers",
        "many_to_one",
    )
    assert rel.join_keys == (
        manifest.relationships[0].join_keys[0].__class__("cust_id", "id"),
    )
    assert physical == frozenset({frozenset({"orders.cust_id", "customers.id"})})
    # school has no declared FK: a manifest without relationships is valid
    school, school_physical = bird_manifest(
        dataset / "dev_databases" / "school" / "school.sqlite",
        next(
            e
            for e in json.loads(
                (dataset / "dev_tables.json").read_text(encoding="utf-8")
            )
            if e["db_id"] == "school"
        ),
    )
    assert school.relationships == ()
    assert school_physical == frozenset()
    assert school.model("students").column("score").type == "integer"


def test_customer_yaml_contract_drives_semantic_face(
    dataset: Path, tmp_path: Path
) -> None:
    """客户契约是规范 YAML manifest：语义臂优先加载它（load_manifest
    严格读法），物理面（raw 臂 docs）不受影响——两臂对比边界就是
    '有无语义层产品'。契约缺位时回退到 bird_manifest 合成。"""
    contracts_dir = tmp_path / "contracts"
    contracts_dir.mkdir()
    (contracts_dir / "shop.yaml").write_text(
        "schema_version: 3\n"
        "name: shop\n"
        "models:\n"
        "  - name: customers\n"
        "    table_reference: customers\n"
        "    columns:\n"
        "      - {name: id, type: integer, note: 客户号，主键}\n"
        "      - {name: name, type: varchar, note: 客户姓名}\n"
        "      - {name: level, type: varchar,"
        " note: '枚举：bronze=普通，gold=高价值。问高价值客户即 level = ''gold'''}\n"
        "      - {name: cust_id, type: integer, note: 订单客户号}\n"
        "  - name: orders\n"
        "    table_reference: orders\n"
        "    columns:\n"
        "      - {name: id, type: integer, note: 订单号，主键}\n"
        "      - {name: cust_id, type: integer, note: 下单客户号}\n"
        "      - {name: amt, type: integer, note: 订单金额，单位为分}\n"
        "  - name: products\n"
        "    table_reference: products\n"
        "    columns:\n"
        "      - {name: prod_id, type: integer, note: 商品号，主键}\n"
        "      - {name: price, type: float, note: 商品价格}\n"
        "relationships:\n"
        "  - name: orders__customers\n"
        "    left: orders\n"
        "    right: customers\n"
        "    join_keys:\n"
        "      - {left: cust_id, right: id}\n"
        "    cardinality: many_to_one\n",
        encoding="utf-8",
    )
    task = load_bird_dev(dataset / "dev.json")[0]
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "run",
        model_factory=lambda: _AnswerModel({}),
        arms=("semantic",),
        contracts_dir=contracts_dir,
    )
    manifest, pairs = bench._manifest_for("shop")
    assert manifest.name == "shop"  # 来自 YAML，不是合成
    note = manifest.model("customers").column("level").note
    assert "gold" in note  # 客户口径在语义面上
    assert pairs == frozenset({frozenset({"orders.cust_id", "customers.id"})})

    # raw 臂的物理面不吞客户契约
    docs = bird_table_docs(
        dataset / "dev_databases" / "shop" / "shop.sqlite", _shop_entry(dataset)
    )
    assert "高价值" not in docs["customers"]

    # 契约缺位的库回退到合成
    manifest_syn, _ = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "run2",
        model_factory=lambda: _AnswerModel({}),
        arms=("semantic",),
        contracts_dir=tmp_path / "empty",
    )._manifest_for("school")
    assert manifest_syn.model("students").column("score").type == "integer"


def test_bird_manifest_survives_birds_fk_pathologies(dataset: Path) -> None:
    """The three shapes BIRD's real files ship that broke the first
    assembly: an FK to the parent's implicit primary key (PRAGMA
    reports `to=None`), parallel FK groups between the same pair
    (Match->Team home and away), and a parent spelled with different
    case than sqlite_master (League's DDL says `country`)."""
    db_dir = dataset / "dev_databases" / "pathology"
    db_dir.mkdir()
    conn = sqlite3.connect(db_dir / "pathology.sqlite")
    conn.executescript(
        """
        CREATE TABLE Country (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE League (
          id INTEGER PRIMARY KEY,
          country_id INTEGER REFERENCES country);  -- lowercase parent
        CREATE TABLE Match (
          id INTEGER PRIMARY KEY,
          league_id INTEGER REFERENCES League,      -- implicit parent PK
          home_team INTEGER REFERENCES Country,
          away_team INTEGER REFERENCES Country);
        """
    )
    conn.commit()
    conn.close()
    entry = {
        "db_id": "pathology",
        "table_names_original": ["Country", "League", "Match"],
        "column_names_original": [
            [-1, "*"],
            [0, "id"],
            [1, "id"],
            [1, "country_id"],
            [2, "id"],
            [2, "league_id"],
            [2, "home_team"],
            [2, "away_team"],
        ],
        "column_names": [
            [-1, "*"],
            [0, "id"],
            [1, "id"],
            [1, "country id"],
            [2, "id"],
            [2, "league id"],
            [2, "home team"],
            [2, "away team"],
        ],
        "column_types": [
            "text",
            "integer",
            "integer",
            "integer",
            "integer",
            "integer",
            "integer",
            "integer",
        ],
    }
    manifest, physical = bird_manifest(db_dir / "pathology.sqlite", entry)
    rels = {(r.left, r.right): r for r in manifest.relationships}
    # implicit parent PK resolves to `id`, never a 'None' string
    assert ("Match", "League") in rels
    assert rels[("Match", "League")].join_keys[0].right == "id"
    # parallel FK groups merge into one relationship, both keys kept
    assert rels[("Match", "Country")].join_keys == (
        rels[("Match", "Country")].join_keys[0].__class__("away_team", "id"),
        rels[("Match", "Country")].join_keys[0].__class__("home_team", "id"),
    )
    # the lowercase parent resolves to the real table name
    assert ("League", "Country") in rels
    physical_addresses = {tuple(sorted(p)) for p in physical}
    assert ("Country.id", "Match.away_team") in physical_addresses
    assert ("Country.id", "Match.home_team") in physical_addresses
    assert ("League.id", "Match.league_id") in physical_addresses


def test_grade_bird_marks_dialect_failures_as_sql_error(dataset: Path) -> None:
    shop = dataset / "dev_databases" / "shop" / "shop.sqlite"
    task = TASKS[0]
    ok = grade_bird(task.golden_sql, task, shop)
    assert ok.ok and ok.status == "ok"
    no_sql = grade_bird("", task, shop)
    assert no_sql.status == "no_sql" and not no_sql.ok
    dialect = grade_bird(
        "SELECT list(name) FROM customers WHERE id USING SAMPLE 10%", task, shop
    )
    assert dialect.status == "sql_error"
    assert dialect.detail.startswith("sqlite:")
    wrong = grade_bird("SELECT COUNT(*) AS n FROM orders", task, shop)
    assert wrong.status == "wrong_result" and not wrong.ok


def test_bench_runs_both_arms_and_resumes(dataset: Path, tmp_path: Path) -> None:
    answers = {t.question: t.golden_sql for t in TASKS}
    bench = BirdBench(
        load_bird_dev(dataset / "dev.json"),
        data_root=dataset,
        out_root=tmp_path / "out",
        model_factory=lambda: _AnswerModel(answers),
    )
    report = bench.run()
    for arm in ("raw", "semantic"):
        records = report.records[arm]
        assert len(records) == 6
        assert all(record["ok"] for record in records)
        lines = (
            (tmp_path / "out" / f"trials-{arm}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        )
        assert len(lines) == 6
    text = report.render()
    assert "[BIRD] arm=raw" in text and "[BIRD] arm=semantic" in text
    assert "100.0%" in text
    assert report.records["raw"][0]["difficulty"] == "simple"

    # A second run over the same out_root skips everything and keeps
    # the graded records: resume must not double-run or lose grades.
    bench2 = BirdBench(
        load_bird_dev(dataset / "dev.json"),
        data_root=dataset,
        out_root=tmp_path / "out",
        model_factory=lambda: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    report2 = bench2.run()
    assert report2.skipped == {"raw": 6, "semantic": 6}
    assert all(len(rec) == 6 for rec in report2.records.values())


def test_bench_retries_trial_orphaned_by_crash(dataset: Path, tmp_path: Path) -> None:
    answers = {t.question: t.golden_sql for t in TASKS}
    out = tmp_path / "orphan"
    bench = BirdBench(
        (TASKS[0],),
        data_root=dataset,
        out_root=out,
        model_factory=lambda: _AnswerModel(answers),
        arms=("raw",),
    )
    bench.run()

    # A killed run leaves a session whose record was never written:
    # drop the record, keep the session file, re-run.
    records_path = out / "trials-raw.jsonl"
    records_path.write_text("", encoding="utf-8")
    report = BirdBench(
        (TASKS[0],),
        data_root=dataset,
        out_root=out,
        model_factory=lambda: _AnswerModel(answers),
        arms=("raw",),
    ).run()
    record = report.records["raw"][0]
    assert record["ok"] is True
    assert record["session_id"].endswith(".a1")
    # The append-only store keeps the orphan instead of splicing runs.
    assert (out / "sessions" / "raw" / "raw.bird-0.r0.jsonl").is_file()
    assert (out / "sessions" / "raw" / "raw.bird-0.r0.a1.jsonl").is_file()


def test_semantic_arm_assembles_through_product_profile(
    dataset: Path, tmp_path: Path
) -> None:
    """语义臂不自己拼 Agent：它经产品装配入口 assemble_bundle 装配，
    形态与提示来自 contracts/bird/profiles.yaml 声明的 profile。
    会话事件里的 system 消息就是产品 SYSTEM_BODY 的渲染结果——
    这是"评测测的是客户部署的那条装配路径"的守卫。"""
    task = load_bird_dev(dataset / "dev.json")[0]
    answers = {task.question: "SELECT COUNT(*) AS n FROM customers"}
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "profile",
        model_factory=lambda: _AnswerModel(answers),
        arms=("semantic",),
    )
    assert bench._profile().name == "bird_semantic"
    report = bench.run()
    assert report.records["semantic"][0]["ok"] is True

    session_path = (
        tmp_path / "profile" / "sessions" / "semantic" / "semantic.bird-0.r0.jsonl"
    )
    system_text = ""
    for line in session_path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("kind") == "message_added" and (
            event["payload"].get("kind") == "system"
        ):
            system_text = event["payload"]["text"]
    # 产品正文的行为锚点在，bench 没有注入自己的提示词
    assert "物理表不可寻址" in system_text
    assert "SEMANTIC_BODY" not in system_text
    # 完整工具描述只走原生 tool schema；system 里只有一行紧凑摘要。
    from agentdatum.tools import GET_SCHEMA_SPEC, SEMANTIC_SQL_SPEC

    assert "- semantic_sql_query: 在契约视图上执行只读 SELECT" in system_text
    assert SEMANTIC_SQL_SPEC.description not in system_text
    assert GET_SCHEMA_SPEC.description not in system_text
    # 工具面派生：semantic_query 在完整形态里，它的机制行随工具出现；
    # run_sql 仍被治理关闭，它的工作流行与摘要都不出现；
    # 技能清单随 use_skill 进入提示，技能名以清单为准。
    assert "semantic_query（提交结构化意图）" in system_text
    assert "- run_sql" not in system_text
    assert "可用技能（use_skill 工具按名加载" in system_text
    assert "- explore-hypothesize-verify" in system_text
    assert "最终 SQL 只返回题目要求的答案列与行数" in system_text


def test_tool_summary_keeps_full_description_on_the_wire() -> None:
    """提示面摘要与 wire 描述分工：原生 schema 仍带完整能力说明。"""
    from agentdatum.agent import system_prompt
    from agentdatum.messages import ToolSpec
    from agentdatum.model import tools_wire

    spec = ToolSpec(
        name="probe",
        prompt_summary="紧凑摘要",
        description="完整描述第一行。\n第二行能力清单。",
        input_schema={"type": "object", "properties": {}},
    )
    rendered = system_prompt([spec])
    assert "- probe: 紧凑摘要" in rendered
    assert "第二行能力清单" not in rendered
    assert tools_wire([spec])[0]["description"] == spec.description


def test_workflow_lines_follow_the_declared_tool_face() -> None:
    """工具面裁掉 semantic_query 时，它的机制行随工具一起消失，
    不依赖 profile 手写 suppress。锚点句仍留在正文里。"""
    from agentdatum.agent import SYSTEM_BODY
    from agentdatum.profiles import SystemPromptFace, render_system_body

    face = SystemPromptFace()
    full = render_system_body(
        face, tools=("get_schema", "semantic_query", "semantic_sql_query")
    )
    cut = render_system_body(face, tools=("get_schema", "semantic_sql_query"))
    assert "semantic_query（提交结构化意图）" in full
    assert "semantic_query（提交结构化意图）" not in cut
    assert "调用 semantic_sql_query" in cut
    assert "不要尝试改写语句绕过权限拒绝" in cut
    assert "只能通过工具访问数据库" in SYSTEM_BODY


def test_rules_are_strictly_loaded_and_rendered(tmp_path: Path) -> None:
    """规则文件按 profile 所在目录解析；缺文件与越界路径都在装载期失败，
    渲染时作为覆盖默认口径的独立段注入。"""
    from agentdatum.profiles import (
        ProfileError,
        SystemPromptFace,
        _rules_from,
        render_system_body,
    )

    (tmp_path / "answer.md").write_text("只投影题目要求的列。\n", encoding="utf-8")
    rules = _rules_from(["answer.md"], "p.rules", tmp_path)
    assert rules == ("只投影题目要求的列。",)
    rendered = render_system_body(SystemPromptFace(rules=rules))
    assert "项目规则（覆盖默认口径）：" in rendered
    assert "只投影题目要求的列。" in rendered

    with pytest.raises(ProfileError, match="rules_missing"):
        _rules_from(["absent.md"], "p.rules", tmp_path)
    with pytest.raises(ProfileError, match="rules_escape"):
        _rules_from(["../outside.md"], "p.rules", tmp_path)


def test_semantic_arm_injects_context_brief(dataset: Path, tmp_path: Path) -> None:
    """装配侧接线守卫：语义臂每题自动按问题注入相关模型子集——
    不依赖 bench 做任何接入工作，这是 assemble_bundle 的产品行为。
    session 日志里应有 gen_ai.retrieval 溯源 + system 消息携带
    上下文标记与相关模型块。"""
    task = load_bird_dev(dataset / "dev.json")[0]
    answers = {task.question: "SELECT COUNT(*) AS n FROM customers"}
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "brief",
        model_factory=lambda: _AnswerModel(answers),
        arms=("semantic",),
    )
    bench.run()
    arm_root = tmp_path / "brief" / "sessions" / "semantic"
    store = SessionStore(arm_root)
    events = [
        event
        for path in sorted(arm_root.glob("*.jsonl"))
        for event in store.load(path.stem).events
    ]
    system_texts = [
        str(event.payload.get("text", ""))
        for event in events
        if event.kind == "message_added" and event.payload.get("kind") == "system"
    ]
    assert any("与本次问题相关的上下文" in text for text in system_texts)
    assert any(
        event.kind == "span_started" and event.payload.get("name") == "gen_ai.retrieval"
        for event in events
    )


def test_semantic_arm_runs_on_sqlite_connector(dataset: Path, tmp_path: Path) -> None:
    """执行层协议化的端到端守卫：语义臂经产品装配，backend 是
    SQLiteConnector 直连 BIRD 原始文件——执行与评分同引擎，
    方言裂缝在结构上不可能出现。"""
    task = load_bird_dev(dataset / "dev.json")[0]
    answers = {task.question: "SELECT COUNT(*) AS n FROM customers"}
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "engine",
        model_factory=lambda: _AnswerModel(answers),
        arms=("semantic",),
    )
    connector = bench._connector_for(task.db_id)
    assert connector.dialect == "sqlite"
    report = bench.run()
    assert report.records["semantic"][0]["ok"] is True


def test_semantic_arm_records_dry_plan_rejections(
    dataset: Path, tmp_path: Path
) -> None:
    """语义臂（allow_raw=False）只有 semantic_sql_query 一条查询路径。
    probe SQL 用 fixture manifest 里**不存在**的表名（cats/dogs/fish）
    → compile 拒绝 → 留下 semantic_sql_rejected 事件 → gate_rejected += 1。
    raw 臂不跑 compile gate → 从来不会记 gate_rejected —— 两臂的差异正是这层契约。"""
    probe = (
        # cats/dogs/fish 都不在 fixture manifest（shop: customers/orders/products）里
        "SELECT cats.name FROM cats "
        "JOIN dogs ON dogs.cust_id = cats.id "
        "JOIN fish ON fish.price = dogs.amt"
    )
    final = (
        "SELECT c.id, c.name FROM customers c "
        "JOIN orders o ON o.cust_id = c.id WHERE o.amt > 100"
    )
    task = load_bird_dev(dataset / "dev.json")[4]
    model = _TwoTurnModel(probe, final, probe_tool="semantic_sql_query")
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "gate",
        model_factory=lambda: model,
        arms=("semantic",),
    )
    report = bench.run()
    record = report.records["semantic"][0]
    assert record["gate_rejected"] == 1

    model_raw = _TwoTurnModel(probe, final, probe_tool="run_sql")
    bench_raw = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "gate_raw",
        model_factory=lambda: model_raw,
        arms=("raw",),
    )
    report_raw = bench_raw.run()
    record_raw = report_raw.records["raw"][0]
    # raw 臂没有 compile gate 的概念 → 从来不会记 gate_rejected
    assert record_raw["gate_rejected"] == 0


def test_judge_diagnostic_lands_beside_failures(dataset: Path, tmp_path: Path) -> None:
    task = load_bird_dev(dataset / "dev.json")[0]
    wrong = dict.fromkeys([task.question], "SELECT COUNT(*) AS n FROM orders")
    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "judge",
        model_factory=lambda: _AnswerModel(wrong),
        arms=("raw",),
        judge_factory=lambda: ScriptedJudgeModel(
            ['{"score": 1, "reason": "题面歧义，标准答案可疑"}']
        ),
        judge_model_name="scripted-judge",
    )
    report = bench.run()
    record = report.records["raw"][0]
    assert record["status"] == "wrong_result"
    assert record["judge"]["score"] == 1
    assert "题面歧义" in str(record["judge"]["reason"])
    assert "1/1 题经 judge 判可接受" in report.render()


def test_network_death_aborts_without_a_record(
    dataset: Path, tmp_path: Path, monkeypatch
) -> None:
    """网络死亡（代理 502/连接超时）不是一题的失败，是运行环境的失败：
    整题重试若干次后中止运行，且**不落盘**——error trial 一旦写进
    records，断点续跑就会跳过它，留下永远评不了分的洞。bird-full 的
    356 题 error 全是这个洞。"""
    from agentdatum import bench as bench_mod

    monkeypatch.setattr(bench_mod.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        bench_mod,
        "BENCH_RETRY",
        RetryPolicy(max_retries=0, base_delay=0.01, max_delay=0.01),
    )
    made: list[_NetDeadModel] = []

    def factory() -> _NetDeadModel:
        model = _NetDeadModel()
        made.append(model)
        return model

    bench = BirdBench(
        (TASKS[0],),
        data_root=dataset,
        out_root=tmp_path / "dead",
        model_factory=factory,
        arms=("raw",),
    )
    with pytest.raises(bench_mod.NetworkDeadError):
        bench.run()
    # 整题重试了 NETWORK_ATTEMPTS 次（每次一台新模型实例），然后中止。
    assert len(made) == bench_mod.NETWORK_ATTEMPTS
    records = tmp_path / "dead" / "trials-raw.jsonl"
    assert not records.exists() or records.read_text(encoding="utf-8") == ""


def test_non_network_error_is_recorded_as_error(
    dataset: Path, tmp_path: Path, monkeypatch
) -> None:
    """非网络故障只属于这一题：照常记录 stopped=error，运行继续。"""
    from agentdatum import bench as bench_mod

    monkeypatch.setattr(
        bench_mod,
        "BENCH_RETRY",
        RetryPolicy(max_retries=0, base_delay=0.01, max_delay=0.01),
    )
    bench = BirdBench(
        (TASKS[0],),
        data_root=dataset,
        out_root=tmp_path / "bad",
        model_factory=_ValueErrorModel,
        arms=("raw",),
    )
    report = bench.run()
    record = report.records["raw"][0]
    assert record["stopped"] == "error"
    assert record["error"]
    assert "ValueError" in record["error"]


def test_bird_loose_match_extra_columns_are_presentation() -> None:
    """宽松口径：行集合一致且标准答案列是 pred 列的某个投影即等价——
    多给上下文列（如学校名）是呈现不是错（qid=1 的实例），列顺序
    不一致也算对。行数不同、值不同仍是错；不可哈希记 None。"""
    # qid=1 的形状：标准答案单列，pred 四列且比例在第 4 列
    gold = [(0.043478260869565216,), (0.07042253521126761,), (0.11363636363636363,)]
    pred = [
        ("Millennium", 3.0, 69.0, 0.043478260869565216),
        ("Rancho", 5.0, 71.0, 0.07042253521126761),
        ("Del Amigo", 5.0, 44.0, 0.11363636363636363),
    ]
    assert bird_loose_match(pred, gold) is True
    # 列顺序也允许不同
    assert bird_loose_match([(1, 2), (3, 4)], [(4,), (2,)]) is True
    # 行数不同仍是错
    assert bird_loose_match([(1,), (2,)], [(1,)]) is False
    # 同列数、值不同仍是错
    assert bird_loose_match([(2, "x")], [(1,)]) is False
    # 严格相等的形状原样成立
    assert bird_loose_match([(1,), (2,)], [(1,), (2,)]) is True
    # 含不可哈希值（list）→ 不可判定；BLOB（bytes）可哈希，照常投影
    assert bird_loose_match([(1, ["x"])], [(1,)]) is None
    assert bird_loose_match([(1, b"\x00")], [(1,)]) is True
    # 超宽结果集退回不可判定，不枚举爆炸
    wide = [tuple(range(8))]
    assert bird_loose_match(wide, [(1,)]) is None


def test_golden_failure_is_recorded_not_fatal(dataset: Path, tmp_path: Path) -> None:
    """标准答案自身执行失败（超时/报错）是题库的问题，不是这一题答案的
    问题：降级为 golden_error 记录在案，运行继续——bird-518 的标准答案
    实测 115s，30s 的 pred 纪律之外必须有自己的宽预算，否则评分在
    这道题上炸掉整个运行（bird-full 两次中止的根因之一）。"""
    bad = BirdTask(
        question_id=0,
        db_id="shop",
        question="现在一共有多少客户？",
        evidence="",
        golden_sql="SELECT no_such_col FROM no_such_table_xyz",
        difficulty="simple",
    )
    answers = {t.question: t.golden_sql for t in TASKS}
    bench = BirdBench(
        (bad,),
        data_root=dataset,
        out_root=tmp_path / "gold",
        model_factory=lambda: _AnswerModel(answers),
        arms=("raw",),
    )
    report = bench.run()
    record = report.records["raw"][0]
    assert record["status"] == "golden_error"
    assert record["ok"] is False
    assert "golden:" in record["detail"]


def test_smoke_selection_is_stratified_and_deterministic(tmp_path: Path) -> None:
    # 30 synthetic tasks in a 12/10/8 split mirror a proportional draw
    # of 15: the buckets keep their ratios and the bytes never change.
    tasks: list[BirdTask] = []
    difficulties = ["simple"] * 12 + ["moderate"] * 10 + ["challenging"] * 8
    for i, diff in enumerate(difficulties):
        tasks.append(BirdTask(i, f"db{i}", f"问题{i}", "", "SELECT 1", diff))
    first = tmp_path / "a.jsonl"
    second = tmp_path / "b.jsonl"
    picked_a = make_smoke(tuple(tasks), n=15, out_path=first)
    make_smoke(tuple(tasks), n=15, out_path=second)
    assert first.read_bytes() == second.read_bytes()
    counts = {
        d: sum(1 for t in picked_a if t.difficulty == d)
        for d in ("simple", "moderate", "challenging")
    }
    assert counts == {"simple": 6, "moderate": 5, "challenging": 4}
    # ids only — a golden SQL in the selection file would leak answers
    for line in first.read_text(encoding="utf-8").splitlines():
        assert set(json.loads(line)) == {"question_id", "db_id", "difficulty"}
    selected = select_tasks(tuple(tasks), first)
    assert [t.question_id for t in selected] == [t.question_id for t in picked_a]
    with pytest.raises(EvalDataError):
        select_tasks(tuple(tasks), tmp_path / "missing.jsonl")


def test_cli_bench_end_to_end(dataset, tmp_path, monkeypatch, capsys) -> None:
    import agentdatum.cli as cli

    answers = {t.question: t.golden_sql for t in TASKS}
    monkeypatch.setattr(cli, "_bench_model_factory", lambda: _AnswerModel(answers))
    monkeypatch.setenv("AGENTDATUM_MODEL_PROFILE", "test")
    code = cli.main(
        [
            "bench",
            "--data",
            str(dataset),
            "--select",
            "dev",
            "--out",
            str(tmp_path / "cli-out"),
            "--no-judge",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "[BIRD] arm=raw" in out
    assert "[BIRD] arm=semantic" in out
    assert "100.0%" in out


def test_cli_make_smoke_and_missing_data(tmp_path, capsys) -> None:
    import agentdatum.cli as cli

    listing = tmp_path / "smoke.jsonl"
    code = cli.main(
        [
            "bench",
            "--data",
            str(_build_dataset(tmp_path / "bird")),
            "--make-smoke",
            "6",
            "--select",
            str(listing),
        ]
    )
    assert code == 0
    lines = listing.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6
    assert "烟雾清单已写入" in capsys.readouterr().out

    # A missing dataset is a reported error, not a traceback.
    code = cli.main(["bench", "--data", str(tmp_path / "nope"), "--select", "dev"])
    assert code == 1
    assert "bench:" in capsys.readouterr().err


def test_contract_notes_describe_columns_not_calculations() -> None:
    """Column notes state what a column is, never how a question must be
    computed. Per-question evidence decides the aggregate/comparison; a
    global note that hard-codes one was measured to override it."""
    import re

    import yaml

    root = Path(__file__).resolve().parent.parent / "contracts" / "bird"
    forbidden = re.compile(
        r"(COUNT\(|MIN\(|MAX\(|AVG\(|SUM\(|substr\(|strftime\(|"
        r"ORDER BY|必须|LIKE\s*'|BETWEEN\s+\d)"
    )
    offenders = []
    for path in sorted(root.glob("*.yaml")):
        if path.name == "profiles.yaml":
            continue
        manifest = yaml.safe_load(path.read_text())
        for model in manifest["models"]:
            for column in model["columns"]:
                note = str(column.get("note") or "")
                if forbidden.search(note):
                    offenders.append(f"{path.name}:{model['name']}.{column['name']}")
    assert offenders == [], offenders


def test_judge_gateway_failure_keeps_the_grade(dataset: Path, tmp_path: Path) -> None:
    """The judge is a diagnostic, never the arbiter: a gateway timeout
    must neither lose the already-computed EX grade nor abort the run."""
    task = load_bird_dev(dataset / "dev.json")[0]
    wrong = dict.fromkeys([task.question], "SELECT COUNT(*) AS n FROM orders")

    def exploding_factory():
        raise RuntimeError("gateway timeout")

    bench = BirdBench(
        (task,),
        data_root=dataset,
        out_root=tmp_path / "judge-failure",
        model_factory=lambda: _AnswerModel(wrong),
        arms=("raw",),
        judge_factory=exploding_factory,
    )
    report = bench.run()
    record = report.records["raw"][0]
    assert record["status"] == "wrong_result"
    assert record["judge"]["score"] is None
    assert "judge 不可用 1" in report.render()
