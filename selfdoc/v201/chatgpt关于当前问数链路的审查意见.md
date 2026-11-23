我把你当前这版 **SQLBot 企业级问数改造方案 v1.1** 从架构、数据模型、处理链路、可信性、工程实施和评测几个角度重新审查了一遍。整体上，我认为这已经不是“简单给 SQLBot 加几个 RAG 能力”的方案了，而是已经形成了比较清晰的：

> **语义层 → Query Plan → 确定性执行 → LLM 兜底 → 结果校验**

的企业级问数架构。

而且你之前提出的几个核心判断基本是成立的：**指标解决“查什么”，Schema 解决“去哪查”，Plan 解决“用户到底想干什么”，DSL 解决“确定性地怎么查”，计算引擎解决“确定性地怎么算”。**

不过，如果这是准备真正开始落地的版本，我认为目前还有几个比较重要的问题。里面有 **4 个我认为必须在编码前修正的架构问题**，另外还有一些属于第二阶段可以完善的问题。

---

# 一、先给总体结论

我给当前方案一个评价：

| 维度 | 当前状态 | 评价 |
|---|---:|---|
| 总体架构 | ★★★★★ | 已经比较成熟 |
| Metric 设计 | ★★★★☆ | 方向正确，但定义还需要进一步收敛 |
| Schema RAG | ★★★★☆ | 方向正确，但“检索对象”还可以更精细 |
| Query Plan | ★★★★☆ | 核心方向正确，但当前 Plan 还偏“查询描述”，缺少执行语义 |
| DSL/SQL Builder | ★★★★☆ | 单表聚合路线非常合理 |
| 计算引擎 | ★★★★☆ | 定位正确，但与 Query Plan 的关系还需进一步明确 |
| 可信体系 | ★★★☆☆ | 已经开始建立，但目前还主要是“规则校验” |
| LLM 回退 | ★★★★☆ | 非常重要，但当前“回退即成功”的设计有风险 |
| 评测体系 | ★★★☆☆ | 有基线意识，但还没有完全成为架构驱动器 |
| 工程实施 | ★★★★★ | 增量改造、开关、回退等考虑得很好 |

**最大的问题不是某个模块设计错了，而是目前架构里仍然存在一个潜在的认知：**

> “DSL 失败 → LLM SQL → 继续执行”

这个机制对于兼容性很好，但对于你想实现的 **“可信问数系统”** 来说，需要进一步定义：

> **什么情况下可以放心交给 LLM？什么情况下必须拒绝执行？**

这是我认为当前方案最需要补上的一层。

---

# 二、第一处比较重要的问题：Query Plan 的定位还不够准确

你现在定义：

```text
用户问题
 ↓
Query Understanding
 ↓
Query Plan
{
  query_type,
  metrics[],
  dimensions[],
  filters[],
  time_range,
  calculation,
  sub_queries[]
}
```

这是正确方向。

但是目前这个 Plan 更像：

> **“查询意图结构化结果”**

而不是完整意义上的：

> **“可执行查询计划”**

这两个概念要稍微区分。

---

## 1. 当前 Plan 缺少“语义解析结果”和“执行决策”的边界

例如：

> 查询2026年国庆期间上海游客量，并计算同比增长。

现在可能得到：

```json
{
  "metrics": ["游客量"],
  "time_range": {
    "current": "...",
    "previous": "..."
  },
  "calculation": {
    "type": "yoy"
  }
}
```

但后面还需要解决：

```text
游客量
↓
metric_id = visitor_count
↓
source_table = tourism_data
source_column = visitor_count
aggregation = SUM
```

以及：

```text
“国庆期间”
↓
到底是哪一个时间字段？
↓
stat_date？
open_time？
holiday_date？
```

以及：

```text
“上海游客”
↓
行政区域 = 上海？
来源地区 = 上海？
目的地 = 上海？
```

因此我建议把 Plan 明确拆成两个层次：

### Query Intent

回答：

> 用户想要什么？

```text
metrics
dimensions
filters
time_range
calculation
```

### Resolved Query Plan

回答：

> 系统最终决定怎么执行？

例如：

```json
{
  "metric": {
    "id": "visitor_count",
    "version": "v3"
  },
  "dimensions": [
    {
      "id": "region",
      "resolved_column": "admin_region"
    }
  ],
  "filters": [
    {
      "field": "stat_date",
      "operator": "between",
      "value": ["2026-10-01", "2026-10-07"]
    }
  ],
  "calculation": {
    "type": "yoy"
  },
  "execution_mode": "dsl"
}
```

