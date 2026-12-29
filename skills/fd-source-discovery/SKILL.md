---
name: fd-source-discovery
description: 源发现管线（OpenDataMCP 控制面，非 MCP 工具）——把一个网站/行业线索变成可审批的数据源登记：discover（搜索/浏览由 agent 自己做）→ 记录候选与覆盖 → 保存页面分析证据 → 起草并校验 DatasourceManifest → 存 draft。适用于「给一个网站/行业建持续数据源」「侦查数据源」「这个源我们有没有登记过」「起草/校验 DatasourceManifest」。
---

# fd-source-discovery（源发现管线）

状态操作走 **fd-open-data-mcp 的控制面 CLI**（`python -m fd_open_data_mcp.source_discovery ...`）。
它们不是 MCP 工具：MCP live face 只保留 consumer 8 个读/采集申请工具 + local 1 个执行钩子，
管理/管线函数只作为控制面 handler 存在，由 CLI / panel / 控制台控制 API 调用。

控制面只做确定性状态：落库、协议校验、覆盖率、draft 状态；
**搜索、开页面、看 DOM/API/表格、起草 YAML 由你自己做**（用你的 web 搜索 / 浏览器能力），
控制面不调 LLM、不抓外网。

## 管线（严格按顺序落库）

| 步骤 | 干什么 | 命令（`python -m fd_open_data_mcp.source_discovery`） |
|---|---|---|
| 1 | 搜候选源（关键词或 URL），逐个核对页面结构 | 你自己的搜索/浏览 |
| 2 | 记发现运行 + 候选列表 | `record "<query>" --query-type keyword --candidates-file /tmp/candidates.json` |
| 3 | 对最有价值的候选存页面分析证据 | `analysis-save <candidate_id> --payload-file /tmp/analysis.json` |
| 4 | 起草 DatasourceManifest YAML → 先干跑校验 | `manifest-validate /tmp/manifest.yaml` |
| 5 | 校验通过后存为 draft | `manifest-save <discovery_id> /tmp/manifest.yaml --analysis-id <analysis_id>` |
| 6 | 核对落库结果（discovery 详情 / manifest 队列） | `list --discovery-id <discovery_id>` / `manifests --status draft` |
| — | 审批（不归本技能，归人工/值守/控制台） | `manifest-decide <manifest_id> approve|reject --reason ...` |

所有子命令输出 JSON；失败时也返回 JSON 错误/校验失败列表，按输出字段判断结果。

## 输入参数要点

- `record` 的 `--candidates-file` 是 JSON 数组：
  `[{"url": "...", "title": "...", "description": "...", "estimated_data_type": "...", "score": 0-100}]`
  - 按 URL 去重；每个候选自动跑覆盖判定：`coverage_status` ∈ covered/partial/new，
    `adjusted_score` = covered×0.3 / partial×0.7 / new×1。
  - 也可用 `--candidates-json '[...]'` 内联传入；`--query-type url` 用于 URL 线索。
- `analysis-save` 的 `--payload-file` 是 JSON 对象，可含：
  `page_url?`, `page_title?`, `dom_snapshot?`, `api_endpoints?`, `data_tables?`,
  `download_links?`, `forms?`, `raw_analysis?`（对象会自动 JSON 序列化，单字段最多 200k 字符）。
- `manifest-save`：非法 manifest 返回 `saved: false` + failures，**不落库**；
  合法落 `status="draft"`，返回里带 `coverage`（审批人看重复用）。
- `manifest-decide`：**建源流程不要调用它**——审批是人工/值守/控制台动作；
  approve 会复验 YAML，非法永不通过；非 draft 的重放返回 `invalid_state`。

## 规则（容易踩的坑）

1. **不伪造**：没打开过、没核对的 URL 不要记分；`analysis-save` 的证据必须来自真实页面。
2. **先 validate 再 save**：`manifest-validate` 是干跑（不写库），valid=false 时按 failures 改 YAML。
3. **Manifest 协议**：`fd-open-data-protocol` 的 DatasourceManifest（`version`、`name`、`label`、
   `source_url`、`functions[].command/columns/frequency`、`concepts[]`、`fetch.runner|module`）。
   没 `fetch` 只给 warning；`functions` 为空、`fetch.module` 需是 `pkg.mod:func`。
4. **覆盖率口径**：covered = 同名或同 host 同/嵌套路径且已落地（crawl_sources / approved manifest）；
   partial = 只在 draft 命中，或同 host 不同路径；new = 无命中。covered 的源不要重复建，告知用户已覆盖。
5. **landed 是事实**：`manifests` 的 `landed=true` 才表示已进 crawl_sources；
   approved 但 landed=false 只是「批准了，还没登记落地」。
6. **收尾输出**：最后一行输出 JSON
   `{"source_discovery_recorded": true, "discovery_id": ..., "manifest_id": ...}`（facet work 卡验收用）。
   `source_discovery_recorded` 这个字符串必须原样出现。
7. 被安全闸拒的目标/取不到的数据如实写「未取得」，不要编造。