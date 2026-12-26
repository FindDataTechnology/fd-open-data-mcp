# 自助爬虫：source_probe → source_request → 本地节点（run-due）

ai-native-substrate W3。把「提一个 URL，说一个频率」到「持续有数据」做成闭环，
全程两个 MCP 工具 + 一条本地命令：

```
source_probe(url)  →  结构证据 + suggested_extraction_spec
        │
        ▼
source_request(owner, url[, fields][, cadence])  →  CrawlTask（UTC cron）
        │
        ▼  本地节点（cron/launchd 或 facet work tool executor）
run-due  →  安全闸 → 抓取抽取 → 交付到自己的 custody → runs.jsonl 账本
        │
        ▼
crawl_result(task_id)  →  读回交付的行
```

## `source_probe`（MCP，commercial，scope `data:crawl:request`）

- 安全闸：`check_target`（scheme / 字面 IP / DNS 解析）→ 重定向逐跳 `check_redirect`
  → `robots.txt`（`robots_allows`）。被拒 → `ok=False`、`stage` ∈ `safety|robots|redirect|fetch`、
  0 内容返回（`requests_sent` 标出实际发了几次请求）。
- 抓一页 HTML 后抽**结构证据**（纯函数 `analyze_html`，离线可测）：
  - `title`；
  - `tables`：`{index, rows, cols, headers, sample_rows}`（前 5 张）；
  - `field_candidates`：带 `id`/`class` 的元素按出现次数排（≥2 次、文本 ≤240 字），
    `{selector, tag, count, sample}`；
  - `suggested_extraction_spec`：`title` + top 4 候选（满足 `validate_extraction_spec`）；
    页面没有可区分结构 → `[]` 且 `needs_fields=True`（**不硬造规则**）。
- 每次调用（含被拒）写一行台账 `<layers_root>/source_probes.jsonl`
  （`FD_SOURCE_PROBE_LEDGER` 可覆盖）。

## `source_request`（MCP，commercial，scope `data:crawl:request`）

参数：`owner_kind, owner_id, url, fields?, cadence?, label?, respect_robots=True`。

1. owner 必须在部署允许集内（`FD_INTAKE_OWNER_IDS` / `FD_INTAKE_OWNER_KIND+ID`，fail-closed）；
2. `cadence` 先 `normalize_cadence()`（`hourly/daily/weekly` 或 5 段 UTC cron），非法直接 `rejected`；
3. 先 `source_probe`；`ok=False` → `probe_failed`（带 stage/reason）；`fields` 省略且 probe
   没有建议字段 → `needs_fields`；
4. `submit_crawl_task` 落一条 **自己的** `CrawlTask`（`target_spec` 用 probe 的 `final_url`），
   返回 `{status, task, schedule, probe}`——其中 `schedule` 是 `schedule_view()` 的人话排期
   （UTC + 本地），**不是裸 cron**。

工具注解：两个工具都是 `WRITE_OPEN_WORLD_NOT_IDEMPOTENT`（读外网实时内容 + 每次追加一行
台账/任务行；自动审批策略不该把它们当只读/可重放）。

## 跑起来

```bash
# 1. 提交（MCP 工具，或同进程调用）
source_request(owner_kind="internal", owner_id="team-a",
               url="https://example.com/quotes", cadence="daily")
# → schedule: 每天 22:00 UTC（Asia/Shanghai 次日 06:00）

# 2. 本地节点按到期执行（可挂 cron/launchd，每 10 分钟跑一次）
python -m fd_open_data_mcp.localnode run-due

# 3. 读回交付的行
crawl_result(owner_kind="internal", owner_id="team-a", task_id=<id>)
```

边界（与 `crawl_request` 同）：写只落调用者自己的 custody，不写 canonical；被安全闸拒的
目标 `status='blocked'` 且零请求；`source_request` 只抓 probe 那一页，后续抓取全部发生在
本地节点 `run-due`（或 facet work 的 tool executor）。