这样以后会非常清晰：

```text
用户问题
 ↓
Intent Plan
 ↓
语义解析 / Metric / Schema / Term
 ↓
Resolved Plan
 ↓
DSL
 ↓
SQL
```

---

# 三、第二个重要问题：Metric RAG 不应该只是“把指标塞进 Prompt”

这是当前方案中我认为容易被低估的一点。

你现在：

> 指标 RAG → `llm_filter_context` → Prompt → LLM

这是 Phase 1 很合理的 MVP。

但是到了后面的 DSL 阶段，指标中心其实已经不应该只是：

> 给 LLM 提供知识。

而应该升级成：

> **Query Plan 的权威语义解析器。**

也就是说：

```text
用户说：
“游客量”
       ↓
Metric Retrieval
       ↓
metric_id = visitor_count
       ↓
Metric Definition
       ↓
source_table
source_column
aggregation
filter_rule
time_field
unit
dimension relation
```

最终：

**DSL Compiler 不应该相信 LLM 返回的 `metric="游客量"`。**

而应该：

```text
LLM：
metric = “游客量”

        ↓

Metric Resolver：

“游客量”
    ↓
候选 Metric
    ↓
visitor_count:v3
    ↓
确定 metric_id
```

然后 DSL 编译器只接受：

```text
metric_id
```

而不是自然语言。

这是非常关键的一步。

否则你的系统仍然是：

```text
LLM → 自然语言 Metric → Compiler
```

而真正应该变成：

```text
LLM → Candidate Metric
             ↓
       Metric Resolver
             ↓
        Metric ID
             ↓
          Compiler
```

**这会显著提升可信性。**

---

# 四、第三个重要问题：Schema RAG 与 Metric RAG 的关系需要再收敛

你目前写的是：

> 指标命中 → `metric.source_table` 直接取 schema  
> 指标未命中 → Schema RAG

这个方向基本正确。

但这里有一个容易出现的问题：

> **Schema RAG 的职责到底是“找表”，还是“找字段”？**

我建议明确：

### 第一层：Table Retrieval

解决：

> 应该查询哪些表？

### 第二层：Column Retrieval / Schema Resolution

解决：

> 表中的哪个字段对应用户的语义？

例如：

```text
“游客量”
```

可能对应：

```text
tourist_count
visitor_count
passenger_flow
tourist_num
```

如果已经命中 Metric：

```text
Metric → visitor_count
```

那么不需要 Schema RAG 再猜。

但如果没有 Metric：

```text
Schema RAG
    ↓
候选表
    ↓
候选字段
    ↓
LLM / rule resolution
```

所以建议你最终形成：

```text
Metric
  ↓
直接确定字段

Schema
  ↓
Table Retrieval
  ↓
Column Resolution
```

而不是笼统叫：

> Schema RAG。

这会让后面实现和评测都清楚很多。

---

# 五、第四个重要问题：目前的“LLM fallback”存在可信性风险

这是我认为整个方案里最值得你认真考虑的地方。

你现在：

```text
Plan
 ↓
DSL Compiler
 ↓
失败
 ↓
LLM SQL
 ↓
执行
```

从**系统可用性**来看，非常好。

但从**企业可信问数**来看：

> 这个回退机制可能把 DSL 的安全性优势重新绕开。

例如：

```text
Metric:
游客量
aggregation:
SUM
required_filter:
status = 1
```

DSL：

```sql
SUM(visitor_count)
WHERE status = 1
```

非常可靠。

但 DSL 编译失败：

```text
→ LLM fallback
```

LLM 生成：

```sql
SUM(visitor_count)
```

然后：

```text
check_sql
↓
SQL 合法
↓
执行成功
```

系统就返回了错误的业务结果。

所以：

> **SQL 合法 ≠ 业务正确。**

你已经意识到了这个问题，所以才加入了 Metric Validator。

但我建议进一步明确一个原则：

### LLM fallback 不是“无条件执行”

而应该：

```text
DSL失败
   ↓
判断失败原因
   ↓
┌────────────────────────┐
│ 是否属于可安全回退类型？ │
└───────────┬────────────┘
       是   │   否
       ↓    ↓
   LLM SQL   拒绝/澄清
       ↓
  Validator
       ↓
   通过才执行
```

例如：

