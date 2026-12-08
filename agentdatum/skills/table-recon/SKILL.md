---
name: table-recon
description: 单表组快速侦察——结构与抽样核对整个交给一个子代理，主线只收结果包。
when_to_use: 需要弄清一组表持有哪些列、单位与取值形态，且不需要主线亲自探索时。不适用：多组口径交叉的完整分析（用 explore-hypothesize-verify）。
argument_hint: 目标表组（表名列表）
mode: fork
---

对 $ARGUMENTS 执行快速侦察，按子代理约定交回结果包：

先 get_schema 拿全组结构，再对与金额、状态、时间相关的关键列
semantic_sql_query 抽样（核对单位与取值形态）；口径例外（单位不一致、
状态值多变体）必须写进摘要。本组与任务无关时如实说明，不要硬凑结论。
