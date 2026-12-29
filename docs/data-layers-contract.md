# 数据分层契约 v0（L1 取数 / L2 数据处理 / L3 投研分析）

状态：v0（2026-12-26）· 试点：`dounan-flower-price`（斗南花卉日价）
实现：`fd_open_data_mcp/layers/`（本文件与实现同仓，契约变更需同步改 `contracts.py` 与 `tests/test_data_layers.py`）

---

## 0. 三层与五条不变式

| 层 | 名字 | 一句话 | 唯一产出 |
|---|---|---|---|
| L1 | 数据获取（取数面） | 按源取回**原样字节**并记一笔运行账 | `RawCapture` |
| L2 | 数据处理（数据面） | 只读 raw，解析归一 + 质量门 + 语义绑定 | `DatasetSpec` / `DatasetVersion` / `ConceptBinding` |
| L3 | 投研分析（研究面） | 只读 Dataset 与绑定，产指标/看板/报告/告警 | 查询信封 `QueryEnvelope` |

不变式（硬约束，评审逐条对）：

- **I1 下层不知上层**：L1 的代码与清单不得出现 concept/metric/industry/分析词；L2 不得出现研究/策略/回测；L3 不得出现 URL/spider/调度。
- **I2 上层只通过契约读下层**：L3 不读 raw；L2 不访问网络。
- **I3 每层可独立重放**：同一批 `RawCapture` 重放 → 同一 `DatasetVersion.version`（确定性）；同一 Dataset → 同一查询结果。
- **I4 每层独立验收**：L1 看取数成功率/节律；L2 看 quality/watermark；L3 看指标/回测/看板。
- **I5 id 串联**：`capture_id → dataset_id@version → concept → research output`，任何对外数字都能回溯到 raw 字节。

---

## 1. L1 契约：`RawCapture`

| 字段 | 类型 | 说明 |
|---|---|---|
| `capture_id` | str | `cap_<16hex>` = sha256(`source_id \n url \n content_hash \n fetched_at`)[:16] |
| `source_id` | str | 源标识（如 `dounan-flower-price`） |
| `run_id` | str | L1 运行账 id（一次 run 一行：started_at / finished_at / status / captures） |
| `fetched_at` | str | UTC ISO-8601，带 `Z` |
| `url` | str | 实际请求 URL |
| `http_status` | int | HTTP 状态码 |
| `content_type` | str \| null | 响应 Content-Type |
| `content_hash` | str | 原始字节的 sha256 hex（**解码前**） |
| `bytes_ref` | str | 内容寻址相对路径：`blobs/<hash[:2]>/<hash>` |
| `bytes_size` | int | 原始字节数 |
| `encoding` | str \| null | 文本解码用的 charset（可空） |

规则：

- L1 的成功 = **拿到非空字节 + HTTP 200**，不代表解析成功；`zero_bytes` / `blocked-auth` / `rate-limited` / `failed` 各记各的状态。
- raw 字节**不可变**（内容寻址，同 hash 只存一份）；`fetched_at` 每次都记，哪怕内容没变。
- L1 不知道列、单位、概念、指标、行业、质量断言。

## 2. L2 契约：`DatasetSpec` → `DatasetVersion`

### 2.1 `DatasetSpec`（数据集的声明）

| 字段 | 说明 |
|---|---|
| `dataset_id` | `<source_id>.<name>`，如 `dounan-flower-price.quotes` |
| `source_id` | 来源（L1 的 source_id） |
| `title` | 人读标题 |
| `grain` | 唯一键列（如 `["price_date", "item", "unit"]`） |
| `period_field` | 期间/水位字段（如 `price_date`，YYYY-MM-DD） |
| `columns` | `[{name, type, unit, nullable, description}]`，type ∈ str/float/int/date/datetime/bool/json |
| `parser` | 解析器标识 `<name>@<version>`（L2 自己的代码，只读 raw） |
| `quality` | 断言列表（见 2.3） |
| `freshness_slack_days` | 水位落后今天超过多少天判 stale（默认 3） |

### 2.2 `DatasetVersion`（一次构建的产物）

