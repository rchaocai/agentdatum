"""The public-benchmark face: BIRD dev, judged the way BIRD judges.

Three facts are kept separate on purpose:

* The headline number is the official execution accuracy: the SQL the
  agent delivered is re-run on the task's own SQLite file and compared
  to the golden SQL's rows with the benchmark's own comparison — a
  plain `set()` equality. That is deliberately NOT judge.equivalent:
  row order is still irrelevant, but duplicate rows collapse and
  there is no numeric tolerance. A number that mixed the two calibers
  could not be compared against any published leaderboard figure.

* One run is two arms over the same questions and the same model.
  `raw` is the scaffolding alone — schema docs plus a read-only SQL
  primitive, the control arm E8 made respectable. `semantic` adds a
  contract assembled from what BIRD itself ships: column descriptions
  become column notes, SQLite foreign keys become declared
  relationships, and the dry-plan gate stands in front of execution.
  The difference between the arms is the only number here that speaks
  to the contract machinery — a public benchmark ships no semantic
  layer, so the delta is as close as one gets to measuring it. When
  the delta is negative the report says so; hiding that would turn the
  harness into marketing.

* The judge is a diagnostic, never the arbiter. BIRD's gold SQL is
  known to carry annotation errors, so EX failures may be re-reviewed
  by an LLM judge (the ch16 prompt; the golden SQL is never shown) and
  the verdict lands beside the grade as data. A judge that could
  overturn the grade would measure the judge, not the system.

A run is resumable by design: every graded trial is appended to the
records file before the next question starts, and a restarted run
skips the question/repeat pairs it already graded. `--fresh` is the
only thing that wipes a previous run.
"""

from __future__ import annotations

import csv
import io
import json
import random
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import duckdb

from agentdatum.agent import Agent
from agentdatum.budget import Budget
from agentdatum.connectors.base import Connector
from agentdatum.errors import RetryPolicy
from agentdatum.evalpack import (
    CostLatencyReport,
    EvalDataError,
    LLMJudge,
    RunMetrics,
    TrialResult,
    metrics_from_events,
    render_table,
)
from agentdatum.golden import Status
from agentdatum.model import AgentModel, extract_sql
from agentdatum.profiles import Profile, assemble_bundle, load_profiles
from agentdatum.semantic.model import (
    Column,
    JoinKey,
    Manifest,
    Relationship,
    SemanticModel,
    load_manifest,
)
from agentdatum.semantic.policy import Subject, SubjectContext
from agentdatum.session import SessionStore
from agentdatum.tools import (
    GET_SCHEMA_SPEC,
    ROW_CAP,
    RUN_SQL_SPEC,
    ToolRegistry,
    get_schema,
    run_sql,
)

Arm = Literal["raw", "semantic"]
ARMS: tuple[Arm, ...] = ("raw", "semantic")
DIFFICULTIES: tuple[str, ...] = ("simple", "moderate", "challenging")
GRADE_TIMEOUT_S = 30.0
# 标准答案不是被评分的对象，不需要 pred 的纪律；但要给足预算——
# bird-518 的标准答案实测 115s。超时/报错降级为 golden_error，运行继续。
GOLDEN_TIMEOUT_S = 300.0
SMOKE_SEED = 2026

# A full run is 3,068 serial model calls over many hours; the transport
# crosses a local proxy that answers 502 in intermittent bursts. Three
# fast retries (the loop default) burn every trial in the burst — the
# bench arms run with a patient per-call policy instead, and a trial
# whose session still dies of transport gets retried whole before the
# run aborts with an explicit message.
BENCH_RETRY = RetryPolicy(max_retries=6, base_delay=2.0, max_delay=120.0)
NETWORK_ATTEMPTS = 3
NETWORK_RETRY_WAIT_S = 60.0

# Exception class names that mean "the transport died", not "the model
# or the tool misbehaved". Matched against the cause chain of a fatal
# model-call failure and against the session's recorded stop error.
NETWORK_ERROR_NAMES = frozenset(
    {
        "ProxyError",
        "ConnectTimeout",
        "ConnectError",
        "ConnectionError",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "ProtocolError",
        "SSLError",
    }
)


class NetworkDeadError(RuntimeError):
    """The transport stayed down through every retry. No trial record is
    written for the aborted attempt, so a restarted run picks the
    question up cleanly instead of grading a network failure."""


def _network_death(exc: BaseException) -> bool:
    exc_seen = 0
    cause: BaseException | None = exc
    while cause is not None and exc_seen < 6:
        if type(cause).__name__ in NETWORK_ERROR_NAMES:
            return True
        cause = cause.__cause__ or cause.__context__
        exc_seen += 1
    return False


RAW_BODY = """你是数据查询助手，只能通过工具访问数据库。
需要表结构时先调用 get_schema。
用 run_sql 执行只读 SELECT 查询并核对结果。
探索结果在 DuckDB 上执行，但最终 SQL 将在 SQLite 上评定：
请避免 DuckDB 独有函数与写法，保持 SQLite 兼容语法。
得到结果后给出最终回答：先用一段话说明结论，结论里直接写结果集里的实际数值，
再用 ```sql 围栏给出最终 SQL。"""

# 语义臂没有自己的提示词：形态与提示全部来自产品 profile
# （contracts/bird/profiles.yaml），由 assemble_bundle 装配——
# bench 只提供数据源连接与客户契约，不绕过产品的装配路径。

# The deployment profile the semantic arm evaluates. It is product
# configuration (a reviewed YAML file), loaded once per run.
SEMANTIC_PROFILE_NAME = "bird_semantic"


@dataclass(frozen=True)
class BirdTask:
    question_id: int
    db_id: str
    question: str
    evidence: str
    golden_sql: str
    difficulty: str

    @property
    def qid(self) -> str:
        return f"bird-{self.question_id}"


