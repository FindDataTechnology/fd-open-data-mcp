---
name: fd-open-data
description: Open-data toolkit (fd-open-data-mcp) — six unified read tools for concepts/entities/series and vertical datasets (hotel/restaurant/flower), plus built-in cloud crawl deployment requests (apply, track, read delivered rows).
---

# fd-open-data（开放数据面）

工具来自 **fd-open-data-mcp** 默认 consumer 面（8 个工具）：
- 统一六读工具（scope `data:read`）：`capabilities` / `discover` / `list` / `get` / `read` / `coverage`
- 内置云采集申请（scope `data:crawl:request`）：`crawl_request` / `crawl_request_status`

旧工具名（`ai_search` / `hotel_*` / `source_probe` 等）不再出现在 `tools/list`，不要凭记忆调用。

## 什么时候用哪个

| 想做什么 | 怎么调 |
|---|---|
| 看支持哪些 kind / 字段 | `capabilities()` |
| 模糊找概念/实体 | `discover(query="...")`（只调一次，不要并发 fan-out） |
| 看概念/实体/垂类宇宙 | `list(kind="concept"|"entity"|"hotel"|"restaurant"|"flower", filters={...})` |
| 按代码取一个实体/公司 | `get(kind="entity", identity={{"entity_type":"stock","code":"600519"}})` |
| 读常规指标序列 | `read(kind="observation", identity={{"concept_id":1,"entity_type":"country","entity_id":1}}, filters={{"start":"...","end":"..."}})` |
| 读酒店 KPI / 酒店序列 | `read(kind="hotel_kpi", identity={{"company_code":"...","metric":"..."}})`；`read(kind="hotel_series", identity={{"code":"hotel...."}}, filters={{"start":"...","end":"..."}})` |
| 看酒店/餐饮/花卉事件与财务 | `list(kind="hotel_event"|"restaurant_event"|"restaurant_financial"|"flower_financial", filters={...})` |
| 看覆盖与缺口 | `coverage(kind=..., identity=..., filters=...)` |
| 申请云平台代部署爬虫 | `crawl_request(target_url="https://...", cadence="daily")`（只需给 URL，平台自动 probe 并生成字段建议） |
| 看自己的申请进度 / 取回数据 | `crawl_request_status()` 或 `crawl_request_status(task_id=..., include_result=True)` |

## 规则（容易踩的坑）

1. **先看 capabilities**：kind、filter、identity 字段以 `capabilities()` 返回为准；不要猜旧工具名。
2. **云采集是内置能力**：用户不需要会写爬虫、也不需要有电脑。登录调用带 delegation grant 时，
   `grant.sub` 自动成为 owner（默认 `owner_kind=wire`），用户无需自报身份；共享 bearer/旧部署
   仍兼容显式 `owner_kind`/`owner_id` 并校验部署允许集。先 probe 再 request：只给 `target_url` 就会自动建申请；
   `dry_run=True` 可只拿 probe 证据（tables / field_candidates / suggested_extraction_spec），不建任务。
3. **排期永远是 UTC 入库、人话展示**：`crawl_request(cadence=...)` 收 `hourly`/`daily`/`weekly`
   或 5 段 UTC cron；返回的 `schedule.human` 已经是「每天 22:00 UTC（Asia/Shanghai 次日 06:00）」
   这种两套时钟的人话——**不要把 cron 原样转给用户**。
4. **被安全闸拒绝就停下**：probe 返回 `ok=false` 或申请 `status='blocked'` 时不要换 URL 硬试；
   `needs_fields=true` 时让用户给字段，不要硬造规则。申请只写调用者自己的 custody，不写 canonical。
5. **覆盖别编造**：`coverage()` / 垂类结果的 `unavailable` 与 `gaps` 是事实，要原样告知用户；
   没有行就说未取得，不补零不外推。
6. **数据范围**：公开面（public）只暴露同样六个读工具并强制 verified+非废弃概念；云采集申请与
   垂类内部数据只在登录后的 consumer 面可用。
