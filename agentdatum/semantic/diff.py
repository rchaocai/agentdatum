"""Manifest diff and impact analysis: a change is a review address.

Comparing two YAML files as text tells a reviewer that bytes moved; it
does not tell them whether a caliber changed, whether the new definition
can still compile the old golden queries, or which regression items must
run. diff.py compares two `Manifest` objects by construct, classifies
every field change into additive / modification / breaking, and attaches
the declaring file path so the reviewer can be sent to the right shard.

The classification is a fixed rule table, not a judgement about how big
a change looks. Deleting a construct, changing an executable field
(expression, aggregation, join key, policy predicate, caliber default)
or shrinking a whitelist is breaking; prose fields are modifications;
adding a column or a dimension is additive. A breaking change requires a
business sign-off in ci.py, because CI can check that the new contract
is consistent and still cannot check that the new caliber is right.

Impact analysis closes the loop with ch24's layered suite. A reverse
index from metrics and models to regression qids says which items must
run for a given change. The index is authored data and therefore has a
coverage boundary: an additive construct no item mentions is reported
as uncovered rather than silently counted as green.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from agentdatum.semantic.layout import CONTRACT_FILE, ContractError
from agentdatum.semantic.model import Manifest

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_INDEX = ROOT / "fixtures" / "semantic" / "ch29_regression_index.jsonl"

ChangeKind = Literal["additive", "modification", "breaking"]
CHANGE_KINDS: tuple[ChangeKind, ...] = ("additive", "modification", "breaking")

# Metric expressions and dimensions address the contract, never the
# physical table. The same grammar is used by the ch17 compiler, so the
# reverse dependency walk sees exactly the models the compiler sees.
_MODEL_REF = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.[A-Za-z_][A-Za-z0-9_]*\b")

_PROSE_FIELDS = frozenset({"note", "description", "label"})
_CONSTRUCT_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("models", "model", "name"),
    ("relationships", "relationship", "name"),
    ("metrics", "metric", "name"),
    ("views", "view", "name"),
    ("policies", "policy", "name"),
    ("calibers", "caliber", "term"),
)
_ROOT_FIELDS = ("schema_version", "name")


@dataclass(frozen=True)
class Change:
    """One field-level difference between two contracts.

    `path` is the declaring shard on the new side (or the old side for a
    removal), so a review can be routed to a file. `token` doubles as
    the key a `Signoff.covers` entry must name.
    """

    kind: ChangeKind
    construct: str
    key: str
    field: str
    old: str
    new: str
    path: str
    rule: str

    @property
    def token(self) -> str:
        return f"{self.construct}:{self.key}"

    def render(self) -> str:
        return (
            f"  {self.kind:<12} {self.construct}:{self.key}.{self.field:<24} "
            f"{self.path or '-':<28} {self.rule}"
        )


def _text(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, str):
        return value
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    return str(value)


def _fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten one construct to comparable field addresses.

    A list element stays one address (`columns[4]`) whose value is the
    whole element; a changed element is then expanded into subfields in
    `_compare`. That keeps an added column as one additive change while
    still distinguishing a changed `note` from a changed `type`.
    """
    out: dict[str, Any] = {}
    for key, value in record.items():
        if isinstance(value, (list, tuple)):
            for i, item in enumerate(value):
                out[f"{key}[{i}]"] = item
        elif isinstance(value, Mapping):
            for sub, sub_value in value.items():
                out[f"{key}.{sub}"] = sub_value
        else:
            out[key] = value
    return out


def _leaf(field: str) -> str:
    return re.sub(r"\[\d+\]", "", field).rsplit(".", 1)[-1]


def _list_field(field: str) -> str:
    return re.sub(r"\[\d+\].*$", "", field)


def _added_kind(field: str) -> tuple[ChangeKind, str]:
    base = _list_field(field)
    if base == "columns":
        return "additive", "added_column"
    if base == "allowed_dimensions":
        return "additive", "added_dimension"
    if base == "aliases":
        return "modification", "added_alias"
    if base in {"options", "join_keys"}:
        return "breaking", "added_" + base
    return "additive", "added_field"


def _removed_kind(field: str) -> tuple[ChangeKind, str]:
    base = _list_field(field)
    if base in {"columns", "allowed_dimensions", "aliases", "options", "join_keys"}:
        return "breaking", "removed_" + base
    return "breaking", "removed_field"


def _changed_kind(field: str) -> tuple[ChangeKind, str]:
    if _leaf(field) in _PROSE_FIELDS:
        return "modification", "documentation"
    return "breaking", "executable_field"


def _address(sources: Mapping[str, str], token: str, fallback: str) -> str:
    return sources.get(token, fallback)


