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

## 一条命令安装（用户级常驻定时器）

```bash
# macOS: 写 ~/Library/LaunchAgents/cloud.finddata.localnode.plist（StartInterval 600s）
# Linux: 写 ~/.config/systemd/user/cloud.finddata.localnode.{service,timer}（OnUnitActiveSec=10min）
python -m fd_open_data_mcp.localnode install
```

- 自动初始化 `~/.finddata/node`（已有 `node.json` 不覆盖），写 `<root>/bin/localnode-run.sh`
  （0600/700 权限；固化当前环境中的 `FD_*` 与 `MCP_BEARER_TOKEN`，因为 launchd/systemd 不继承交互 shell 环境），
  再加载用户级定时器，每 10 分钟执行一次 `localnode run-due`。
- 常用选项：`--root <dir>`、`--label <name>`（测试/多实例）、`--interval-minutes N`（1–1440）、
  `--python <exe>`（默认当前 `sys.executable`，保留 venv 符号链接）、`--repo <dir>`（工作目录，用于加载 `.env.local`）、
  `--dry-run`（只打印计划不动文件）、`--no-start`（只写文件不加载）、`--json`。
- 卸载：`python -m fd_open_data_mcp.localnode uninstall [--root <dir>] [--label <name>]`
  （移除定时器与启动脚本，保留 `<root>` 里的状态/账本/数据）。
- 验证：`python -m fd_open_data_mcp.localnode schedule`、`run-due --dry-run`；
  日志在 `<root>/logs/localnode.{out,err}.log`。
- 本机 2026-12-26 实测：`install` 后 `launchctl print gui/$(id -u)/cloud.finddata.localnode-selftest`
  可见 loaded，`uninstall` 后消失；不依赖豆包客户端/DAAS 进程常驻。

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
| facet work `tool` executor | ✅ 已接（W3.5） | paas-tide `facet/cli/work-commands.mjs` 按 `--tool-endpoint` / `FACET_WORK_TOOL_ENDPOINT` 注册 kernel `createToolExecutor`（不进 `executors` 注入分支、无 ACP harness 也注册）；本仓提供 `crawl_run_task` 工具 + `POST /local/rpc` 单次 POST JSON-RPC 桥 |

### facet work 侧（paas-tide 仓，`feat/facet-work-tool-executor`）

`facet/cli/work-commands.mjs` 的 `buildContext` 里，只要给了 http(s) 端点就 push 一个
`createToolExecutor`（默认 name `tool`、toolName `crawl_run_task`）

```
FACET_WORK_TOOL_ENDPOINT=http://127.0.0.1:8300/local/rpc
FACET_WORK_TOOL_CAPABILITIES=crawl-run
FACET_WORK_TOOL_TOKEN=<与 MCP_BEARER_TOKEN 相同，可选>
FACET_WORK_TOOL_NAME=crawl_run_task        # 默认即此；换工具才要改
```

也支持 flags：`--tool-endpoint --tool-capabilities --tool-name --tool-token --tool-timeout-ms --tool-executor`；
端点非 http(s) 是 USAGE 错误；没给端点就什么都不注册（tool 卡落 `not_executed/no_executor`，绝不回退成 LLM 会话）。
同批修了 kernel 的一个真 bug：cron cadence 经 store JSON 往返后 `parsed.minute/hour` 的 Set
变成 `{}`，`nextOccurrence` 报 `parsed.hour is not iterable`；现在 `cadence.kind === "cron"`
且带 `expr` 时按 `parseCronExpression(expr, tz)` 重解析（`packages/facet-kernel/src/work.js`，
`test/facet-work-cadence.test.mjs` 有 JSON 往返回归）。

### 本地节点侧（本仓）

- 工具 `crawl_run_task(owner_kind, owner_id, task_id)`（`fd_open_data_mcp/intake_tools.py`）：
  owner 作用域执行一条自己的 CrawlTask → `localnode.runner.run_task_local` → 写
  `<FD_LOCAL_NODE_ROOT>/runs.jsonl`（`rows` 取 `delivery.rows_written`）并发 `crawl.run` 事件；
  别人的任务 `not_found`，不在 `FD_INTAKE_OWNER_IDS` 的 owner `forbidden`。
- 桥 `POST /local/rpc`（`fd_open_data_mcp/localnode/rpc.py`）：只服务 JSON-RPC `tools/call` →
  进程内 `mcp.call_tool`（**同一道鉴权门**：`GrantAuthMiddleware`（legacy bearer / delegation grant /
  仅回环）→ `AuthzMiddleware` 按 scope 裁决）；非 `tools/call` 回 `-32601`，未知工具 `-32000
  permission_denied`，坏 body HTTP 400 `-32700`；回包 `{result:{content:[{type:"text",text}],isError}}`
  对齐 kernel `createToolExecutor` 的解析。
- **启动 face**：`crawl_run_task` 是唯一的 local face 工具（scope `data:admin`），默认 consumer 面
  不注册它。供 `/local/rpc` 使用的 server 必须设 `FD_OPEN_DATA_FACE=local`（否则 `tools/call` 报
  `unknown_tool`）；纯消费数据面用默认 consumer 面即可。

端到端演练（真实抓取 `https://example.com/`，带 `MCP_BEARER_TOKEN`）：
`facet work declare` 一张 `crawl_task_card` → `facet work tick --once --now <nextAt+5s>` →
`settled: committed/pass/executor=tool` → 交付行 `{"headline": "...", "_url": "https://example.com/"}`、
`runs.jsonl` 一行、facet ledger 一行 `tool/pass`。重跑：`PAAS_TIDE_DIR=<paas-tide 检出> bash scripts/e2e-facet-work-tool-executor.sh`（默认只写 `/tmp/fd-e2e-w35`，不碰真实 `~/.finddata/node`）。
