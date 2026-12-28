---
name: fd-open-data
description: Open-data toolkit (fd-open-data-mcp) — search concepts, read verified series, query the layered data contract, and set up owner-scoped self-serve crawls (probe → request → local run-due).
---

# fd-open-data（开放数据面）

工具来自 **fd-open-data-mcp** 的 consumer 面（55 个工具，scope `data:read` + `data:crawl:request`）。
`fd-mcp-registry` 的 gateway face 见 `faces/open-data.yaml`（面名 `open-data`，网关 scope `mcp-open-data-execute`，登记后由运维启用）。

## 什么时候用哪个

| 想做什么 | 工具 |
|---|---|
| 模糊找概念/实体 | `ai_search`（只调一次；不要和 semantic_search 等并排重复调） |
| 已知实体代码取数 | `read` / `read_series` / `price_series` / 垂类读数 |
| 看分层数据集的健康/可信度 | 运维面 `dataset_health` / `dataset_query`（`trust.verdict` ∈ pass/fail/inconclusive/stale/unverified） |
| 给一个 URL 建自助采集 | `source_probe` → `source_request` |
| 看自己的采集任务 / 取回数据 | `crawl_tasks` / `crawl_task` / `crawl_result` |
| 记/查数据流 | `data_flow_*` / `notify` |

## 规则（容易踩的坑）

1. **排期永远是 UTC 入库、人话展示**：`source_request(cadence=…)` 收 `hourly`/`daily`/`weekly`
   或 5 段 UTC cron；返回的 `schedule.human` 已经是「每天 22:00 UTC（Asia/Shanghai 次日 06:00）」
   这种两套时钟的人话——**不要把 cron 原样转给用户**。
2. **先 probe 再 request**：`source_probe(url)` 会过安全闸（scheme/字面 IP/DNS/重定向逐跳/robots），
   返回 `tables`、`field_candidates` 和 `suggested_extraction_spec`。被拒（`ok=false`）就停下，
   不要换个 URL 硬试；`needs_fields=true` 时让用户给字段，不要硬造规则。
3. **执行在本地节点**：`source_request`/`crawl_request` 只落任务（owner 作用域、自己的 custody）；
   真正抓取由本地节点 `python -m fd_open_data_mcp.localnode run-due`（或 facet work 的 tool executor）
   按排期执行，结果写 `runs.jsonl` 账本，用 `crawl_result(task_id)` 读回。
4. **口径约定一次记下、下次取数生效**：`convention_record(concept, kind=…)`
   - `prefer_dataset` + `params.dataset_id` —— 换绑定数据集；
   - `round` + `params.digits` —— rows.value 四舍五入；
   - `note`（默认）—— advisory，随信封回显。
   下次 `dataset_query(concept)` 的信封 `conventions[]` 会写明 `applied` 与 `reason`。
5. **可信度看 `trust.verdict`**：`unverified` 不是「可信」，`stale` 是「判定针对旧版本」；
   没判定时不要声称通过。
6. **身份**：owner 参数必须在部署允许集内（`FD_INTAKE_OWNER_IDS`），传错会得到 `forbidden`；
   被安全闸拒的目标 `status='blocked'` 且零请求。