def _compare(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    construct: str,
    key: str,
    path: str,
) -> list[Change]:
    old_fields, new_fields = _fields(old), _fields(new)
    changes: list[Change] = []
    for field in dict.fromkeys((*old_fields, *new_fields)):
        before, after = old_fields.get(field, _MISSING), new_fields.get(field, _MISSING)
        if before is _MISSING:
            kind, rule = _added_kind(field)
            changes.append(
                Change(kind, construct, key, field, "-", _text(after), path, rule)
            )
            continue
        if after is _MISSING:
            kind, rule = _removed_kind(field)
            changes.append(
                Change(kind, construct, key, field, _text(before), "-", path, rule)
            )
            continue
        if before == after:
            continue
        if isinstance(before, Mapping) and isinstance(after, Mapping):
            for sub in dict.fromkeys((*before, *after)):
                left, right = before.get(sub, _MISSING), after.get(sub, _MISSING)
                if left == right:
                    continue
                sub_field = f"{field}.{sub}"
                if left is _MISSING:
                    sub_kind, sub_rule = _added_kind(sub_field)
                elif right is _MISSING:
                    sub_kind, sub_rule = _removed_kind(sub_field)
                else:
                    sub_kind, sub_rule = _changed_kind(sub_field)
                changes.append(
                    Change(
                        sub_kind,
                        construct,
                        key,
                        sub_field,
                        "-" if left is _MISSING else _text(left),
                        "-" if right is _MISSING else _text(right),
                        path,
                        sub_rule,
                    )
                )
        else:
            sub_kind, sub_rule = _changed_kind(field)
            changes.append(
                Change(
                    sub_kind,
                    construct,
                    key,
                    field,
                    _text(before),
                    _text(after),
                    path,
                    sub_rule,
                )
            )
    return changes


_MISSING = object()


def _asdict(item: Any) -> dict[str, Any]:
    from dataclasses import asdict

    return asdict(item)


def diff_manifest(
    old: Manifest,
    new: Manifest,
    *,
    old_sources: Mapping[str, str] | None = None,
    new_sources: Mapping[str, str] | None = None,
) -> tuple[Change, ...]:
    """Field-level three-way classification of two merged contracts.

    Both `sources` maps come from `ContractTree.sources`. Without them
    the diff still classifies correctly but `Change.path` is empty: a
    diff with no file address is not a reviewable diff, so ci.py always
    supplies them.
    """
    before = old_sources or {}
    after = new_sources or {}
    changes: list[Change] = []
    for field in _ROOT_FIELDS:
        left, right = getattr(old, field), getattr(new, field)
        if left != right:
            changes.append(
                Change(
                    "breaking",
                    "contract",
                    "contract",
                    field,
                    _text(left),
                    _text(right),
                    CONTRACT_FILE,
                    "list_level_field",
                )
            )

    for field, construct, key_field in _CONSTRUCT_FIELDS:
        old_items = {
            str(_asdict(item)[key_field]): _asdict(item) for item in getattr(old, field)
        }
        new_items = {
            str(_asdict(item)[key_field]): _asdict(item) for item in getattr(new, field)
        }
        for key in dict.fromkeys((*old_items, *new_items)):
            left, right = old_items.get(key), new_items.get(key)
            if left is None:
                changes.append(
                    Change(
                        "additive",
                        construct,
                        key,
                        "*",
                        "-",
                        _text(right),
                        _address(after, f"{construct}:{key}", ""),
                        "added_construct",
                    )
                )
            elif right is None:
                changes.append(
                    Change(
                        "breaking",
                        construct,
                        key,
                        "*",
                        _text(left),
                        "-",
                        _address(before, f"{construct}:{key}", ""),
                        "removed_construct",
                    )
                )
            else:
                changes.extend(
                    _compare(
                        left,
                        right,
                        construct,
                        key,
                        _address(after, f"{construct}:{key}", ""),
                    )
                )
    return tuple(
        sorted(
            changes, key=lambda item: (item.path, item.construct, item.key, item.field)
        )
    )


# --- regression index ---------------------------------------------------


@dataclass(frozen=True)
class RegressionItem:
    """Which contract constructs one ch24 suite item actually exercises.

    The labels are authored and reviewed, not inferred from SQL text: a
    semantic-SQL item names contract models, an intent item names a
    metric, and neither spelling contains the other. A missing label is
    a coverage gap that `impact_analysis` reports explicitly.
    """

    qid: str
    metrics: tuple[str, ...]
    models: tuple[str, ...]
    tier: str
    note: str = ""

    @classmethod
    def from_dict(cls, record: Mapping[str, Any]) -> RegressionItem:
        return cls(
            qid=str(record["qid"]),
            metrics=tuple(str(item) for item in record.get("metrics", ())),
            models=tuple(str(item) for item in record.get("models", ())),
            tier=str(record.get("tier", "core")),
            note=str(record.get("note", "")),
        )