| 字段 | 说明 |
|---|---|
| `dataset_id` | 同 spec |
| `version` | sha256(canonical rows)[:16]；同数据 → 同 version（幂等） |
| `spec_hash` | sha256(spec 的 canonical json)[:16] |
| `built_at` | UTC ISO-8601 |
| `rows_count` | 行数 |
| `watermark` | `max(period_field)`（str \| null） |
| `coverage` | `{min, max}`（period_field） |
| `quality` | `{ok: bool, checks: [{id, ok, detail}]}` |
| `lineage` | `{capture_ids: [...], parser}` |
| `rows` | canonical rows（按 grain 排序） |

规则：

- **version 只由行内容决定**（排序后的 canonical JSON 的 sha256 前 16 位）：重放不出新版本；内容变了才有新版本。
- 质量门 `quality.ok == false` 的版本**不进 latest**（隔离），`latest` 仍是上一个通过版本；读取方永远只看到通过质量门的版本。
- 新的 watermark **不得小于** 上一通过版本（否则判 `watermark_regressed`）。
- L2 不知道行业、研究、回测、看板、agent。

### 2.3 质量断言（`quality` 列表）

| `kind` | 参数 | 判定 |
|---|---|---|
| `rows_non_empty` | — | rows_count > 0 |
| `grain_unique` | — | grain 列组合无重复 |
| `period_not_null` | — | period_field 全非空且形如 YYYY-MM-DD |
| `column_not_null_ratio` | `column`, `min_ratio`（默认 0.5） | 该列非空占比 ≥ min_ratio |
| `numeric_non_negative` | `columns` | 数值列 ≥ 0（None 不算） |
| `watermark_regressed` | —（与上一通过版本比） | watermark < 上一版 → 红 |

### 2.4 `ConceptBinding`（L2 的语义子层）

| 字段 | 说明 |
|---|---|
| `concept` | 概念码（如 `price.high`） |
| `dataset_id` | 绑定的数据集 |
| `column` | 绑定的列 |
| `unit` | 该绑定的单位（以 dataset 声明为准） |
| `confidence` | 0..1 |
| `provenance` | `manual` / `proposal:<who>` |
| `reviewed` | 是否经人确认 |

规则：只有 `reviewed: true` 的绑定才进查询面；未 review 的只是提案。

## 3. L3 契约：`QueryEnvelope`（MCP 形状的返回）

`query_concept(concept)` 返回：

```json
{
  "concept": "price.avg",
  "dataset_id": "dounan-flower-price.quotes",
  "column": "price_avg",
  "unit": null,
  "source_id": "dounan-flower-price",
  "dataset_version": "70d0066656d030d5",
  "as_of": "2026-12-25T20:38:22Z",
  "watermark": "2026-12-23",
  "freshness": {"state": "fresh", "lag_days": 3, "slack_days": 4},
  "rows": [{"period": "2026-12-23", "value": 6.01, "item": "马蹄莲", "unit": "元/枝"}]
}
```

- `as_of` = lineage 里 captures 的最大 `fetched_at`（没有 capture 时退回 `built_at`）。
- `freshness.state` ∈ `fresh` / `stale` / `unknown`（无 watermark 时 unknown）；`lag_days = 今天 - watermark`，超过 `freshness_slack_days` 判 stale。
- 每行带 `period` 与 `value`；`unit` 优先取行内 `unit` 列（花价按品种有 元/枝、元/把 等），没有 unit 列时退回 binding/列的 unit，所以列级 `unit` 可以是 null。

## 4. 现存耦合点（要按本契约拆的）

| 现在 | 属于 | 应改为 |
|---|---|---|
| `fd-industry-data/spiders/*/manifest.yaml` 的 `columns` | L2 | dataset spec（`DatasetSpec.columns`） |
| 同上 `concepts` / `entities` | L2 语义 | `ConceptBinding`（concept → dataset.column） |
| 同上 `data_period_field` | L2 | `DatasetSpec.period_field` |
| `crawl_policies.concept_ids` | L1 政策引用 L2/L3 概念 | 引用 `dataset_id` |
| `refresh/runner.refresh_concept(concept_id)` | 以 concept 为抓取单位 | 以 dataset 为刷新单位 |
| 原 `fd-scraw-harness`（2026-12-26 已退役）生成 manifest 时连 `concepts` 一起生成 | 上游焊死 | 已改为 source-discovery 内部管理函数只生成 L1 采集字段（`docs/source-discovery.md`） |

拆完后 L1 manifest 只剩：`source_url / schedule(UTC) / auth_profile / requires_env / limit_kind / site / 出口`。