| 情况 | LLM fallback |
|---|---|
| 多表 JOIN | 可以 |
| 窗口函数 | 可以 |
| DSL 表达能力不足 | 可以 |
| Metric 未解析 | **不建议直接执行** |
| Metric 口径存在冲突 | **拒绝/澄清** |
| 权限无法确认 | **拒绝** |
| 必须过滤条件缺失 | **拒绝** |
| 指标定义要求强制聚合但 LLM 不满足 | **拒绝** |

这会让你的系统真正形成：

> **LLM 是能力扩展器，而不是可信边界的突破口。**

这是我非常建议你加入 v1.2 的原则。

---

# 六、你现在的 Result Validator 还不够

你现在：

```text
L1：
空结果
行数超限
NULL
数值量级
主键重复

L2：
unit
normal_range
```

这是一个不错的 MVP。

但如果目标是“企业级可信问数”，还缺一个非常重要的概念：

> **语义结果校验。**

例如：

用户：

> 查询2026年上海游客量。

SQL：

```sql
SELECT SUM(visitor_count)
FROM tourism
WHERE date = ...
```

结果：

```text
10亿
```

L2：

```text
unit = 人
normal_range = [0, 1亿]
```

可以发现异常。

但是还有另一种：

```text
SQL：
SELECT COUNT(*)
```

结果：

```text
52,431
```

这个数字完全合理。

但是业务上应该是：

```text
SUM(visitor_count)
```

而不是：

```text
COUNT(*)
```

这时候：

- SQL 合法
- 查询成功
- 数值正常
- 没有 NULL
- 没有超范围

**Result Validator 仍然发现不了。**

所以需要：

> **Plan → SQL 的语义一致性校验。**

也就是：

```text
Plan:
metric = visitor_count
aggregation = SUM
dimension = region
```

↓

SQL AST：

```text
SUM(visitor_count)
GROUP BY region
```

↓

验证：

```text
Plan ≡ SQL
```

这实际上比单纯的 Result Validator 更重要。

建议增加一个：

### Query Plan Validator / Semantic Validator

检查：

- Metric 是否正确。
- Column 是否正确。
- Aggregation 是否正确。
- Dimension 是否正确。
- Filter 是否完整。
- Time range 是否正确。
- Required filter 是否存在。
- 是否出现禁止字段。
- 是否出现额外业务逻辑。

这可以同时验证：

```text
DSL SQL
```

和：

```text
LLM SQL
```

---

# 七、你的“口径校验”目前绑定方式偏弱

你现在：

> Metric RAG 命中结果 → SQL AST → 判断 SQL 是否涉及指标字段 → 应用 Metric Rule。

这个方法适合 Phase 3 的 **log-only MVP**。

但是它存在一个根本问题：

> **SQL 使用了这个字段，并不代表它实现了这个指标。**

例如：

```text
metric：
游客量 = SUM(visitor_count)
```

SQL：

```sql
SELECT AVG(visitor_count)
```

字段命中了。

但指标完全错了。

所以：

```text
字段命中
≠
指标实现
```

因此最终应该升级成：

```text
Metric
 ↓
Metric Definition
 ↓
Expected Query Semantics
 ↓
SQL AST
 ↓
Semantic Match
```

而不仅仅是：

```text
Metric → fields → SQL
```

---

# 八、`metric_dimension_relation` 的设计很好，但还需要进一步思考

你增加：

```text
dimension
metric_dimension_relation
```

这个决策我赞成。

但现在：

```text
metric
  |
  +-- dimension A
  +-- dimension B
```

还不够。

现实企业场景里经常出现：

> 同一个维度，在不同指标上对应不同字段。

例如：

```text
指标：游客量
维度：地区
字段：source_region

指标：景区接待量
维度：地区
字段：scenic_region
```

所以：

```text
dimension.default_column
```

这个设计有一定风险。

你现在：

> `dimension.default_column`

我建议不要把它当最终权威。

更合理的是：

```text
metric_dimension_relation
    metric_id
    dimension_id
    source_column
    mapping_rule
    enabled
```

即：

```text
Metric
  +
Dimension
  ↓
Metric-Dimension Mapping
  ↓
真正的 Column
```

这样：

```text
游客量 + 地区
→ source_region

景区接待量 + 地区
→ scenic_region
```

会更加可靠。

所以这一点我建议修改。

---

# 九、计算引擎设计方向正确，但“同比”不能简单理解为两个 Query