@dataclass(frozen=True)
class RegressionIndex:
    items: tuple[RegressionItem, ...]

    @classmethod
    def from_dicts(cls, records: Sequence[Mapping[str, Any]]) -> RegressionIndex:
        items = tuple(RegressionItem.from_dict(record) for record in records)
        seen: set[str] = set()
        for item in items:
            if item.qid in seen:
                raise ContractError(
                    "duplicate_index_qid",
                    f"回归索引里 {item.qid} 出现两次",
                    "一个题只标注一次；重复标注会让影响圈定失真",
                )
            seen.add(item.qid)
        return cls(items)

    def by_metric(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, list[str]] = {}
        for item in self.items:
            for metric in item.metrics:
                out.setdefault(metric, []).append(item.qid)
        return {key: tuple(value) for key, value in out.items()}

    def by_model(self) -> dict[str, tuple[str, ...]]:
        out: dict[str, list[str]] = {}
        for item in self.items:
            for model in item.models:
                out.setdefault(model, []).append(item.qid)
        return {key: tuple(value) for key, value in out.items()}

    @property
    def qids(self) -> tuple[str, ...]:
        return tuple(item.qid for item in self.items)

    @property
    def metrics(self) -> frozenset[str]:
        return frozenset(metric for item in self.items for metric in item.metrics)

    @property
    def models(self) -> frozenset[str]:
        return frozenset(model for item in self.items for model in item.models)

    def validate(self, manifest: Manifest, cases: Sequence[Any]) -> None:
        """Both ends of the index must resolve, else a green run means
        nothing: an unknown qid would never be selected, and an unknown
        metric would never match a change."""
        case_qids = {case.qid for case in cases}
        metric_names = {metric.name for metric in manifest.metrics}
        model_names = {model.name for model in manifest.models}
        details: list[str] = []
        for item in self.items:
            if item.qid not in case_qids:
                details.append(f"{item.qid}: 不在回归题集里")
            for metric in item.metrics:
                if metric not in metric_names:
                    details.append(f"{item.qid}: 未声明的指标 {metric}")
            for model in item.models:
                if model not in model_names:
                    details.append(f"{item.qid}: 未声明的模型 {model}")
        missing = case_qids - {item.qid for item in self.items}
        details.extend(f"{qid}: 题集里没有索引标签" for qid in sorted(missing))
        if details:
            raise ContractError(
                "index_drift",
                f"回归索引与契约或题集有 {len(details)} 处不一致",
                "增删题或指标时同步更新索引；索引是人工标注的覆盖面",
                details=tuple(details),
            )


