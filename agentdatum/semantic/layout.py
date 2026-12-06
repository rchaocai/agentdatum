"""Contract directory layout: many reviewable files, one Manifest.

A single YAML file is pleasant to review at six models and 158 lines.
At a few dozen models every change lands in the same file, review
ownership disappears, and every merge conflicts with every other one.
ch29 splits the contract by construct, but splitting is only an editing
convention: the loader merges the shards into exactly the shape
`load_manifest()` reads and hands it to the same strict decoder and the
same reference validator. A directory that would be rejected as one
file is still rejected after the merge.

Three facts travel with the loaded objects. Every construct remembers
which file declared it, so a diff can point a reviewer at a path rather
than at a key. `contract.yaml` holds the list-level fields and the two
layout tables (metric domain, glossary slug) exactly once; a shard that
repeats `schema_version`, or a construct filed under the wrong domain,
is refused. And the layout tables are checked against the actual set of
metrics and calibers, so adding a measure without declaring where it
lives is a build failure instead of a silently invented filename.

`dump_contract_dir()` is the inverse write. It exists for the one-time
migration from the single file and for round-trip tests; after that the
directory is edited one file at a time, by hand or by a review tool.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from agentdatum.semantic.model import (
    SCHEMA_VERSION,
    Manifest,
    ManifestError,
    caliber_from_dict,
    manifest_from_dict,
    manifest_to_dict,
    validate_manifest,
)
from agentdatum.semantic.policy import policy_from_dict, validate_policies

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CONTRACT_DIR = ROOT / "fixtures" / "semantic" / "contract"
GOLDEN_QUESTIONS = ROOT / "fixtures" / "golden" / "questions.jsonl"

CONTRACT_FILE = "contract.yaml"
MODELS_DIR = "models"
METRICS_DIR = "metrics"
POLICIES_DIR = "policies"
GLOSSARY_DIR = "glossary"
RELATIONSHIPS_FILE = "relationships.yaml"
VIEWS_FILE = "views.yaml"

_ROOT_KEYS = frozenset(
    {"schema_version", "name", "metric_domains", "caliber_slugs", "order"}
)
_MODEL_KEYS = frozenset({"name", "table_reference", "columns"})
_COLUMN_KEYS = frozenset({"name", "type", "expression", "note"})
_METRIC_FILE_KEYS = frozenset({"domain", "metrics"})
_METRIC_KEYS = frozenset(
    {"name", "expression", "aggregation", "allowed_dimensions", "note"}
)
_RELATIONSHIP_FILE_KEYS = frozenset({"relationships"})
_RELATIONSHIP_KEYS = frozenset({"name", "left", "right", "join_keys", "cardinality"})
_JOIN_KEY_KEYS = frozenset({"left", "right"})
_VIEW_FILE_KEYS = frozenset({"views"})
_VIEW_KEYS = frozenset({"name", "query_ref", "note"})
_POLICY_FILE_KEYS = frozenset({"policies"})

_SLUG = re.compile(r"[a-z0-9_]+")

# In one YAML file the order of `models:` is incidental but observable:
# the compiler reads a tuple and the equality baseline compares it. Once
# the models live in separate files, filename order would silently become
# the tuple order. `order` in contract.yaml restores the declared order
# as an explicit, reviewable list-level field instead of hiding it in a
# filename convention.
ORDERED_CONSTRUCTS = ("models", "metrics", "policies", "calibers")

# The domain split is editing metadata, not semantics: a metric's domain
# never reaches the compiler. Declaring it once in contract.yaml keeps
# the filename of a changed metric stable across a PR, which is what
# makes `Change.path` a usable review address.
DEFAULT_METRIC_DOMAINS: Mapping[str, str] = MappingProxyType(
    {
        "营收": "revenue",
        "退款率": "revenue",
        "薪资": "hr",
        "销售额": "sales",
        "销量": "sales",
        "客单价": "sales",
        "订单数": "sales",
        "活跃客户数": "sales",
        "新增客户数": "sales",
    }
)
DEFAULT_CALIBER_SLUGS: Mapping[str, str] = MappingProxyType(
    {"头部用户": "head_user", "最近": "recent"}
)


class ContractError(ValueError):
    """A directory that cannot honestly be merged into one contract.

    The four fields follow the tool-contract rejection shape of ch07:
    callers branch on `kind`, never parse `message`. `details` carries
    the per-violation lines a reviewer has to act on.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        hint: str,
        *,
        details: Sequence[str] = (),
    ) -> None:
        super().__init__(f"[{kind}] {message}")
        self.kind = kind
        self.message = message
        self.hint = hint
        self.details = tuple(details)