你目前：

```text
YOY
↓
current query
previous query
↓
Python
↓
growth
```

这个方案很好。

但需要考虑：

### 时间粒度

例如：

> 2026年6月同比

应该比较：

```text
2026-06-01 ~ 2026-06-30
```

和：

```text
2025-06-01 ~ 2025-06-30
```

但如果：

> 2026年春节期间同比

就不能简单：

```text
date - 1 year
```

因为春节是移动节假日。

所以：

> **时间语义应该成为 Query Plan 的一级对象，而不是简单字符串。**

例如：

```json
{
  "time": {
    "type": "holiday",
    "name": "春节",
    "year": 2026
  }
}
```

然后由：

```text
Time Resolver
```

把它解析成：

```text
2026-02-17 ~ 2026-02-23
```

这对你现在的文旅问数尤其重要。

---

# 十、Query Plan 中的 `expr` 我建议谨慎

你目前：

```json
"calculation": {
    "type": "yoy",
    "expr": "..."
}
```

这里容易重新引入 LLM 自由表达。

例如：

```text
expr = "(current - previous) / previous * 100"
```

如果完全由 LLM 生成：

> 你刚刚辛苦建立的确定性计算引擎又被模型侵入了。

建议：

```json
{
  "calculation": {
    "type": "yoy"
  }
}
```

然后：

```text
CalculationType.YOY
        ↓
代码注册表
        ↓
YoYCalculator
        ↓
固定公式
```

即：

```python
CALCULATORS = {
    "yoy": YoYCalculator(),
    "qoq": QoQCalculator(),
    "growth": GrowthCalculator(),
    "share": ShareCalculator(),
}
```

LLM 只负责：

> **选择计算类型。**

而不是：

> **编写计算公式。**

这正好符合你一直在思考的：

> **大模型负责灵活性，代码负责可靠性。**

---

# 十一、你现在的“指标中心”还缺一个非常关键的状态：可用性

你已经有：

```text
status
version
```

但企业场景建议至少区分：

```text
DRAFT
ACTIVE
DEPRECATED
DISABLED
```

更重要的是：

> **谁批准的？**

因为指标中心不是普通知识库，而是：

> **业务口径 Source of Truth。**

因此建议后续增加：

```text
owner
reviewer
approved_at
effective_from
effective_to
version
```

例如：

```text
游客量
v2
2026-01-01 ~ 2026-06-30

游客量
v3
2026-07-01 ~ now
```

这样历史问答才真正可追溯。

你目前已经提到：

> `version/status + plan snapshot`

这个方向是正确的，但可以再强化。

---

# 十二、目前 Schema Document 的“语义加工”还缺少一个重要来源：样本值

你现在强调：

> 表用途 / 字段中文含义 / 支持分析

很好。

但对于企业数据库：

```text
gender_code
region_code
type
status
category
```

仅靠字段名和注释往往不够。

例如：

```text
region_code
```

需要知道：

```text
01 = 上海
02 = 江苏
03 = 浙江
```

因此 Schema Document 最好能够包含：

```text
字段业务含义
字段类型
样本值
值域
枚举说明
单位
时间粒度
是否可聚合
是否可过滤
```

例如：

```text
字段：source_region
业务含义：游客来源地区
类型：VARCHAR
样例值：上海市、江苏省、浙江省
值域：省/自治区/直辖市
分析用途：地区筛选、地区排名
```

这比简单：

```text
source_region：游客来源地区
```

强很多。

---

# 十三、目前“可信性”体系还需要再往前一步

这是结合我们前面讨论的“AI 应用系统可信性”来看，我认为你当前方案最大的体系性缺口。

现在主要是：

```text
Metric
Schema
Metric Validator
Result Validator
```

它们主要解决：

> **数据和业务口径是否正确。**

但可信性至少应该分成：

```text
1. Semantic Trust
   用户到底问什么？

2. Metadata Trust
   用的是什么指标、维度、Schema？

3. Execution Trust
   实际执行了什么？

4. Calculation Trust
   怎么计算的？

5. Data Trust
   数据本身是否异常？

6. Answer Trust
   最终回答是否忠实于结果？

7. Security Trust
   是否访问了允许的数据？
```

你目前已经覆盖：

```text
2
3
4
5
```

但：

### 1. Semantic Trust

Query Understanding 是否正确？

### 6. Answer Trust

LLM 最终生成：

> “同比增长约23.5%。”