def read_index(path: Path | None = None) -> RegressionIndex:
    source = path or DEFAULT_INDEX
    records = [
        json.loads(line)
        for line in source.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return RegressionIndex.from_dicts(records)


# --- impact analysis ----------------------------------------------------


def _models_in_metric(metric: Any) -> set[str]:
    text = f"{metric.expression} {' '.join(metric.allowed_dimensions)}"
    return set(_MODEL_REF.findall(text))


def dependency_graph(manifest: Manifest) -> dict[str, tuple[str, ...]]:
    """construct:key -> the constructs it reads, for the reverse walk.

    Only declared names enter the graph. A metric expression that names
    no contract model is a reference error caught at assembly; here it
    simply contributes no edge, and impact analysis stays conservative
    by also matching the changed model against explicit case labels.
    """
    graph: dict[str, tuple[str, ...]] = {}
    for metric in manifest.metrics:
        graph[f"metric:{metric.name}"] = tuple(
            sorted(f"model:{model}" for model in _models_in_metric(metric))
        )
    for relationship in manifest.relationships:
        graph[f"relationship:{relationship.name}"] = (
            f"model:{relationship.left}",
            f"model:{relationship.right}",
        )
    for policy in manifest.policies:
        model = getattr(policy, "model", None)
        if model is None:
            column = getattr(policy, "column", "")
            model = str(column).split(".", 1)[0]
        graph[f"policy:{policy.name}"] = (f"model:{model}",)
    for caliber in manifest.calibers:
        edges = [f"metric:{option.value}" for option in caliber.options]
        graph[f"caliber:{caliber.term}"] = tuple(edges)
    for view in manifest.views:
        graph[f"view:{view.name}"] = ()
    return graph


def _reverse(graph: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for source, targets in graph.items():
        for target in targets:
            out.setdefault(target, []).append(source)
    return {key: tuple(sorted(value)) for key, value in out.items()}


def _covered(change: Change, index: RegressionIndex) -> bool:
    """Whether any item could exercise this additive change.

    The index labels qids at metric and model granularity. A new column,
    a new relationship or a new caliber has no label slot, so it is
    reported as uncovered rather than counted green by an item that
    happens to touch the same model.
    """
    if change.field != "*" or change.construct not in {"metric", "model"}:
        return False
    if change.construct == "metric":
        return change.key in index.metrics
    return change.key in index.models


@dataclass(frozen=True)
class AffectedSet:
    changes: tuple[Change, ...]
    metrics: tuple[str, ...]
    models: tuple[str, ...]
    qids: tuple[str, ...]
    reasons: Mapping[str, tuple[str, ...]]
    files: tuple[str, ...]
    uncovered: tuple[Change, ...]

    def render(self) -> str:
        lines = [
            f"[impact] changes={len(self.changes)} "
            f"metrics={len(self.metrics)} models={len(self.models)} "
            f"items={len(self.qids)} files={len(self.files)}"
        ]
        for qid in self.qids:
            lines.append(f"  {qid}: {', '.join(self.reasons[qid])}")
        lines.append(f"  uncovered additive changes: {len(self.uncovered)}")
        return "\n".join(lines)


def impact_analysis(
    changes: Sequence[Change],
    manifest: Manifest,
    index: RegressionIndex,
) -> AffectedSet:
    """Reverse-dependency closure from changed constructs to suite items.

    A changed contract field is a full-suite event. Every other change
    walks the reverse graph: a changed model reaches the metrics that
    read it, a changed caliber reaches the metrics its options name,
    and each reached metric reaches the items labelled with it. Additive
    changes do not invalidate existing items, but one no item mentions
    is listed in `uncovered` — green CI with an untested new construct
    is a coverage debt, not a pass.
    """
    graph = dependency_graph(manifest)
    reverse = _reverse(graph)
    by_metric, by_model = index.by_metric(), index.by_model()
    reasons: dict[str, list[str]] = {}
    metrics: set[str] = set()
    models: set[str] = set()
    full = False

    def mark(qids: Sequence[str], why: str) -> None:
        for qid in qids:
            entry = reasons.setdefault(qid, [])
            if why not in entry:
                entry.append(why)

    def reach_metric(name: str, why: str) -> None:
        if name in metrics:
            return
        metrics.add(name)
        mark(by_metric.get(name, ()), why)

    def reach_model(name: str, why: str) -> None:
        if name in models:
            return
        models.add(name)
        mark(by_model.get(name, ()), why)
        for dependent in reverse.get(f"model:{name}", ()):
            if dependent.startswith("metric:"):
                reach_metric(dependent.split(":", 1)[1], why)
            elif dependent.startswith("caliber:"):
                for option in graph.get(dependent, ()):
                    if option.startswith("metric:"):
                        reach_metric(option.split(":", 1)[1], why)

    for change in changes:
        # Documentation enters the diff for the reviewer but has no
        # executable semantics, so it does not widen the subset. Every
        # other non-additive change walks the reverse graph.
        if change.kind == "additive" or change.rule == "documentation":
            continue
        if change.construct == "contract":
            full = True
            continue
        token = change.token
        if change.construct == "metric":
            # A metric edit reaches the items labelled with that metric.
            # Walking forward to the models its expression reads would be
            # the wrong direction: lane-B items name those same models
            # but never evaluate a metric definition.
            reach_metric(change.key, token)
        elif change.construct == "model":
            reach_model(change.key, token)
        elif change.construct == "caliber":
            for option in graph.get(token, ()):
                if option.startswith("metric:"):
                    reach_metric(option.split(":", 1)[1], token)
        elif change.construct == "relationship":
            for target in graph.get(token, ()):
                if target.startswith("model:"):
                    reach_model(target.split(":", 1)[1], token)
        elif change.construct == "policy":
            for target in graph.get(token, ()):
                if target.startswith("model:"):
                    reach_model(target.split(":", 1)[1], token)
        elif change.construct == "view":
            # query_ref names an item of the verified-query pool, not a
            # regression qid. The current index cannot invert that link,
            # so a view edit is escalated to the full suite rather than
            # quietly selecting nothing.
            full = True

    if full:
        for qid in index.qids:
            reasons.setdefault(qid, []).append("contract:contract")
        metrics = {metric.name for metric in manifest.metrics}
        models = {model.name for model in manifest.models}

    uncovered = tuple(
        change
        for change in changes
        if change.kind == "additive" and not _covered(change, index)
    )
    return AffectedSet(
        tuple(changes),
        tuple(sorted(metrics)),
        tuple(sorted(models)),
        tuple(sorted(reasons)),
        MappingProxyType({key: tuple(value) for key, value in reasons.items()}),
        tuple(sorted({change.path for change in changes if change.path})),
        uncovered,
    )


__all__ = [
    "AffectedSet",
    "CHANGE_KINDS",
    "Change",
    "ChangeKind",
    "DEFAULT_INDEX",
    "RegressionIndex",
    "RegressionItem",
    "dependency_graph",
    "diff_manifest",
    "impact_analysis",
    "read_index",
]
