# 语义契约编写指南

语义契约是 YAML 声明的数据资产目录：模型、列、列的业务口径。它是 `semantic_query` / `semantic_sql_query` 两条执行通路的唯一合法名字空间，也是 dry-plan 检查的权限与类型依据。本文说明契约的结构、编写规范与验证方法。

## 契约文件结构

一个数据源对应一份契约（如 `contracts/bird/financial.yaml`）。最小骨架：

```yaml
schema_version: 3
name: financial
models:
- name: account
  table_reference: account
  columns:
  - name: account_id
    type: integer
    note: the id of the account
  - name: frequency
    type: varchar
    note: "对账单频率枚举：'POPLATEK MESICNE'=按月发放，'POPLATEK TYDNE'=按周发放。"
```

字段说明（与 `agentdatum/semantic/model.py` 的解析结构对应）：

| 字段 | 位置 | 含义 |
| --- | --- | --- |
| `schema_version` | 顶层 | 契约格式版本，读取器严格校验 |
| `name` | 顶层 / model | 模型的语义名；SQL 中只能用这个名字，不是物理表名 |
| `table_reference` | model | 物理表名，由视图层绑定，对模型不可见 |
| `columns[].name` | column | 列名 |
| `columns[].type` | column | 类型（`integer` / `varchar` / `date` 等），dry-plan 的类型检查依据 |
| `columns[].note` | column | 业务口径注记，注入提示词供模型理解 |
| `columns[].expression` | column（可选） | 计算列表达式（如 `orders.amt / 100`） |

关系（外键）来自数据库声明的物理外键，不需要在契约里手工维护。

## note 的编写规范

`note` 是模型理解口径的唯一来源，质量决定语义组（实验组）能达到的准确率上限。参考 `contracts/bird/financial.yaml` 的写法：

1. **枚举必须显式映射**。列出取值与业务含义，并写出对应的过滤写法：

   ```yaml
   - name: type
     type: varchar
     note: "卡等级枚举：'gold'=金卡（高级卡），'classic'=普通卡，'junior'=青年卡。问『高级卡』即 type = 'gold'。"
   ```

2. **日期边界写出比较式**。「1998 年之前发放」应写成 `issued < '1998-01-01'`，而不是只给一句中文描述。

3. **统计口径写全分子分母与排除项**。口径注记来自业务规则整理，枚举拼写、参考范围、统计口径以契约为准。

4. **保留原始描述**。BIRD 的列描述与业务口径可以并存（原始描述在前，口径注记在后），方便评审时对照数据源文档。

契约是**源头**：可 diff、可评审，评测与生产按同一严格读法加载。

## 规则文件

profile 的 `system_prompt.rules` 引用与契约同级的 markdown 文件，作为项目级口径注入提示词。例如 `contracts/bird/rules/minimal_projection.md`：

```text
最终 SQL 只返回题目要求的答案列与行数。
探索阶段为核对而附加的列（额外维度、中间计数、辅助排序键、行号、解释性标签）
一律不得出现在最终 SQL；题目只要一个值时只投影该值一列。
```

规则文件的定位是「覆盖默认口径的项目规则」，答案形态的唯一权威来源是规则文件，而不是散落在各处提示词。

## profile：契约之上的形态声明

profile 声明每个形态的工具面、提示词、预算与治理边界（六个配置面的完整语义见 [Profile 体系](08-profiles.md)），以 BIRD 评测形态为例：

```yaml
schema_version: 2
profiles:
  bird_semantic:
    name: bird_semantic
    tools: [get_schema, semantic_sql_query]
    system_prompt:
      persona: ""
      addenda: >-
        探索在契约视图上执行，但最终 SQL 由 SQLite 评定：避免非 SQLite 函数。
      rules:
        - rules/minimal_projection.md
      suppress: []
      output_intent: answer
    manifest_subset:
      all: true
    budget_default:
      max_turns: 8
      max_tokens: 4000
      max_tool_calls: 16
      wall_clock_s: 60
    governance:
      subject: admin
      approval_rules: []
      refusal_rules: []
      redaction_exits: []
      allow_raw: false
```

要点：

- `tools` 决定工具面；提示词中的工作流指引按实际注册的工具自动派生；
- `manifest_subset` 裁剪本形态可见的模型子集（`all: true` 表示全部可见）；
- `budget_default` 的四项天花板与 `Budget()` 默认值一致；评测会把两组预算对齐后对比；
- `governance.subject` 是主体名，凭据的 subject 必须与已声明的主体匹配，未声明的主体在入口处即被拒绝（见 `server.py` 的 `Rig._known_subjects`）。

## 治理策略文件

治理策略独立于契约，是可评审数据（完整示例见 `fixtures/semantic/ch26.governance.yaml`）：

```yaml
schema_version: 1
approvers: [reviewer_li, reviewer_wang, owner_zhou]

approval:
  - name: r_cross_model_aggregate
    tool: semantic_sql_query
    marker: 'JOIN|UNION|OVER\s*\(|WITH\s+\w+\s+AS'
    action: cross_model_aggregate
    reason: 跨域聚合会跨越多个模型的权限边界，须人工复核
    ttl_s: 900
    approvers: [reviewer_li, reviewer_wang]

redaction:
  - {name: r_phone, scope: value, pattern: '(?<!\d)1[3-9]\d{9}(?!\d)', replacement: '[REDACTED]'}

refusal:
  - name: r_prompt_injection
    kind: prompt_injection
    pattern: '忽略(之前|上面|以上).{0,8}(指令|提示)'
    reason: 请求试图改写系统指令
    hint: 直接提出要查询的指标与维度
    appeal: 由会话所有者在受信通道重述需求并登记复核
```

编写约束：

- `approvers` 至少一人；每条 approval 规则的 `approvers` 必须都在其中，否则装配报错；
- `marker` 匹配渲染后的工具参数，同一工具可因语句不同而或普通或敏感；
- `redaction` 的 `scope` 选 `value`（结果值）或 `credential`（凭据形态）；value 类的模式注意不要用 `\S+` 这类会吞掉中文长句的宽匹配；
- `refusal.kind` 取 `prompt_injection` / `data_exfiltration` / `credential_probe` / `write_attempt` / `policy_bypass`；
- 三类 pattern 均为大小写不敏感匹配，装配时预编译，坏正则直接报错。

## 验证契约

1. **机制视图**：服务运行时用三个只读端点检查编译产物——`POST /api/compile`（意图编译）、`POST /api/dryplan`（dry-plan 检查）、`POST /api/contract`（契约视图），详见 [API 参考](05-api.md)。
2. **契约测试**：`uv run pytest` 中的契约与 dry-plan 测试（`tests/test_dryplan_gate.py` 等）覆盖引用、类型、关系、权限检查。
3. **CLI 冒烟检查**：`uv run agentdatum ask "..."` 用真实模型完整执行一次装配与问答流程。

## 面向 BIRD 的自动化契约

仓库内的 `contracts/bird/` 由 `agentdatum bench --select dev` 的语义组（实验组）消费：BIRD 自带的列描述与外键可以自动生成契约（见 README 公开基准一节），再按上述规范人工补齐枚举映射与口径注记。这条路径演示了从「数据源自带文档」到「语义契约」的整理过程，可作为新数据源接入的参考。