但实际结果：

```text
23.48%
```

这时候：

> Answer 是否忠实于计算结果？

目前你的架构还没有专门验证。

### 7. Security Trust

目前主要依赖 SQLBot 已有权限体系。

建议最终纳入统一可信链。

---

# 十四、我尤其建议增加“Answer Validator”

这是当前方案中我认为非常值得增加的一层。

现在：

```text
SQL
 ↓
Result
 ↓
Chart
 ↓
Frontend
```

但 SQLBot 最终还是会让 LLM：

> 根据结果生成图表/答案。

于是又出现：

> **最后一步重新把结果交给一个不可靠模型。**

例如真实结果：

```text
江苏省 100万
浙江省 80万
安徽省 60万
```

LLM 输出：

> 江苏省80万，浙江省100万。

SQL、Metric、计算全部正确。

**最终答案还是错了。**

所以建议增加：

```text
Result
 ↓
Answer Generation
 ↓
Answer Validator
 ↓
Final Answer
```

验证：

- 数字是否来自 Result？
- 排名是否一致？
- 指标名称是否一致？
- 时间范围是否一致？
- 是否出现结果中不存在的数字？
- 是否出现模型自行推断的事实？

这对企业问数的可信性非常重要。

---

# 十五、你现在的评测基线还应该升级

目前 Phase 0：

> SQL 正确率 / 结果正确率。

作为 MVP 没问题。

但如果你真的开始按照这套架构实施，我建议评测指标升级成：

```text
                   ┌─ Intent Accuracy
                   │
用户问题 → Plan ──┼─ Metric Recall/Precision
                   │
                   ├─ Dimension Accuracy
                   │
                   ├─ Filter Accuracy
                   │
                   └─ Calculation Accuracy
                          ↓
                     SQL/DSL
                          ↓
                   SQL Semantic Accuracy
                          ↓
                    Execution Result
                          ↓
                    Result Accuracy
                          ↓
                     Answer Accuracy
```

最终可以形成：

| 层 | 指标 |
|---|---|
| Intent | Intent Accuracy |
| Metric | Metric Recall / Precision |
| Dimension | Dimension Accuracy |
| Filter | Filter Accuracy |
| Time | Time Resolution Accuracy |
| Plan | Plan Exact Match / Field Accuracy |
| DSL | DSL Validity |
| SQL | SQL Semantic Accuracy |
| Execution | Execution Success |
| Result | Result Accuracy |
| Calculation | Calculation Accuracy |
| Answer | Answer Faithfulness |
| Security | Violation Rate |
| Reliability | Failure / Recovery Rate |

这样你的评测系统才能真正成为：

> **架构改造的反馈系统。**

而不仅仅是最后测一下“答案对不对”。

---

# 十六、还有一个我认为非常重要的工程问题：不要让 `run_task` 继续无限膨胀

你现在的主链路：

```text
run_task
  ↓
filter
  ↓
select datasource
  ↓
generate plan
  ↓
metric
  ↓
schema
  ↓
compile
  ↓
validator
  ↓
execute
  ↓
calculate
  ↓
chart
```

如果全部继续塞进：

```python
run_task()
```

最终会变成一个非常难维护的“大函数”。

你的架构实际上已经开始具备 Pipeline / Runtime 的特征。

建议逐渐拆成：

```text
QueryPipeline

├── DataSourceResolver
├── QueryUnderstanding
├── MetricResolver
├── SchemaResolver
├── PlanResolver
├── QueryCompiler
├── QueryValidator
├── SQLExecutor
├── ResultValidator
├── CalculationEngine
├── AnswerGenerator
└── AnswerValidator
```

然后：

```text
run_task
```

只负责：

> **编排这些模块。**

这和你之前研究 Agent Runtime / Harness 时的思路其实是一致的：

> Runtime 负责执行框架，业务能力模块负责具体任务。

SQLBot 现在正好是一个很好的实践场景。

---

# 十七、我建议你现在不要急着继续写 Phase 5

如果按照你当前方案，我原本会建议：

```text
Phase 0
 ↓
Phase 1 Metric
 ↓
Phase 2 Schema
 ↓
Phase 3 Validator
 ↓
Phase 4 Plan
 ↓
Phase 5 DSL
```

但是经过这次审查，我会稍微调整一下：

### 在正式写 DSL Compiler 前，再增加一个“小 Phase”

```text
Phase 4.5：Semantic Resolution
```