**2026-12-26 已拆**（`fd-industry-data` 仓 `feat/data-layers-manifest`）：

- `spiders/<src>/manifest.yaml` = L1 采集面；`spiders/<src>/dataset.yaml` = L2 DatasetSpec
  （`datasets[].{command, dataset_id, columns, period_field, grain?, quality?}`）；
  `spiders/<src>/bindings.yaml` = L2 语义面（`bindings[]` + `entities[]`）。
- 访问器 `fd_industry_data.manifest_layers`（`columns_for_command` / `period_field_for` /
  `bindings_for` / `entities_for`）先读新文件、回退旧 manifest 内联字段；
  `validate_manifests.py` 把残留 L2 字段判违规，`scripts/split_manifest_layers.py` 幂等迁移
  （168 源：162 拆分 / 6 旧式无 L2）。落地说明见
  `fd-industry-data/docs/data-layers-manifest-split.md`。
- 下表里 `crawl_policies.concept_ids`、`refresh/runner.refresh_concept` 两行仍待做（不属于
  manifest 拆分；`fd-scraw-harness` 已退役，源发现与审批归 OpenDataMCP 内部管理函数（非 MCP）
  `source_discovery_tools.py`，不再单独接回）。

## 5. 试点（本仓 `fd_open_data_mcp/layers/`）

- 契约实现：`contracts.py`（RawCapture / DatasetSpec / DatasetVersion / ConceptBinding / QueryEnvelope）
- 存储：`stores.py`（`RawStore` 内容寻址 + `DatasetStore` + `BindingStore`，默认根 `~/.finddata/layers/`）
- 试点解析器：`flower.py`（dounan 列表页 + 正文页解析，只读 raw HTML）
- 试点编排：`dounan_pilot.py`（L1 抓取 → L2 build → L3 binding/query）
- 增量回路：`dounan_tick.py`（tick 一次：列表页找未抓过的文章 → 抓新文章 → 用每篇最新 capture 重建 dataset → query 信封；状态 `<root>/state/dounan-flower-price.json`）
- 单测：`tests/test_data_layers.py`（无网络，含 tick 幂等的桩 session 用例）
- 实跑命令：
  ```bash
  ~/finddata/fd-open-data-mcp/.venv/bin/python -m fd_open_data_mcp.layers.dounan_pilot --pages 2 --articles 6
  ~/finddata/fd-open-data-mcp/.venv/bin/python -m fd_open_data_mcp.layers.dounan_tick --pages 1
  ```
- 实跑结果（2026-12-26，真实站点）：
  - pilot：2 页列表 + 6 篇文章 = 8 个 `RawCapture`（全 200）→ L2 139 行、6 天（2026-12-18..2026-12-23）、质量 6 项全绿、version `70d0066656d030d5` → L3 `query_concept("price.avg")` 返回 `fresh`（lag_days=3 / slack=4）。从 raw 字节重放 L2 得同一 version。
  - tick #1：首页 7 个候选 → 新抓 1 篇 → 163 行、coverage 2026-12-17..2026-12-23、version `55c8d8abf6cace7e`、`fresh`。
  - tick #2：新抓 0 篇 → version / 行数 / coverage 不变（幂等）。
- 重放要点：正文页自身带 `ArticleTitle` / `PubDate` meta（`parse_article_meta`），L2 只读 raw 字节即可解析，不依赖列表页 meta；raw 默认落 `~/.finddata/layers/`，测试用 `tmp_path`。
- v0 的 `versions/<version>.json` 内嵌 `rows`（小数据集够用）；大数据集后续改列存/外部引用。

## 6. 下一步（本契约下待做）

1. **本地回路调度宿主（未定）**：`dounan_tick.tick()` 已经是调度器无关的单次执行体；宿主二选一待拍板——
   A. DAAS 自带常驻 runner（目标真源里用户本地 DAAS 安装的 cron 目前被 suppress，需解掉）；
   B. 复用 FACET work 定时任务。
2. **拆 `fd-industry-data` manifest**：把 `columns` / `concepts` / `entities` / `data_period_field` 从 L1 manifest 里拆到 L2 spec 与 ConceptBinding（见 §4 表）。
3. 把 L3 查询信封注册成 MCP 工具（现在 `query_concept()` 已是信封形状，只差工具壳）。