# Source discovery（源发现管线，原 fd-scraw-harness 领域能力）

把一个「网站 / 行业」线索变成一条**可审批的数据源登记**：

```
discovery（一次发现运行）
  → candidates（候选源，带覆盖率与调整分）
  → analyses（单页/单源结构分析证据）
  → manifests（DatasourceManifest YAML：draft → approved | rejected）
  → 落地登记（crawl_sources / fd-industry-data，landed 标记如实反映）
```

状态全部落 central `fd_open_data` 的四张既有表（`discoveries` / `candidates` /
`analyses` / `manifests`），面板漏斗 `discovery_funnel` 直接读它们。

## 边界：LLM 归 Facet work，确定性归 OpenDataMCP

| 工作 | 谁做 |
|---|---|
| 联网搜索、开页面、看 DOM/API/表格、起草 DatasourceManifest YAML | Facet work 的 ACP agent（`source-onboarding` 能力卡 / 人工会话） |
| 落库 discovery/candidate/analysis、协议校验、覆盖率、draft 审批状态 | OpenDataMCP 内部管理函数（本模块，scope `data:admin`，**不是 MCP 工具**；**不调 LLM、不开浏览器、不抓外网**） |

这样退役了 fd-scraw-harness 的独立 MCP server、独立 LLM 编排、CLI 审批状态和
`harness.db`；编排与审批归 FACET（facet work），状态归 OpenDataMCP 单一真源。

## 8 个内部管理函数（scope `data:admin`，不注册为 MCP 工具；经 panel / CLI / 控制 API 调用）

| 工具 | 读/写 | 作用 |
|---|---|---|
| `source_discovery_record` | 写（追加） | 记一次发现运行 + 候选（按 URL 去重；对已登记源算 coverage + adjusted_score） |
| `source_discovery_list` | 读 | 列发现运行；传 `discovery_id` 看候选（按分排序）+ manifests |
| `source_analysis_save` | 写（追加） | 存候选的单页分析证据（DOM/API/表格/下载/表单），单字段 200k 截断 |
| `source_manifest_validate` | 读 | 干跑校验 DatasourceManifest YAML（协议模型 + 结构闸） |
| `source_manifest_save` | 写（追加） | 校验通过才落 draft；非法 YAML 拒绝且不落库 |
| `source_manifests` | 读 | manifest 队列 / 已批准 / 已拒绝（带 `landed`） |
| `source_manifest_decide` | 写（状态迁移） | 仅 draft 可 `approve`/`reject`；approve 复验 YAML，非法永不通过；重复决策返回 `invalid_state` |
| `source_coverage_check` | 读 | 单个 URL/名字对已登记源的覆盖判定 |

### 覆盖率口径（`coverage_check`）

对照 `crawl_sources`（已落地源）+ 非 rejected 的 `manifests`（name/`source_url`）：

- **covered**：同名，或同 host 且路径相同/互相嵌套（已落地源或 approved manifest）
- **partial**：只在 draft manifest 里命中，或同 host 不同路径
- **new**：无命中

候选调整分：`covered → score×0.3`，`partial → score×0.7`，`new → score`。

## Facet work 建源卡

```bash
# 生成 run-card/1 JSON（requires.kinds=["harness"], capabilities=["source-onboarding"]）
python -m fd_open_data_mcp.source_discovery card "昆明 花卉 拍卖 价格" > /tmp/card.json
python -m fd_open_data_mcp.source_discovery card "https://data.stats.gov.cn" --url > /tmp/card.json

# 交给 facet work 声明（harness 节点须声明 source-onboarding 能力）
facet work declare --card /tmp/card.json
```

卡片要求 agent 按 [`skills/fd-source-discovery/SKILL.md`](../skills/fd-source-discovery/SKILL.md)
执行，最后一行输出含 `source_discovery_recorded` 的 JSON 作为验收证据。
审批（`source_manifest_decide`）不交给建源卡，归人工或值守卡。

## 历史数据

fd-scraw-harness 的 `harness.db` 中有效记录（nbs-gdp / flowers-kifc-auction /
tencent-smoke 及关联 discovery、candidate、analysis）已迁入 central
`fd_open_data`；原库归档在 fd-scraw-harness 仓 `archive/`。