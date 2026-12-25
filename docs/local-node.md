# 本地节点（local node）—— crawl_tasks 的确定性执行器

ai-native-substrate W3。定位：在 FACET work 的模型里，DAAS 用户的这台机器是一台
**executor node**——FACET 管排期/租约/账本，节点按 `cadence`（UTC cron）把到期的
`CrawlTask` 挑出来执行；**不开 LLM 会话**。

代码：`fd_open_data_mcp/localnode/`（`schedule.py` / `runner.py` / `workcard.py` /
`node.py` / `cli.py`），测试：`tests/test_localnode.py`。

## 目录布局（`~/.finddata/node`，`FD_LOCAL_NODE_ROOT` 可覆盖）

```
<root>/node.json        节点清单：node_id / db.dsn_env / mcp host:port / display_tz / scheduler.cron_tz=UTC
<root>/state/           节点状态（预留：心跳、租约）
<root>/work/cards/      render-cards 产出的 facet run-card/1（fd-crawl-task-<id>.json）
<root>/runs.jsonl       run-due 的追加账本（每次执行一行，崩溃不丢已执行行）
```

## 三条契约

### 1) 排期：存 UTC、给人看人话

- `CrawlTask.cadence` 写 5 段 **UTC** cron，或别名 `hourly` / `daily` / `weekly`
  （展开为 `17 * * * *` / `0 22 * * *` / `0 22 * * 0`）。写入时 `normalize_cadence()` 校验。
- 渲染层只调 `schedule_view()`，永远同时给 UTC 和本地时钟，**不把裸 cron 丢给用户**：

  ```
  $ python -m fd_open_data_mcp.localnode schedule
  #7  斗南报价  [submitted]
      排期: 每天 22:00 UTC（Asia/Shanghai 次日 06:00）
      下次: UTC 2026-12-26T22:00:00Z / 本地 2026-12-27T06:00:00+08:00  ← 到期
  ```
- 展示时区由 `FD_DISPLAY_TZ`（默认 `Asia/Shanghai`）决定，**只影响显示**；到期判定恒按 UTC。

### 2) 到期判定 + 本地执行（`runner.py`）

- 一次性任务（`cadence` 为空）：`status='submitted'` 即到期；`delivered`/`failed` 后不再到期。
- 周期任务：`next_run(cron, after=max(created_at, updated_at)) <= now` 即到期；
  `blocked`/`rejected`/`running` 跳过；失败的下个窗口再试。
- 每次执行把 `CrawlTask.updated_at` 显式写回 `now`（该列**没有 onupdate**）——同一窗口不会重复触发。
- 每次执行向 `<root>/runs.jsonl` 追一行：`{ts, task_id, owner, label, cadence, schedule,
  status, outcome, reason, rows, duration_ms, next_run_utc}`。执行抛异常也记一行 `failed`，不打断循环。

```bash
python -m fd_open_data_mcp.localnode run-due --dry-run   # 只列到期
python -m fd_open_data_mcp.localnode run-due             # 执行 + 写账本
```

### 3) facet `run-card/1`（`workcard.py`）

每个周期任务渲染成一张卡（字段对齐 paas-tide `packages/facet-kernel/src/work.js::validateRunCard`）：

```json
{
  "schema": "run-card/1",
  "id": "fd-crawl-task-7",
  "title": "本地采集：斗南报价",
  "input": {
    "prompt": "执行本地采集任务 #7（斗南报价），排期 每天 22:00 UTC（Asia/Shanghai 次日 06:00）；owner=internal/team-a。",
    "arguments": {"owner_kind": "internal", "owner_id": "team-a", "task_id": 7}
  },
  "requires": {"kinds": ["tool"], "capabilities": ["crawl-run"]},
  "acceptance": [{"id": "crawl-delivered", "kind": "output-contains", "expect": "delivered"}],
  "deadline": {"seconds_max": 900},
  "cadence": {"cron": "0 22 * * *", "tz": "UTC"}
}
```

- 无宿主句柄字段（`executor`/`session`/`pid`…）；`tz` 显式 `"UTC"`；`acceptance` 非空。
- `requires.kinds=["tool"]` + capability `crawl-run`：只匹配「确定性工具执行器」，
  宿主没注册就不领牌，不会退化成开 LLM 会话。`validate_card()` 是 kernel 校验的镜像，测试守住。

## 宿主：谁来 tick

| 宿主 | 状态 | 说明 |
|---|---|---|
| cron / launchd | ✅ 现在可用 | `*/10 * * * * cd <repo> && <venv>/python -m fd_open_data_mcp.localnode run-due`（进程内自带 due 判定，跑空是常态） |
| facet work `tool` executor | ⏳ 宿主侧待接 | kernel 已有 `createToolExecutor({name, capabilities, endpoint, toolName})`（发 JSON-RPC `tools/call`，参数取 `task.card.input.arguments`）；`facet/cli/work-commands.mjs` 目前只注册 harness + steward-duty 两个 executor，没接 tool executor |

接 facet work 需要两小步（paas-tide 仓，均不改 kernel）：

1. `facet/cli/work-commands.mjs` 在 executors 组装处按环境变量注册一个 tool executor：

   ```js
   const toolEndpoint = strFlag(flags["tool-endpoint"]) ?? (env.FACET_WORK_TOOL_ENDPOINT || null);
   if (toolEndpoint && !Array.isArray(deps.executors)) {
     executors.push(createToolExecutor({
       name: "fd-crawl",
       capabilities: parseCapabilityList(flags["tool-capabilities"] ?? env.FACET_WORK_TOOL_CAPABILITIES) ?? [],
       endpoint: toolEndpoint,
       toolName: strFlag(flags["tool-tool"]) ?? env.FACET_WORK_TOOL_NAME ?? "crawl_run_due",
     }));
   }
   ```
2. 一个**单次 POST 即回**的 JSON-RPC `tools/call` 端点（kernel 的 tool executor 不做
   initialize / session 握手；FastMCP streamable-http 默认要握手）——要么给本地 MCP
   开无状态 HTTP（stateless_http），要么加一个薄 JSON-RPC 桥（把 `tools/call` 转给进程内 FastMCP）。

> 结论：**due 判定、账本、工作卡、run-card 字段**都在本仓落地并有测试；
> 只差 paas-tide 侧注册 executor + 端点形状这一处宿主接线。