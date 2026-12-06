# BIRD dev 评测结果

本文记录一次已完成的 `agentdatum bench` 运行。全部数字对应的逐题原始记录随仓库分发（`bench-results/bird/`），可直接复算；复现方法见 [README 的公开基准一节](../README.md#公开基准bird-dev)。

## 结果定位

阅读本文数字前需明确四点边界：

1. **非官方榜单数字**。运行方自备模型网关，未使用 BIRD 官方统一模型；数字仅用于观察语义契约机制的边际效果。
2. **单次运行**。`repeats=1`，未控制采样随机性；换模型、换网关或重跑均会有波动。
3. **semantic 组不是全量对照**。semantic 组只运行了 raw 组失败题的子集（恢复实验），其准确率与 raw 组全量准确率因题目集合不同而不可直接比较。
4. **判定采用 BIRD 官方口径**：最终 SQL 在题目自带 SQLite 上重执行，与标准答案结果集做 `set()` 比对（行序无关、重复行合并、无容差）。宽松口径与 LLM judge 复核是附加的度量位置，详见下文。

## 运行配置

| 项目 | 值 |
| --- | --- |
| 数据集 | BIRD dev（`dev_20240627`），1,534 题 |
| 模型 | `glm-5.3-flash`（thinking 型，经 Anthropic 兼容网关） |
| raw 组（对照组） | `get_schema` + `run_sql` 脚手架，全量 1,534 题 |
| semantic 组（实验组） | 契约视图 + `semantic_sql_query` + dry-plan 检查，题目为 raw 组全部 411 道 `wrong_result` 失败题 |
| 预算 | 两组使用同一组预算天花板 |
| 运行时间 | raw：2026-12-05；semantic：2026-12-05 至 12-06 |
| 代码版本 | 与本仓库初始提交同源的快照 |

## 三种口径

| 口径 | 判定方式 | 用途 |
| --- | --- | --- |
| 严格（BIRD 官方） | 结果集 `set()` 比对，行序无关、重复行合并、无容差 | 榜单可比数字，本文主口径 |
| 宽松 | 呈现性差异（shape-only，代码字段 `shape_only`）不算错：多投影列、行数超集等不计入错误 | 人工复核的度量位置，区分「可读但与标准答案不同」与「真实错误（true error，代码字段 `true_error`）」 |
| LLM judge 复核 | 由另一模型实例复核判错题，标准答案不进入复核提示词 | 区分「BIRD 标注有误 / 题目歧义」与「真实错误」 |

宽松口径与 judge 是两个独立的度量位置，判据不同，数字不要求一致。judge 复核结果仅写入文件，不参与改判。

## raw 组（全量 1,534 题）

| 难度 | 题数 | 严格 EX | 宽松 EX | 其中呈现性差异 | 真实错误 | judge 复核判可接受（提交复核） |
| --- | --- | --- | --- | --- | --- | --- |
| simple | 925 | 61.1%（565） | 71.9%（665） | 100 | 256 | 204 / 249 |
| moderate | 464 | 49.1%（228） | 58.8%（273） | 45 | 190 | 149 / 187 |
| challenging | 145 | 49.0%（71） | 57.2%（83） | 12 | 62 | 48 / 58 |
| **合计** | **1,534** | **56.3%（864）** | **66.6%（1,021）** | **157** | **508** | **401 / 494** |

说明：

- 严格 EX 与宽松 EX 均出自随仓库分发的 `trials-raw-loose.jsonl`，可复算；
- judge 列出自 `true-errors.json`（对真实错误清单的 judge 复核），合计 401/494；bench 运行报告自身的 judge 复核结果为 552/670 判可接受（提交复核 637 题，judge 不可用 33）。两个数字来自两次独立的 judge 运行，范围不同（后者覆盖全部 670 道判错题，前者覆盖宽松重评后的真实错误清单），不能互相换算；
- 5 题结果集无法判定（`undecidable`）、5 题执行失败、9 题无 SQL，均计入未通过。

成本（raw 组）：合计 16.7M tokens，总耗时（wall-clock）13.2 小时；单题均值 10.9k tokens，单题耗时中位数 13.6 秒。

## semantic 组（恢复实验，411 题）

semantic 组回答的问题是：**raw 组真实答错（`wrong_result`）的题目，语义契约机制能恢复多少。** 题目集合为 raw 组全部 411 道 `wrong_result` 题；raw 组其余失败形态（9 题 `no_sql`、4 题 `sql_error`、1 题 `golden_error`）未纳入。

| 指标 | 值 |
| --- | --- |
| 恢复（严格口径） | 133/411 = 32.4% |
| 恢复（宽松口径） | 135/411 = 32.8%（增加 2 题呈现性差异） |
| 未恢复（真实错误） | 276 题 |
| 执行中关卡拦截 | 51 次工具调用被 dry-plan 检查拒绝，均在单题执行过程中修正后继续，无整题终止 |
| 澄清终止 | 3 题（`needs_clarification`） |
| 成本 | 9.5M tokens，总耗时 4.8 小时 |

上界：若将 semantic 组的恢复叠加到 raw 组结果，覆盖 997/1,534 = 65.0%。该数字是**上界**而非 semantic 全量 EX——其余 1,123 道 raw 答对的题未运行 semantic 组，契约机制在这些题上的保持率未知。

## 逐题数据文件

`bench-results/bird/` 下的文件均为 JSONL / JSON，可直接解析复算：

| 文件 | 内容 |
| --- | --- |
| `trials-raw.jsonl` | raw 组 1,534 题逐题记录：`status` / `ok` / `pred_sql` / `tokens` / `turns` / `tool_calls` / `wall_ms` |
| `trials-raw-loose.jsonl` | raw 组宽松口径重评：`strict_ok` / `loose_ok` / `loose_note` |
| `trials-semantic.jsonl` | semantic 组 411 题逐题记录（同字段） |
| `trials-semantic-loose.jsonl` | semantic 组宽松口径重评 |
| `true-errors.json` | raw 组真实错误清单，按数据库分组：`qid` / `question` / `golden` / `pred` / `judge` 评分 |

复算示例：

```bash
python3 - <<'PY'
import json
rows = [json.loads(l) for l in open("bench-results/bird/trials-raw.jsonl")]
print("EX:", sum(r["ok"] for r in rows), "/", len(rows))
PY
```

## 已知局限与后续工作

- semantic 组全量运行尚未完成；完成前无法给出 semantic 全量 EX 与全量同题差分。
- 单模型单次运行；换模型或网关结论可能不同。对外引用效果结论前，用 `agentdatum bench` 在目标模型上复跑并记录参数。
- judge 复核依赖模型判断，仅作参考，不影响判定。
- 恢复实验未覆盖 raw 组的 `no_sql` / `sql_error` 失败形态，也未覆盖 raw 答对题的保持率。