def load_bird_dev(path: Path) -> tuple[BirdTask, ...]:
    """dev.json is an array of task records. Every field the grader
    depends on is validated here — a half-loaded pool would grade
    against empty goldens and print a number nobody can trace."""
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise EvalDataError(f"{path}: dev.json 顶层必须是数组")
    tasks: dict[int, BirdTask] = {}
    for rec in records:
        qid = rec.get("question_id")
        db_id = rec.get("db_id")
        question = rec.get("question")
        sql = rec.get("SQL")
        if not isinstance(qid, int) or not db_id or not question or not sql:
            raise EvalDataError(f"{path}: 题目缺 question_id/db_id/question/SQL")
        if rec.get("difficulty") not in DIFFICULTIES:
            raise EvalDataError(
                f"bird-{qid}: 未知难度 {rec.get('difficulty')!r}"
                f"（可用：{'/'.join(DIFFICULTIES)}）"
            )
        if qid in tasks:
            raise EvalDataError(f"{path}: question_id {qid} 重复")
        tasks[qid] = BirdTask(
            question_id=qid,
            db_id=str(db_id),
            question=str(question),
            evidence=str(rec.get("evidence") or ""),
            golden_sql=str(sql),
            difficulty=str(rec["difficulty"]),
        )
    if not tasks:
        raise EvalDataError(f"{path}: dev.json 为空")
    return tuple(tasks[key] for key in sorted(tasks))