主要解决：

```text
用户问题
 ↓
Metric Candidate
 ↓
Metric ID
 ↓
Dimension ID
 ↓
Column Resolution
 ↓
Filter Resolution
 ↓
Time Resolution
 ↓
Calculation Type
 ↓
Resolved Query Plan
```

这一步非常重要。

因为：

> **DSL Compiler 不应该负责理解业务语义。**

Compiler 应该是一个非常笨、非常确定性的东西：

```text
Resolved Plan
      ↓
SQL AST
      ↓
SQL
```

如果 Compiler 里面还需要：

```text
“游客量”到底是什么？
“地区”到底是什么？
“今年”到底是什么？
```

那么 DSL Compiler 很快就会重新变成一个半智能模块。

---

# 十八、最终我建议把你的架构收敛成下面这个版本

这是我目前认为比较理想的 SQLBot 企业级问数架构：

```text
                         用户问题
                            │
                            ▼
                 ┌──────────────────┐
                 │ Query Understanding│
                 └────────┬─────────┘
                          │
                          ▼
                 ┌──────────────────┐
                 │ Semantic Resolver│
                 │                  │
                 │ Metric           │
                 │ Dimension        │
                 │ Filter           │
                 │ Time             │
                 │ Calculation      │
                 └────────┬─────────┘
                          │
                          ▼
                  Resolved Query Plan
                          │
             ┌────────────┴────────────┐
             │                         │
             ▼                         ▼
       Simple Query              Complex Query
             │                         │
             ▼                         ▼
       DSL Compiler               LLM SQL
             │                         │
             └────────────┬────────────┘
                          ▼
                 Semantic Validator
                          │
                          ▼
                   Security Validator
                          │
                          ▼
                    SQL Validator
                          │
                          ▼
                      Execute
                          │
                          ▼
                   Result Validator
                          │
                          ▼
                  Calculation Engine
                          │
                          ▼
                  Answer Generator
                          │
                          ▼
                   Answer Validator
                          │
                          ▼
                      用户答案
```

这里有一个非常重要的变化：

> **LLM 不再处于整个系统的核心执行位置，而是变成几个“受约束的智能组件”。**

例如：

```text
LLM
├── Query Understanding
├── Semantic Resolution
├── Complex SQL Generation
└── Answer Generation
```

而：

```text
代码
├── Metric Source of Truth
├── Schema
├── Plan Validation
├── DSL Compiler
├── SQL Validation
├── Permission
├── Calculation
├── Result Validation
└── Answer Validation
```

这恰恰对应你之前总结的那个非常重要的思想：

> **大模型的不可靠性与灵活性，代码的可靠性与覆盖范围局限性，如何在合适的环节采取合适的方式。**

我认为你现在这套 SQLBot 改造，已经开始真正落到这个思想上了。

---

## 最后给你一个“必须修改 / 建议修改 / 可以后置”的清单

### 🔴 编码前建议必须解决

1. **增加 Semantic Resolution 层**
2. Metric 从“Prompt 知识”升级为“权威 ID”
3. Query Plan 区分 Intent Plan 和 Resolved Plan
4. LLM fallback 增加安全边界，不能 DSL 失败就无条件执行
5. 增加 Plan → SQL Semantic Validator
6. `metric_dimension_relation` 最好直接记录 metric-specific column mapping
7. Time Resolution 独立建模

### 🟡 第一轮实现过程中解决

8. Schema RAG 区分 Table Retrieval / Column Resolution
9. Schema Document 加入样本值、值域等信息
10. Calculation `expr` 尽量去掉，由代码注册公式
11. 增加 Answer Validator
12. Metric version / owner / approval / effective period

### 🟢 后续再做

13. 统计分析/预测引擎
14. 更复杂的多表 DSL
15. 跨数据源 Query Plan
16. 自动指标治理
17. 更复杂的 Result Validator
18. 全面的线上可信度运营平台

**总体上，我不建议推翻你现在的 v1.1。**它的主干方向是对的。真正需要做的是把它从：

> **Metric + RAG + Query Plan + DSL + Validator**

进一步收敛成：

> **Semantic Resolution → Resolved Plan → Deterministic Execution → Controlled LLM Fallback → Multi-layer Validation**

这样一来，你的改造就不仅仅是在“提高 Text2SQL 准确率”，而是在逐渐构建一个真正的**企业级可信问数 Runtime**。 粘贴的 markdown (1)。md(1)