def _reject_unknown(
    record: Mapping[str, Any], allowed: frozenset[str], where: str
) -> None:
    unknown = set(record) - set(allowed)
    if unknown:
        raise ContractError(
            "unknown_key",
            f"{where} 含未登记的键 {sorted(unknown)}",
            f"{where} 只接受 {sorted(allowed)}；未知的键不会被静默忽略",
        )


def _required(record: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in record:
        raise ContractError(
            "missing_key",
            f"{where} 缺少必填字段 {key!r}",
            f"在 {where} 补上 {key!r}",
        )
    return record[key]


def _mapping(value: object, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ContractError(
            "bad_shape",
            f"{where} 需要映射，实际是 {type(value).__name__}",
            f"把 {where} 写成键值映射",
        )
    return value


def _records(value: object, where: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        raise ContractError(
            "bad_shape",
            f"{where} 需要列表，实际是 {type(value).__name__}",
            f"把 {where} 写成逐条声明的列表",
        )
    return [_mapping(item, f"{where}[{i}]") for i, item in enumerate(value)]


@dataclass(frozen=True)
class LayoutMeta:
    """The editing tables from contract.yaml. A construct with no
    declared address is refused rather than written to an invented file:
    a filename the reviewer did not choose is a filename nobody owns."""

    metric_domains: Mapping[str, str]
    caliber_slugs: Mapping[str, str]
    order: Mapping[str, tuple[str, ...]]

    @classmethod
    def from_dict(cls, record: Mapping[str, Any], where: str) -> LayoutMeta:
        domains = _mapping(_required(record, "metric_domains", where), "metric_domains")
        slugs = _mapping(_required(record, "caliber_slugs", where), "caliber_slugs")
        for label, table in (("metric_domains", domains), ("caliber_slugs", slugs)):
            for key, value in table.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise ContractError(
                        "bad_layout_table",
                        f"{where}.{label} 的键值都必须是字符串",
                        "域名与 slug 写成小写 ASCII 字符串",
                    )
                if not _SLUG.fullmatch(value):
                    raise ContractError(
                        "bad_layout_slug",
                        f"{where}.{label}[{key!r}] 的 {value!r} 不是合法文件名",
                        "只用小写字母、数字与下划线，避免跨平台文件名规范化",
                    )
        raw_order = _mapping(_required(record, "order", where), f"{where}.order")
        _reject_unknown(raw_order, frozenset(ORDERED_CONSTRUCTS), f"{where}.order")
        order: dict[str, tuple[str, ...]] = {}
        for field in ORDERED_CONSTRUCTS:
            value = _required(raw_order, field, f"{where}.order")
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise ContractError(
                    "bad_order_table",
                    f"{where}.order.{field} 需要字符串列表",
                    "按清单顺序逐项写出名字",
                )
            if len(set(value)) != len(value):
                raise ContractError(
                    "duplicate_order_entry",
                    f"{where}.order.{field} 有重复项",
                    "一个名字在顺序表里只出现一次",
                )
            order[field] = tuple(value)
        return cls(
            MappingProxyType(dict(domains)),
            MappingProxyType(dict(slugs)),
            MappingProxyType(order),
        )

    def metric_file(self, name: str) -> str:
        domain = self.metric_domains.get(name)
        if domain is None:
            raise ContractError(
                "missing_layout_entry",
                f"指标 {name!r} 没有声明所属域",
                "在 contract.yaml 的 metric_domains 里补上这个指标及其域文件名",
            )
        return f"{METRICS_DIR}/{domain}.yaml"

    def caliber_file(self, term: str) -> str:
        slug = self.caliber_slugs.get(term)
        if slug is None:
            raise ContractError(
                "missing_layout_entry",
                f"口径 {term!r} 没有声明文件名",
                "在 contract.yaml 的 caliber_slugs 里补上这个术语及 ASCII slug",
            )
        return f"{GLOSSARY_DIR}/{slug}.yaml"

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_domains": dict(self.metric_domains),
            "caliber_slugs": dict(self.caliber_slugs),
            "order": {key: list(value) for key, value in self.order.items()},
        }


def order_from_manifest(manifest: Manifest) -> Mapping[str, tuple[str, ...]]:
    """Recover the list-level order a single YAML file carried implicitly."""
    return MappingProxyType(
        {
            "models": tuple(model.name for model in manifest.models),
            "metrics": tuple(metric.name for metric in manifest.metrics),
            "policies": tuple(policy.name for policy in manifest.policies),
            "calibers": tuple(caliber.term for caliber in manifest.calibers),
        }
    )


def default_layout(manifest: Manifest) -> LayoutMeta:
    return LayoutMeta(
        DEFAULT_METRIC_DOMAINS, DEFAULT_CALIBER_SLUGS, order_from_manifest(manifest)
    )


@dataclass(frozen=True)
class ContractTree:
    """The merged contract plus the address of every declaration.

    `sources` is keyed by `construct:name` — the same key `Change` uses
    in diff.py. It is the only link between a semantic change and a file
    path, so it is built by the loader itself, not reconstructed later
    from a filename convention.
    """

    root: Path
    manifest: Manifest
    layout: LayoutMeta
    sources: Mapping[str, str]
    files: tuple[str, ...]

    def path_of(self, construct: str, key: str) -> str:
        return self.sources.get(f"{construct}:{key}", "")


def _read_yaml(path: Path, where: str) -> Mapping[str, Any]:
    if not path.is_file():
        raise ContractError(
            "missing_shard",
            f"契约目录缺少 {where}",
            "检查文件名与目录结构；缺失的分片不会被当作空清单",
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return _mapping(raw, where)


def _check_item(record: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    _reject_unknown(record, allowed, where)


def _slug_of(path: Path) -> str:
    # A filename is an ASCII identifier; the Chinese term lives inside
    # the file. Keeping them separate avoids locale-dependent filenames.
    return path.stem


def _collect_models(
    root: Path, sources: dict[str, str], files: list[str]
) -> list[dict[str, Any]]:
    directory = root / MODELS_DIR
    paths = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if not paths:
        raise ContractError(
            "missing_shard",
            f"契约目录缺少 {MODELS_DIR}/*.yaml",
            "每个模型一个文件，文件名与模型名一致",
        )
    models: list[dict[str, Any]] = []
    for path in paths:
        rel = str(path.relative_to(root))
        files.append(rel)
        record = _read_yaml(path, rel)
        _reject_unknown(record, _MODEL_KEYS, rel)
        name = _required(record, "name", rel)
        if name != _slug_of(path):
            raise ContractError(
                "name_file_mismatch",
                f"{rel} 的 name={name!r} 与文件名 {_slug_of(path)!r} 不一致",
                "让文件名与模型名一致，评审才能按文件指认改动",
            )
        _required(record, "table_reference", rel)
        for i, column in enumerate(
            _records(record.get("columns") or [], f"{rel}.columns")
        ):
            _check_item(column, _COLUMN_KEYS, f"{rel}.columns[{i}]")
            _required(column, "name", f"{rel}.columns[{i}]")
            _required(column, "type", f"{rel}.columns[{i}]")
        _declare(sources, "model", str(name), rel)
        models.append(dict(record))
    return models


def _declare(sources: dict[str, str], construct: str, key: str, rel: str) -> None:
    token = f"{construct}:{key}"
    if token in sources:
        raise ContractError(
            "duplicate_declaration",
            f"{token} 在 {sources[token]} 与 {rel} 两处声明",
            "一个名字只能由一个文件声明；合并后重名与单文件重名同样不可接受",
            details=(sources[token], rel),
        )
    sources[token] = rel


def _collect_metrics(
    root: Path,
    layout: LayoutMeta,
    sources: dict[str, str],
    files: list[str],
) -> list[dict[str, Any]]:
    directory = root / METRICS_DIR
    paths = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if not paths:
        raise ContractError(
            "missing_shard",
            f"契约目录缺少 {METRICS_DIR}/*.yaml",
            "指标按业务域分文件，每个文件带 domain 与 metrics 两段",
        )
    metrics: list[dict[str, Any]] = []
    for path in paths:
        rel = str(path.relative_to(root))
        files.append(rel)
        record = _read_yaml(path, rel)
        _reject_unknown(record, _METRIC_FILE_KEYS, rel)
        domain = _required(record, "domain", rel)
        if domain != _slug_of(path):
            raise ContractError(
                "domain_file_mismatch",
                f"{rel} 的 domain={domain!r} 与文件名不一致",
                "让 domain 与文件名一致",
            )
        for i, item in enumerate(
            _records(_required(record, "metrics", rel), f"{rel}.metrics")
        ):
            where = f"{rel}.metrics[{i}]"
            _check_item(item, _METRIC_KEYS, where)
            name = str(_required(item, "name", where))
            expected = layout.metric_file(name)
            if expected != rel:
                raise ContractError(
                    "wrong_domain",
                    f"指标 {name!r} 应在 {expected}，实际写在 {rel}",
                    "按 contract.yaml 的 metric_domains 归位，或修改域表并同步评审",
                )
            _declare(sources, "metric", name, rel)
            metrics.append(dict(item))
    return metrics


def _collect_list_file(
    root: Path,
    filename: str,
    file_keys: frozenset[str],
    item_keys: frozenset[str],
    field: str,
    construct: str,
    name_key: str,
    sources: dict[str, str],
    files: list[str],
) -> list[dict[str, Any]]:
    rel = filename
    files.append(rel)
    record = _read_yaml(root / filename, rel)
    _reject_unknown(record, file_keys, rel)
    items: list[dict[str, Any]] = []
    for i, item in enumerate(_records(_required(record, field, rel), f"{rel}.{field}")):
        where = f"{rel}.{field}[{i}]"
        _check_item(item, item_keys, where)
        name = str(_required(item, name_key, where))
        if construct == "relationship":
            for j, pair in enumerate(
                _records(item.get("join_keys") or [], f"{where}.join_keys")
            ):
                _check_item(pair, _JOIN_KEY_KEYS, f"{where}.join_keys[{j}]")
        _declare(sources, construct, name, rel)
        items.append(dict(item))
    return items


def _collect_policies(
    root: Path, sources: dict[str, str], files: list[str]
) -> list[dict[str, Any]]:
    directory = root / POLICIES_DIR
    paths = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if not paths:
        raise ContractError(
            "missing_shard",
            f"契约目录缺少 {POLICIES_DIR}/*.yaml",
            "策略按主体域分文件；没有策略的目录也要显式写空列表",
        )
    rules: list[dict[str, Any]] = []
    for path in paths:
        rel = str(path.relative_to(root))
        files.append(rel)
        record = _read_yaml(path, rel)
        _reject_unknown(record, _POLICY_FILE_KEYS, rel)
        for i, item in enumerate(
            _records(_required(record, "policies", rel), f"{rel}.policies")
        ):
            where = f"{rel}.policies[{i}]"
            # The policy decoder is the one ch17's single-file loader
            # calls; shape errors die here rather than at assembly.
            rule = policy_from_dict(item, where)
            _declare(sources, "policy", rule.name, rel)
            rules.append(dict(item))
    return rules


def _collect_calibers(
    root: Path,
    layout: LayoutMeta,
    sources: dict[str, str],
    files: list[str],
) -> list[dict[str, Any]]:
    directory = root / GLOSSARY_DIR
    paths = sorted(directory.glob("*.yaml")) if directory.is_dir() else []
    if not paths:
        raise ContractError(
            "missing_shard",
            f"契约目录缺少 {GLOSSARY_DIR}/*.yaml",
            "每条口径一个文件；文件名由 contract.yaml 的 caliber_slugs 声明",
        )
    calibers: list[dict[str, Any]] = []
    for path in paths:
        rel = str(path.relative_to(root))
        files.append(rel)
        record = _read_yaml(path, rel)
        rule = caliber_from_dict(record, rel)
        expected = layout.caliber_file(rule.term)
        if expected != rel:
            raise ContractError(
                "wrong_slug",
                f"口径 {rule.term!r} 应在 {expected}，实际写在 {rel}",
                "按 contract.yaml 的 caliber_slugs 归位",
            )
        _declare(sources, "caliber", rule.term, rel)
        calibers.append(dict(record))
    return calibers


def verified_query_ids(path: Path | None = None) -> frozenset[str]:
    """The execution-verified pool a view's query_ref must resolve in."""
    source = path or GOLDEN_QUESTIONS
    return frozenset(
        json.loads(line)["qid"]
        for line in source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def load_contract_tree(path: Path | None = None) -> ContractTree:
    """Merge a directory of shards into one validated Manifest.

    Only `contract.yaml` may carry list-level fields. Every shard is
    strictly decoded, every declaration is recorded with its file, and
    the merged object goes through the same `manifest_from_dict`,
    `validate_manifest` and `validate_policies` a single file would.
    Splitting therefore cannot hide a duplicate name, a dangling
    reference or a repeated `schema_version` in the merge.
    """

    root = path or DEFAULT_CONTRACT_DIR
    if not root.is_dir():
        raise ContractError(
            "missing_contract_dir",
            f"契约目录 {root} 不存在",
            "先由 scripts/ch29_gen_contract.py 从单文件生成目录",
        )
    header = _read_yaml(root / CONTRACT_FILE, CONTRACT_FILE)
    _reject_unknown(header, _ROOT_KEYS, CONTRACT_FILE)
    version = _required(header, "schema_version", CONTRACT_FILE)
    if not isinstance(version, int) or isinstance(version, bool):
        raise ContractError(
            "bad_schema_version",
            f"{CONTRACT_FILE}.schema_version 需要整数，实际是 {version!r}",
            f"本实现读取版本 {SCHEMA_VERSION}",
        )
    if version != SCHEMA_VERSION:
        raise ContractError(
            "unsupported_schema_version",
            f"{CONTRACT_FILE}.schema_version={version}，本实现读取 {SCHEMA_VERSION}",
            "迁移目录布局并同步更新装载器，不要把未知版本压进旧形状",
        )
    name = _required(header, "name", CONTRACT_FILE)
    layout = LayoutMeta.from_dict(header, CONTRACT_FILE)

    sources: dict[str, str] = {}
    files: list[str] = [CONTRACT_FILE]
    models = _collect_models(root, sources, files)
    metrics = _collect_metrics(root, layout, sources, files)
    relationships = _collect_list_file(
        root,
        RELATIONSHIPS_FILE,
        _RELATIONSHIP_FILE_KEYS,
        _RELATIONSHIP_KEYS,
        "relationships",
        "relationship",
        "name",
        sources,
        files,
    )
    views = _collect_list_file(
        root,
        VIEWS_FILE,
        _VIEW_FILE_KEYS,
        _VIEW_KEYS,
        "views",
        "view",
        "name",
        sources,
        files,
    )
    policies = _collect_policies(root, sources, files)
    calibers = _collect_calibers(root, layout, sources, files)

    expected = {str(path.relative_to(root)) for path in sorted(root.rglob("*.yaml"))}
    unknown = expected - set(files)
    if unknown:
        raise ContractError(
            "unexpected_file",
            f"契约目录里有未登记的文件 {sorted(unknown)}",
            "拼错的文件名不会被静默忽略：改名或删掉它",
        )

    declared_domains = set(layout.metric_domains)
    actual_domains = {str(item["name"]) for item in metrics}
    declared_slugs = set(layout.caliber_slugs)
    actual_slugs = {str(item["term"]) for item in calibers}
    if declared_domains != actual_domains or declared_slugs != actual_slugs:
        raise ContractError(
            "layout_drift",
            "contract.yaml 的布局表与实际声明不一致",
            "增删指标或口径时同步更新 metric_domains / caliber_slugs",
            details=(
                f"domains: declared-only={sorted(declared_domains - actual_domains)} "
                f"actual-only={sorted(actual_domains - declared_domains)}",
                f"slugs: declared-only={sorted(declared_slugs - actual_slugs)} "
                f"actual-only={sorted(actual_slugs - declared_slugs)}",
            ),
        )

    ordered: dict[str, list[dict[str, Any]]] = {}
    for field, items, name_key in (
        ("models", models, "name"),
        ("metrics", metrics, "name"),
        ("policies", policies, "name"),
        ("calibers", calibers, "term"),
    ):
        declared = tuple(str(item[name_key]) for item in items)
        wanted = layout.order[field]
        if set(declared) != set(wanted) or len(declared) != len(wanted):
            raise ContractError(
                "order_drift",
                f"contract.yaml 的 order.{field} 与实际声明不一致",
                "增删声明时同步更新清单级顺序表；顺序是合并结果的一部分",
                details=(
                    f"declared-only={sorted(set(declared) - set(wanted))}",
                    f"order-only={sorted(set(wanted) - set(declared))}",
                ),
            )
        by_name = {str(item[name_key]): item for item in items}
        ordered[field] = [by_name[key] for key in wanted]

    merged: dict[str, Any] = {
        "schema_version": version,
        "name": name,
        "models": ordered["models"],
        "relationships": relationships,
        "metrics": ordered["metrics"],
        "views": views,
        "policies": ordered["policies"],
        "calibers": ordered["calibers"],
    }
    try:
        manifest = manifest_from_dict(merged, CONTRACT_FILE)
    except ManifestError as exc:
        raise ContractError(
            "invalid_contract",
            f"合并后的契约无法解码：{exc}",
            "按报错的路径修改对应分片文件",
        ) from exc

    details = [
        f"{item.path}: {item.problem} | 修法：{item.fix}"
        for item in validate_manifest(manifest, query_ids=verified_query_ids())
    ]
    details.extend(f"policy: {problem}" for problem in validate_policies(manifest))
    if details:
        raise ContractError(
            "invalid_contract",
            f"合并后的契约有 {len(details)} 处引用断链",
            "跨文件引用在合并后照旧检查；按逐条修法更新声明",
            details=tuple(details),
        )
    return ContractTree(
        root,
        manifest,
        layout,
        MappingProxyType(sources),
        tuple(sorted(files)),
    )


def load_contract_dir(path: Path | None = None) -> Manifest:
    """The directory counterpart of `load_manifest(path)`.

    Both readers produce one and the same frozen `Manifest` type; the
    compiler, the plan builder and the CI gates cannot tell them apart.
    """
    return load_contract_tree(path).manifest


def _write(path: Path, record: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(dict(record), allow_unicode=True, sort_keys=False, width=88),
        encoding="utf-8",
    )
    return path


def dump_contract_dir(
    manifest: Manifest,
    path: Path,
    *,
    layout: LayoutMeta | None = None,
) -> tuple[Path, ...]:
    """Write one Manifest back out as a directory of reviewable files.

    Used once to migrate the single-file fixture and by the round-trip
    tests. It never reads an existing directory to preserve comments —
    comments are not part of the contract, and a writer that preserved
    them would make the two loaders disagree about what was declared.
    """
    meta = layout or default_layout(manifest)
    data = manifest_to_dict(manifest)
    written: list[Path] = []
    header: dict[str, Any] = {
        "schema_version": manifest.schema_version,
        "name": manifest.name,
        **meta.to_dict(),
    }
    written.append(_write(path / CONTRACT_FILE, header))

    for model in data["models"]:
        written.append(_write(path / MODELS_DIR / f"{model['name']}.yaml", model))

    grouped: dict[str, list[dict[str, Any]]] = {}
    for metric in data["metrics"]:
        domain = Path(meta.metric_file(metric["name"])).stem
        grouped.setdefault(domain, []).append(metric)
    for domain, items in sorted(grouped.items()):
        written.append(
            _write(
                path / METRICS_DIR / f"{domain}.yaml",
                {"domain": domain, "metrics": items},
            )
        )

    written.append(
        _write(path / RELATIONSHIPS_FILE, {"relationships": data["relationships"]})
    )
    written.append(_write(path / VIEWS_FILE, {"views": data["views"]}))
    rules = data.get("policies") or []
    written.append(_write(path / POLICIES_DIR / "access.yaml", {"policies": rules}))
    for caliber in data.get("calibers") or []:
        slug = Path(meta.caliber_file(caliber["term"])).stem
        written.append(_write(path / GLOSSARY_DIR / f"{slug}.yaml", caliber))

    return tuple(sorted(written, key=lambda item: str(item.relative_to(path))))


def snapshot_files(root: Path) -> dict[str, str]:
    """Relative path → exact text. Comparing two snapshots yields the
    real changed-file set of a PR, independent of how the PR was built."""
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*.yaml"))
    }


def changed_files(
    before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[str, ...]:
    return tuple(
        sorted(
            key
            for key in before.keys() | after.keys()
            if before.get(key) != after.get(key)
        )
    )


__all__ = [
    "CONTRACT_FILE",
    "ContractError",
    "ContractTree",
    "DEFAULT_CONTRACT_DIR",
    "ORDERED_CONSTRUCTS",
    "LayoutMeta",
    "changed_files",
    "default_layout",
    "dump_contract_dir",
    "load_contract_dir",
    "load_contract_tree",
    "order_from_manifest",
    "snapshot_files",
    "verified_query_ids",
]