def select_tasks(
    tasks: Sequence[BirdTask], selection_path: Path | None
) -> tuple[BirdTask, ...]:
    """A selection file lists question ids in the order to run them.
    An id dev.json does not know refuses loudly — a silently dropped
    question would turn the reported pool into a different pool."""
    if selection_path is None:
        return tuple(tasks)
    by_id = {task.question_id: task for task in tasks}
    out: list[BirdTask] = []
    try:
        lines = selection_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise EvalDataError(f"选题文件不可读：{selection_path}（{exc}）") from exc
    for line in lines:
        if not line.strip():
            continue
        try:
            qid = int(json.loads(line)["question_id"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise EvalDataError(
                f"{selection_path}: 无法解析选题行 {line[:60]!r}"
            ) from exc
        if qid not in by_id:
            raise EvalDataError(f"{selection_path}: dev.json 中没有 question_id={qid}")
        out.append(by_id[qid])
    if not out:
        raise EvalDataError(f"{selection_path}: 选题为空")
    return tuple(out)


def make_smoke(
    tasks: Sequence[BirdTask],
    *,
    n: int = 100,
    seed: int = SMOKE_SEED,
    out_path: Path,
) -> tuple[BirdTask, ...]:
    """Stratified by the benchmark's own difficulty labels in their
    dev-set proportions. The written list stores ids only — the golden
    SQL never leaves var/bird, so a selection committed to the repo
    cannot leak answers into a development loop."""
    buckets: dict[str, list[BirdTask]] = {d: [] for d in DIFFICULTIES}
    for task in tasks:
        buckets[task.difficulty].append(task)
    total = len(tasks)
    if not 0 < n <= total:
        raise EvalDataError(f"烟雾样本量 {n} 不在 1..{total} 内")
    rng = random.Random(seed)
    take: dict[str, int] = {}
    running = 0
    for i, diff in enumerate(DIFFICULTIES):
        if i == len(DIFFICULTIES) - 1:
            k = n - running
        else:
            k = round(n * len(buckets[diff]) / total)
            running += k
        take[diff] = min(k, len(buckets[diff]))
    spare = n - sum(take.values())
    order = sorted(DIFFICULTIES, key=lambda d: -len(buckets[d]))
    while spare > 0:
        progressed = False
        for diff in order:
            if spare == 0:
                break
            if len(buckets[diff]) > take[diff]:
                take[diff] += 1
                spare -= 1
                progressed = True
        if not progressed:
            raise EvalDataError(f"题库不足 {n} 题：{take}")
    picked: list[BirdTask] = []
    for diff in DIFFICULTIES:
        picked.extend(rng.sample(buckets[diff], take[diff]))
    picked.sort(key=lambda task: task.question_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for task in picked:
            fh.write(
                json.dumps(
                    {
                        "question_id": task.question_id,
                        "db_id": task.db_id,
                        "difficulty": task.difficulty,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    return tuple(picked)


# ---------------------------------------------------------------------------
# What BIRD ships, read the way the two arms need it
# ---------------------------------------------------------------------------


def _open_sqlite(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(name) for (name,) in rows]


def _sqlite_family(declared: str) -> str:
    """SQLite's declared types are free text; the contract speaks seven
    families. Anything unmappable lands in varchar rather than failing
    the whole arm over one exotic column."""
    d = (declared or "").upper()
    if "INT" in d:
        return "integer"
    if "BOOL" in d:
        return "boolean"
    if "DATETIME" in d or "TIMESTAMP" in d or "TIME" in d:
        return "timestamp"
    if "DATE" in d:
        return "date"
    if "DEC" in d or "NUM" in d:
        return "decimal"
    if "REAL" in d or "FLOA" in d or "DOUB" in d:
        return "float"
    return "varchar"


def _load_dev_tables(path: Path) -> dict[str, dict]:
    """dev_tables.json, one entry per database. The column descriptions
    are the benchmark's own curation — the richest outside knowledge it
    ships. Both arms read them as docs; only the semantic arm also
    promotes them into the contract as column notes."""
    records = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise EvalDataError(f"{path}: dev_tables.json 顶层必须是数组")
    return {str(entry.get("db_id")): entry for entry in records}


def _column_notes(entry: dict) -> dict[str, dict[str, str]]:
    """column_names is [[table_index, column], ...] with index -1 the
    '*' root; descriptions parallel it. Only non-empty descriptions
    become notes — an empty note is the absence of curation, not a
    claim that a column means nothing."""
    names = entry.get("column_names") or []
    descs = entry.get("column_descriptions") or []
    tables = entry.get("table_names") or []
    out: dict[str, dict[str, str]] = {str(table): {} for table in tables}
    for i, item in enumerate(names):
        if not isinstance(item, list) or len(item) != 2:
            continue
        tidx, column = item
        if not isinstance(tidx, int) or not 0 <= tidx < len(tables):
            continue
        desc = str(descs[i]).strip() if i < len(descs) else ""
        if desc:
            out.setdefault(str(tables[tidx]), {})[str(column)] = desc
    return out


def _table_descriptions(db_dir: Path) -> dict[str, dict[str, str]]:
    """database_description/ holds one CSV per table — the benchmark's
    richest curation: original_column_name, column_name (a renaming that
    never reaches the physical schema), column_description and, most
    valuable, value_description (enum semantics — the caliber facts
    TABLE_DOCS carries for Southwind). The physical name is
    original_column_name; a description that answered to the renamed
    column would never match a real one."""
    root = db_dir / "database_description"
    if not root.is_dir():
        return {}
    out: dict[str, dict[str, str]] = {}
    for path in sorted(root.glob("*.csv")):
        table = path.stem
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # The benchmark's CSVs are not uniformly UTF-8; a latin-1
            # byte read loses nothing the grade depends on.
            text = raw.decode("latin-1")
        notes: dict[str, str] = {}
        for row in csv.DictReader(io.StringIO(text)):
            physical = (row.get("original_column_name") or "").strip()
            if not physical:
                continue
            desc = (row.get("column_description") or "").strip()
            values = (row.get("value_description") or "").strip()
            if values and values.lower() != desc.lower():
                note = f"{desc}（取值：{values}）" if desc else f"取值：{values}"
            else:
                note = desc
            if note:
                notes[physical] = note
        if notes:
            out[table] = notes
    return out


def _merged_notes(db_dir: Path, entry: dict) -> dict[str, dict[str, str]]:
    """Two curation sources, one precedence: the per-table description
    CSVs win (they carry value semantics); dev_tables.json fills the
    tables a release left undescribed. A missing source is the absence
    of curation, not an error — the arms run on what BIRD ships."""
    notes = _column_notes(entry)
    notes.update(_table_descriptions(db_dir))
    return notes


def physical_pairs_from_manifest(manifest: Manifest) -> frozenset[frozenset[str]]:
    """The physical join-key pairs a contract declares: one pair per
    join key, addressed `Table.column` on both sides — the same spelling
    bird_manifest synthesizes from SQLite's FK declarations, so the
    dry-plan relationship check accepts the YAML contract's joins
    exactly as it accepts the synthesized ones (parallel keys ride
    inside one relationship's join_keys)."""
    return frozenset(
        frozenset({f"{rel.left}.{key.left}", f"{rel.right}.{key.right}"})
        for rel in manifest.relationships
        for key in rel.join_keys
    )


def bird_table_docs(sqlite_path: Path, dev_tables_entry: dict) -> dict[str, str]:
    """The physical face for one BIRD database: real column names, real
    types, primary keys, FK arrows, and the benchmark's own
    descriptions — the same block-per-table shape TABLE_DOCS uses,
    curated the same way: structural facts only."""
    notes = _merged_notes(sqlite_path.parent, dev_tables_entry)
    conn = _open_sqlite(sqlite_path)
    try:
        blocks: dict[str, str] = {}
        for table in _sqlite_tables(conn):
            info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            pk = {str(row[1]) for row in info if row[5]}
            fk_target = {
                str(row[3]): (str(row[2]), str(row[4]))
                for row in conn.execute(
                    f'PRAGMA foreign_key_list("{table}")'
                ).fetchall()
            }
            cells = []
            for row in info:
                name, decl = str(row[1]), str(row[2] or "")
                cell = f"{name} {decl or 'TEXT'}"
                if name in pk:
                    cell += " 主键"
                if name in fk_target:
                    parent_table, parent_col = fk_target[name]
                    cell += f" → {parent_table}.{parent_col or name}"
                desc = notes.get(table, {}).get(name, "")
                if desc:
                    cell += f"（{desc}）"
                cells.append(cell)
            blocks[table] = f"{table}(\n  " + ",\n  ".join(cells) + "\n)"
        return blocks
    finally:
        conn.close()


def bird_manifest(
    sqlite_path: Path, dev_tables_entry: dict
) -> tuple[Manifest, frozenset[frozenset[str]]]:
    """The semantic face, assembled from what BIRD itself ships: column
    descriptions become notes, declared foreign keys become
    relationships. No metrics — a caliber is the one thing the
    benchmark does not curate, and inventing one would grade the
    generator instead of the system.

    Every foreign key SQLite declares also lands in a second set of
    physical join-key pairs, returned beside the manifest: parallel
    keys (home and away team) are real physical facts the dry-plan
    relationship check must accept, while the relationship graph still
    gets one relationship per table pair — the graph solver refuses
    parallel edges, so the extra keys ride along inside the one
    relationship's join_keys. Self-referential keys stay out of both
    (the graph cannot join a model to itself), and a FK to an absent
    parent table or a parent with no primary key is skipped rather
    than half-declared.

    The returned pairs carry `Table.column` addresses on both sides,
    instance-suffix-free, in the same spelling the gate's
    `_base_address` produces."""
    notes = _merged_notes(sqlite_path.parent, dev_tables_entry)
    conn = _open_sqlite(sqlite_path)
    try:
        tables = _sqlite_tables(conn)
        table_by_lower = {table.lower(): table for table in tables}
        pk_of = {
            table: next(
                (
                    str(row[1])
                    for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                    if row[5]
                ),
                "",
            )
            for table in tables
        }
        models: list[SemanticModel] = []
        relationships: list[Relationship] = []
        physical_pairs: set[frozenset[str]] = set()
        # One relationship per table pair; SQLite's parallel FK groups
        # (Match->Player declares 22) merge their key pairs into it.
        rel_by_pair: dict[frozenset[str], dict] = {}
        for table in tables:
            columns = tuple(
                Column(
                    name=str(row[1]),
                    type=_sqlite_family(str(row[2] or "")),
                    note=notes.get(table, {}).get(str(row[1]), ""),
                )
                for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            )
            models.append(SemanticModel(table, table, columns))
            fk_groups: dict[int, list[sqlite3.Row | tuple]] = {}
            for row in conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchall():
                fk_groups.setdefault(int(row[0]), []).append(row)
            for group in fk_groups.values():
                # A parent spelled differently from sqlite_master (League's
                # DDL says `country`) resolves by case only; a parent that
                # is not a table in this database at all is skipped.
                declared_parent = str(group[0][2])
                parent = table_by_lower.get(declared_parent.lower())
                if parent is None or parent == table:
                    continue
                # `to` is None when the FK references the parent's implicit
                # rowid; PRAGMA reports the gap, the parent's primary key
                # fills it. A stringified None would poison the pair.
                usable = True
                join_keys: list[JoinKey] = []
                for row in group:
                    parent_col = str(row[4]) if row[4] is not None else pk_of[parent]
                    if not parent_col:
                        usable = False
                        break
                    join_keys.append(JoinKey(str(row[3]), parent_col))
                if not usable or not join_keys:
                    continue
                pair = frozenset({table, parent})
                physical_pairs.update(
                    frozenset({f"{table}.{k.left}", f"{parent}.{k.right}"})
                    for k in join_keys
                )
                existing = rel_by_pair.get(pair)
                if existing is None:
                    rel_by_pair[pair] = {
                        "table": table,
                        "parent": parent,
                        "keys": list(join_keys),
                    }
                else:
                    existing["keys"].extend(join_keys)
        for spec in rel_by_pair.values():
            relationships.append(
                Relationship(
                    name=f"{spec['table']}__{spec['parent']}",
                    left=spec["table"],
                    right=spec["parent"],
                    join_keys=tuple(spec["keys"]),
                    cardinality="many_to_one",
                )
            )
    finally:
        conn.close()
    return (
        Manifest(
            name=str(dev_tables_entry.get("db_id") or sqlite_path.parent.name),
            models=tuple(models),
            relationships=tuple(relationships),
        ),
        frozenset(physical_pairs),
    )


def _probe_column_kinds(
    source: sqlite3.Connection, table: str, columns: list[str]
) -> dict[str, set[str]]:
    """What SQLite actually stores, not what the DDL claims. BIRD ships
    columns declared INTEGER holding floats (european_football_2's
    heights); DuckDB's strict conversion refuses those, and a table that
    cannot load is a blind spot the model keeps hitting. typeof() is
    sampled over the head of the table — the fallback below covers a
    mixed type the sample missed."""
    kinds = {column: set() for column in columns}
    if not columns:
        return kinds
    expr = ", ".join(f'typeof("{column}")' for column in columns)
    for row in source.execute(f'SELECT {expr} FROM "{table}" LIMIT 5000'):
        for column, kind in zip(columns, row, strict=False):
            if kind != "null":
                kinds[column].add(str(kind))
    return kinds


def _duck_cast_type(kinds: set[str]) -> str:
    """The DuckDB type that holds every SQLite kind the column carries.
    integer+real widens to DOUBLE (lossless); anything touching text or
    blob lands in VARCHAR — comparisons become string comparisons, which
    is worse than a typed read but far better than a table that cannot
    be loaded at all."""
    if not kinds or kinds - {"integer", "real", "text", "blob", "null"}:
        return "VARCHAR"
    if "text" in kinds or "blob" in kinds:
        return "VARCHAR"
    if "real" in kinds:
        return "DOUBLE"
    return "BIGINT"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _materialize_table(
    conn: duckdb.DuckDBPyConnection,
    source: sqlite3.Connection,
    table: str,
) -> None:
    safe = _quote(table)
    columns = [
        str(row[1])
        for row in source.execute(f'PRAGMA table_info("{table}")').fetchall()
    ]
    if not columns:
        conn.execute(f"CREATE TABLE {safe} AS SELECT * FROM bird_src.{safe}")
        return
    kinds = _probe_column_kinds(source, table, columns)
    projection = ", ".join(
        f"CAST({_quote(column)} AS {_duck_cast_type(kinds[column])}) "
        f"AS {_quote(column)}"
        for column in columns
    )
    select = f"CREATE TABLE {safe} AS SELECT {projection} FROM bird_src.{safe}"
    try:
        conn.execute(select)
    except duckdb.Error:
        # The head sample missed a mixed type. A fully textual table is
        # still explorable — stringly comparisons beat a blind spot.
        text_projection = ", ".join(
            f"CAST({_quote(column)} AS VARCHAR) AS {_quote(column)}"
            for column in columns
        )
        conn.execute(
            f"CREATE TABLE {safe} AS SELECT {text_projection} FROM bird_src.{safe}"
        )


def load_sqlite_into_duckdb(sqlite_path: Path) -> duckdb.DuckDBPyConnection:
    """BIRD ships SQLite files; the agent explores through DuckDB.
    Tables are materialized once per database (CREATE TABLE AS SELECT),
    not read as views, so a result verified at trial 1 describes the
    same data at trial 100. threads=1 keeps one execution plan per
    statement, for the same reproducibility reason db.connect() pins
    it. The extension download happens once, on the first ATTACH."""
    conn = duckdb.connect(":memory:")
    try:
        conn.install_extension("sqlite")
        conn.load_extension("sqlite")
    except Exception as exc:  # noqa: BLE001 — surfaced with a fix hint
        conn.close()
        raise EvalDataError(
            "DuckDB 的 sqlite 扩展不可用：首次使用需要联网下载一次，"
            f"或检查扩展目录权限（{exc}）"
        ) from exc
    try:
        # The scanner converts by the column's DECLARED type and refuses
        # a declared-INTEGER column holding floats — at scan time, where
        # no outer CAST can help. Reading everything as text moves the
        # conversion into the projection, where the probe's ground
        # truth (not the DDL's claim) picks the target type.
        conn.execute("SET sqlite_all_varchar = true")
        escaped = str(sqlite_path.resolve()).replace("'", "''")
        conn.execute(f"ATTACH '{escaped}' AS bird_src (READ_ONLY)")
        conn.execute("SET threads = 1")
        source = _open_sqlite(sqlite_path)
        try:
            tables = _sqlite_tables(source)
            for table in tables:
                _materialize_table(conn, source, table)
        finally:
            source.close()
        conn.execute("DETACH bird_src")
    except Exception:
        conn.close()
        raise
    return conn


# ---------------------------------------------------------------------------
# The official grade
# ---------------------------------------------------------------------------


def bird_exec_match(pred_rows: Sequence[tuple], gold_rows: Sequence[tuple]) -> bool:
    """The official comparison, verbatim semantics: set() equality. Row
    order never matters and duplicate rows collapse — [(1,), (1,)]
    equals [(1,)] under this rule, where judge.equivalent would report
    a row-count mismatch. Two calibers, two numbers; never mix them.
    A value the official script could not hash (a BLOB) fails here the
    way it fails there: an exception, scored zero."""
    try:
        return set(pred_rows) == set(gold_rows)
    except TypeError:
        return False


# 投影枚举的列数上限：结果集超过这个宽度时，宽松匹配退回 False——
# 宽表不是"多给了上下文列"的形状问题，枚举也撑不住组合爆炸。
_LOOSE_MAX_COLS = 6


def bird_loose_match(
    pred_rows: Sequence[tuple], gold_rows: Sequence[tuple]
) -> bool | None:
    """The human-review caliber: extra columns are presentation, not
    error. A model that answers "the three lowest rates, with the
    school names they belong to" is BETTER than a gold that returns
    bare numbers — the official rule scores it zero. qid=1 的实例。

    Rule: row multiset (deduped, order-free — the official set()
    semantics) must agree in size, and some projection of the pred
    columns onto the gold column count must equal the gold rows. The
    projection search is over permutations, so column ORDER may differ
    too — gold's single column may be pred's fourth.

    Returns None when the case is undecidable (unhashable values, or
    width beyond the enumeration cap) — the caller records that as its
    own fact instead of collapsing it into wrong.
    """
    try:
        gold_set = set(gold_rows)
        pred_set = set(pred_rows)
    except TypeError:
        return None
    if not gold_set or not pred_set:
        return len(gold_set) == len(pred_set)
    k = len(next(iter(gold_set)))
    m = len(next(iter(pred_set)))
    if len(pred_set) != len(gold_set) or m < k:
        return False
    if m == k:
        return pred_set == gold_set
    if m > _LOOSE_MAX_COLS or k > _LOOSE_MAX_COLS:
        return None
    from itertools import permutations

    for cols in permutations(range(m), k):
        projected = {tuple(row[c] for c in cols) for row in pred_set}
        if projected == gold_set:
            return True
    return False


@dataclass(frozen=True)
class BirdGrade:
    status: Status
    ok: bool
    detail: str = ""
    engine: str = "sqlite"


def grade_bird(
    pred_sql: str | None,
    task: BirdTask,
    sqlite_path: Path,
    *,
    timeout_s: float = GRADE_TIMEOUT_S,
    golden_timeout_s: float = GOLDEN_TIMEOUT_S,
) -> BirdGrade:
    """The grade comes from SQLite — the engine the benchmark scores
    with, not the DuckDB the agent explored on. A dialect slip
    (a DuckDB-only function, a different literal syntax) therefore
    lands in sql_error carrying the engine's own message, never in
    wrong_result: those two facts have different fixes.

    标准答案预算独立且宽裕（bird-518 的标准答案在 card_games 上实测 115s，
    30s 的 pred 纪律杀不到它）。标准答案自身执行失败不抛异常炸掉整个
    运行——那是题库的问题，不是这一题答案的问题；降级为
    golden_error 记录在案，运行继续。"""
    if not (pred_sql or "").strip():
        return BirdGrade("no_sql", False, "最终回复中没有 ```sql 围栏")
    conn = _open_sqlite(sqlite_path)
    timer = threading.Timer(timeout_s, conn.interrupt)
    timer.start()
    try:
        try:
            pred_rows = conn.execute(pred_sql).fetchall()
        except sqlite3.Error as exc:
            message = str(exc) or exc.__class__.__name__
            first = message.splitlines()[0][:160]
            return BirdGrade("sql_error", False, f"sqlite: {first}")
        timer.cancel()
        gold_timer = threading.Timer(golden_timeout_s, conn.interrupt)
        gold_timer.start()
        try:
            gold_rows = conn.execute(task.golden_sql).fetchall()
        except sqlite3.Error as exc:
            message = str(exc) or exc.__class__.__name__
            first = message.splitlines()[0][:160]
            return BirdGrade("golden_error", False, f"golden: {first}")
        finally:
            gold_timer.cancel()
    finally:
        timer.cancel()
        conn.close()
    ok = bird_exec_match(pred_rows, gold_rows)
    return BirdGrade(
        "ok" if ok else "wrong_result",
        ok,
        f"rows={len(pred_rows)}/{len(gold_rows)}",
    )


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


class BirdBench:
    """One run, one or two arms, over a selected pool.

    Per-database DuckDB connections, docs and manifests are cached: the
    same database serves many questions, and re-attaching per question
    would measure the harness, not the system. Everything cached is
    closed when `run` returns — a long serial run must not hold one
    connection per question.
    """

    def __init__(
        self,
        tasks: Sequence[BirdTask],
        *,
        data_root: Path,
        out_root: Path,
        model_factory: Callable[[], AgentModel],
        arms: Sequence[Arm] = ARMS,
        budget: Budget | None = None,
        repeats: int = 1,
        query_timeout_s: float = 30.0,
        grade_timeout_s: float = GRADE_TIMEOUT_S,
        judge_factory: Callable[[], AgentModel] | None = None,
        judge_model_name: str = "scripted",
        fresh: bool = False,
        contracts_dir: Path | None = None,
    ) -> None:
        if repeats < 1:
            raise EvalDataError("repeats must be >= 1")
        unknown = [arm for arm in arms if arm not in ARMS]
        if unknown:
            raise EvalDataError(f"未知组 {unknown}（可用：{'/'.join(ARMS)}）")
        if not tasks:
            raise EvalDataError("选题为空")
        self._tasks = tuple(tasks)
        self._data_root = data_root
        self._out_root = out_root
        self._model_factory = model_factory
        self._arms = tuple(arms)
        self._budget = budget or Budget()
        self._repeats = repeats
        self._query_timeout_s = query_timeout_s
        self._grade_timeout_s = grade_timeout_s
        self._judge_factory = judge_factory
        self._judge_model_name = judge_model_name
        self._fresh = fresh
        self._subjects = SubjectContext()
        self._subjects.bind(Subject("admin"))
        self._dev_tables = _load_dev_tables(data_root / "dev_tables.json")
        # The customer's curated contracts ship with the product, not the
        # dataset download; a missing directory means no engagement yet,
        # and the semantic arm then runs on the synthesized manifest.
        self._contracts_dir = (
            contracts_dir
            if contracts_dir is not None
            else Path(__file__).resolve().parent.parent / "contracts" / "bird"
        )
        self._connectors: dict[str, Connector] = {}
        self._docs: dict[str, dict[str, str]] = {}
        self._manifests: dict[str, tuple[Manifest, frozenset[frozenset[str]]]] = {}
        self._semantic_profile: Profile | None = None

    # -- per-database material, built once, closed on exit -------------

    def _db_dir(self, db_id: str) -> Path:
        db_dir = self._data_root / "dev_databases" / db_id
        if not db_dir.is_dir():
            raise EvalDataError(f"数据目录不存在：{db_dir}")
        return db_dir

    def _sqlite_path(self, db_id: str) -> Path:
        path = self._db_dir(db_id) / f"{db_id}.sqlite"
        if not path.is_file():
            raise EvalDataError(f"数据库文件不存在：{path}")
        return path

    def _entry(self, db_id: str) -> dict:
        entry = self._dev_tables.get(db_id)
        if entry is None:
            raise EvalDataError(f"dev_tables.json 没有 {db_id} 的条目")
        return entry

    def _docs_for(self, db_id: str) -> dict[str, str]:
        if db_id not in self._docs:
            self._docs[db_id] = bird_table_docs(
                self._sqlite_path(db_id), self._entry(db_id)
            )
        return self._docs[db_id]

    def _manifest_for(self, db_id: str) -> tuple[Manifest, frozenset[frozenset[str]]]:
        if db_id not in self._manifests:
            # The customer's contract is the source when it exists — a
            # reviewable YAML manifest, loaded by the same strict reader
            # as every other contract. The synthesis below is the
            # fallback for datasets nobody has engaged yet: it ships
            # BIRD's own descriptions but none of the customer's
            # calibers, which is exactly the gap an engagement closes.
            path = self._contracts_dir / f"{db_id}.yaml"
            if path.is_file():
                manifest = load_manifest(path)
                self._manifests[db_id] = (
                    manifest,
                    physical_pairs_from_manifest(manifest),
                )
            else:
                self._manifests[db_id] = bird_manifest(
                    self._sqlite_path(db_id), self._entry(db_id)
                )
        return self._manifests[db_id]

    def _connector_for(self, db_id: str) -> Connector:
        """One connector per database, over the customer's engine. BIRD
        ships SQLite files; the runtime speaks to them through the
        Connector protocol, so execution and grading share one engine and
        the dialect gap structurally cannot arise. `load_sqlite_into_duckdb`
        remains for callers that need a DuckDB fixture, not for trials."""
        if db_id not in self._connectors:
            from agentdatum.connectors import get_connector

            self._connectors[db_id] = get_connector(
                "sqlite",
                None,
                sqlite_path=self._sqlite_path(db_id),
                timeout_s=self._query_timeout_s,
            )
        return self._connectors[db_id]

    # -- assembly and one trial ----------------------------------------

    def _registry(self, db_id: str) -> ToolRegistry:
        """The control arm's face, assembled here on purpose. It is a
        benchmark-only configuration (the E8 arm, by user decision): no
        contract, no gate — exactly two tools. The semantic arm never
        touches this path; it assembles through the product's
        assemble_bundle below, which is the same entry a customer
        deployment takes."""
        connector = self._connector_for(db_id)
        docs = self._docs_for(db_id)
        registry = ToolRegistry()
        registry.register(
            GET_SCHEMA_SPEC,
            lambda tables=None, physical=False: get_schema(
                tables, physical, manifest=None, table_docs=docs
            ),
        )
        registry.register(
            RUN_SQL_SPEC,
            lambda sql, row_cap=ROW_CAP, timeout_s=self._query_timeout_s: run_sql(
                connector, sql, row_cap=row_cap, timeout_s=timeout_s
            ),
        )
        return registry

    def _profile(self) -> Profile:
        """The deployment shape the semantic arm evaluates — product
        configuration, declared in YAML next to the customer contracts
        and loaded by the same strict reader as every other profile."""
        if self._semantic_profile is None:
            path = self._contracts_dir / "profiles.yaml"
            if not path.is_file():
                raise EvalDataError(
                    f"{path}: 语义臂需要产品 profile 文件（形态声明），未找到"
                )
            profiles = load_profiles(path)
            if SEMANTIC_PROFILE_NAME not in profiles:
                raise EvalDataError(
                    f"{path}: 缺少形态 {SEMANTIC_PROFILE_NAME!r}"
                    f"（现有：{sorted(profiles)}）"
                )
            self._semantic_profile = profiles[SEMANTIC_PROFILE_NAME]
        return self._semantic_profile

    def _semantic_agent(self, db_id: str, store: SessionStore) -> Agent:
        """One product assembly per trial: the customer's contract (or,
        absent one, the synthesized manifest), the product's assembly
        entry, the deployment's own prompt and governance — bench adds
        nothing to the face. The budget alignment (replace below) keeps
        the two arms under identical ceilings; the shape stays the
        profile's."""
        manifest, _ = self._manifest_for(db_id)
        profile = replace(self._profile(), budget_default=self._budget)
        assembly = assemble_bundle(
            profile,
            connector=self._connector_for(db_id),
            model=self._model_factory(),
            store=store,
            manifest=manifest,
            grounding_enabled=False,
            table_docs=self._docs_for(db_id),
            retry_policy=BENCH_RETRY,
        )
        return assembly.agent

    def _judge_record(self, task: BirdTask, answer: str) -> dict[str, object]:
        try:
            verdict = LLMJudge(
                self._judge_factory(), model_name=self._judge_model_name
            ).judge(task, answer)
        except Exception as exc:
            # The judge is a diagnostic, never the arbiter. A gateway hiccup
            # must not discard a grade that was already computed, nor abort
            # the remaining trials in the run.
            return {
                "qid": task.qid,
                "score": None,
                "reason": f"judge_unavailable: {type(exc).__name__}",
                "mode": "answer",
                "model": self._judge_model_name,
                "parsed": False,
            }
        return verdict.to_dict()

    def _agent_for(self, arm: Arm, db_id: str, store: SessionStore) -> Agent:
        if arm == "semantic":
            return self._semantic_agent(db_id, store)
        return Agent(
            self._model_factory(),
            self._registry(db_id),
            store,
            budget=self._budget,
            system_body=RAW_BODY,
            subjects=self._subjects,
            grounding_enabled=False,
            retry_policy=BENCH_RETRY,
        )

    @staticmethod
    def _fresh_session_id(store: SessionStore, base: str) -> str:
        if not store.path(base).exists():
            return base
        # A killed run can leave an orphan session whose record was
        # never written; a fresh id keeps the append-only store intact
        # while the orphaned trial still gets re-run.
        attempt = 1
        while store.path(f"{base}.a{attempt}").exists():
            attempt += 1
        return f"{base}.a{attempt}"

    @staticmethod
    def _stop_error(store: SessionStore, session_id: str) -> dict | None:
        """The stop error a session recorded, if any — the transport's
        own classification of why a run died of `error`."""
        try:
            events = store.load(session_id).events
        except Exception:  # noqa: BLE001 — a run that died before its first event
            return None
        for event in reversed(events):
            if event.kind == "session_finished":
                error = event.payload.get("error")
                return error if isinstance(error, dict) else None
        return None

    def _run_trial(
        self,
        arm: Arm,
        task: BirdTask,
        repeat: int,
        store: SessionStore,
        records_path: Path,
    ) -> tuple[TrialResult, dict[str, object]]:
        base_session_id = f"{arm}.{task.qid}.r{repeat}"
        session_id = self._fresh_session_id(store, base_session_id)
        question = (
            f"{task.question}\n\n外部知识：{task.evidence}"
            if task.evidence
            else task.question
        )
        error = ""
        run = None
        for attempt in range(NETWORK_ATTEMPTS):
            agent = self._agent_for(arm, task.db_id, store)
            try:
                run = agent.answer(question, qid=task.qid, session_id=session_id)
            except Exception as exc:  # noqa: BLE001 — one dead question must not kill the pool
                if _network_death(exc):
                    if attempt == NETWORK_ATTEMPTS - 1:
                        raise NetworkDeadError(
                            f"网络出口在重试后仍不可用（{type(exc).__name__}），"
                            "中止本次运行：已完成的题已落盘，网络恢复后重跑同命令续跑"
                        ) from exc
                    time.sleep(NETWORK_RETRY_WAIT_S)
                    session_id = self._fresh_session_id(store, base_session_id)
                    continue
                final = ""
                stopped = "error"
                error = f"{type(exc).__name__}: {exc}"[:200]
                break
            if run.stopped == "error":
                stop_error = self._stop_error(store, session_id)
                stop_type = str((stop_error or {}).get("type", ""))
                if stop_type in NETWORK_ERROR_NAMES:
                    if attempt == NETWORK_ATTEMPTS - 1:
                        raise NetworkDeadError(
                            f"网络故障连续 {NETWORK_ATTEMPTS} 次未恢复（{stop_type}），"
                            "中止本次运行：已完成的题已落盘，网络恢复后重跑同命令续跑"
                        )
                    time.sleep(NETWORK_RETRY_WAIT_S)
                    session_id = self._fresh_session_id(store, base_session_id)
                    continue
                final = ""
                stopped = "error"
                error = json.dumps(stop_error, ensure_ascii=False)[:200]
                break
            final = run.final or ""
            stopped = run.stopped
            break
        assert run is not None or error, "the attempt loop always exits one way"
        pred_sql = extract_sql(final or "")
        grade = grade_bird(
            pred_sql,
            task,
            self._sqlite_path(task.db_id),
            timeout_s=self._grade_timeout_s,
        )
        try:
            events = store.load(session_id).events
        except Exception:  # noqa: BLE001 — a run that died before its first event
            events = []
        try:
            metrics = metrics_from_events(events, session_id=session_id)
        except Exception:  # noqa: BLE001 — no session_started, no trace: a zero bill
            metrics = RunMetrics(0, 0, 0, 0.0)
        record: dict[str, object] = {
            "arm": arm,
            "question_id": task.question_id,
            "db_id": task.db_id,
            "difficulty": task.difficulty,
            "repeat": repeat,
            "status": grade.status,
            "ok": grade.ok,
            "stopped": stopped,
            "detail": grade.detail,
            "gate_rejected": sum(
                1
                for event in events
                if event.kind in ("dry_plan_failed", "semantic_sql_rejected")
            ),
            "tokens": metrics.tokens,
            "turns": metrics.turns,
            "tool_calls": metrics.tool_calls,
            "wall_ms": round(metrics.wall_ms, 1),
            "session_id": session_id,
            "pred_sql": pred_sql or "",
        }
        if error:
            record["error"] = error
        if self._judge_factory is not None and not grade.ok:
            record["judge"] = self._judge_record(task, final)
        with records_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        trial = TrialResult(
            config=arm,
            qid=task.qid,
            kind="single",
            repeat=repeat,
            status=grade.status,
            stopped=stopped,
            metrics=metrics,
            session_id=session_id,
        )
        return trial, record

    # -- the arms --------------------------------------------------------

    def run(self) -> BirdReport:
        if self._fresh and self._out_root.exists():
            shutil.rmtree(self._out_root)
        self._out_root.mkdir(parents=True, exist_ok=True)
        trials: dict[str, tuple[TrialResult, ...]] = {}
        records: dict[str, tuple[dict[str, object], ...]] = {}
        skipped: dict[str, int] = {}
        try:
            for arm in self._arms:
                trials[arm], records[arm], skipped[arm] = self._run_arm(arm)
        finally:
            for connector in self._connectors.values():
                connector.close()
            self._connectors.clear()
        return BirdReport(
            tasks=self._tasks,
            arms=self._arms,
            trials=trials,
            records=records,
            skipped=skipped,
        )

    def _run_arm(
        self, arm: Arm
    ) -> tuple[tuple[TrialResult, ...], tuple[dict[str, object], ...], int]:
        records_path = self._out_root / f"trials-{arm}.jsonl"
        records: list[dict[str, object]] = []
        done: set[tuple[int, int]] = set()
        if records_path.is_file():
            for line in records_path.read_text(encoding="utf-8").splitlines():
                try:
                    record = json.loads(line)
                    done.add((int(record["question_id"]), int(record["repeat"])))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue  # a torn line from a killed run is re-run, not fatal
                records.append(record)
        store = SessionStore(self._out_root / "sessions" / arm)
        trials: list[TrialResult] = [
            self._trial_from_record(arm, record) for record in records
        ]
        skipped = 0
        for repeat in range(self._repeats):
            for task in self._tasks:
                if (task.question_id, repeat) in done:
                    skipped += 1
                    continue
                trial, record = self._run_trial(arm, task, repeat, store, records_path)
                trials.append(trial)
                records.append(record)
        return tuple(trials), tuple(records), skipped

    def _trial_from_record(self, arm: Arm, record: dict[str, object]) -> TrialResult:
        return TrialResult(
            config=arm,
            qid=f"bird-{int(record['question_id'])}",
            kind="single",
            repeat=int(record["repeat"]),
            status=str(record["status"]),
            stopped=str(record["stopped"]),
            metrics=RunMetrics(
                tokens=int(record["tokens"]),
                turns=int(record["turns"]),
                tool_calls=int(record["tool_calls"]),
                wall_ms=float(record["wall_ms"]),
            ),
            session_id=str(record["session_id"]),
        )


@dataclass(frozen=True)
class BirdReport:
    """Everything a run produced. EX tables and the judge column are
    views over the same records; no second copy of the outcomes exists
    for them to disagree with."""

    tasks: tuple[BirdTask, ...]
    arms: tuple[Arm, ...]
    trials: dict[str, tuple[TrialResult, ...]]
    records: dict[str, tuple[dict[str, object], ...]]
    skipped: dict[str, int]

    def _arm_table(self, arm: Arm) -> str:
        records = self.records[arm]
        rows = []
        for diff in (*DIFFICULTIES, "total"):
            cells = [
                record
                for record in records
                if diff == "total" or str(record["difficulty"]) == diff
            ]
            passed = sum(1 for record in cells if record["ok"])
            accuracy = f"{100 * passed / len(cells):.1f}%" if cells else "-"
            rows.append((diff, len(cells), passed, accuracy))
        return render_table(("difficulty", "count", "pass", "accuracy"), rows)

    def render(self) -> str:
        lines: list[str] = []
        for arm in self.arms:
            records = self.records[arm]
            wrong = [record for record in records if not record["ok"]]
            judged = [
                record
                for record in wrong
                if isinstance(record.get("judge"), dict)
                and record["judge"].get("score") is not None
            ]
            unavailable = sum(
                isinstance(record.get("judge"), dict)
                and record["judge"].get("score") is None
                for record in wrong
            )
            accepted = [
                record
                for record in judged
                if record["judge"].get("score") == 1 and record["judge"].get("parsed")
            ]
            gate = sum(int(record.get("gate_rejected", 0)) for record in records)
            lines.append(
                f"[BIRD] arm={arm}  n={len(records)}  "
                f"skipped={self.skipped.get(arm, 0)}"
            )
            lines.append(self._arm_table(arm))
            judge_line = (
                f"  judge 诊断: {len(accepted)}/{len(wrong)} 题经 judge 判可接受"
                f"（送评 {len(judged)}）；gate_rejected={gate}"
            )
            if unavailable:
                judge_line += f"；judge 不可用 {unavailable}"
            lines.append(judge_line)
            if self.trials[arm]:
                lines.append(CostLatencyReport.from_runs(self.trials[arm]).render())
        return "\n".join(lines)


__all__ = [
    "ARMS",
    "Arm",
    "DIFFICULTIES",
    "BirdBench",
    "BirdGrade",
    "BirdReport",
    "BirdTask",
    "bird_exec_match",
    "bird_manifest",
    "bird_table_docs",
    "grade_bird",
    "load_bird_dev",
    "load_sqlite_into_duckdb",
    "make_smoke",
    "select_tasks",
]
