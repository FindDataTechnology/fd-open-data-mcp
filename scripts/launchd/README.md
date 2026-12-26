# 数据分层回路调度宿主（launchd 用户级 LaunchAgent）

> 模板目录 `scripts/launchd/`（原 `deploy/launchd/`：公开仓 OSS sanitize 禁止 `deploy/` 路径）。

`cloud.finddata.layers-tick`：本机（macOS）常驻定时器，不需要豆包客户端 / DAAS 常驻进程。
每次 tick 跑一次 `python -m fd_open_data_mcp.layers.dounan_tick --pages 1`
（`dounan_tick.tick()` 是调度器无关的单次执行体：L1 找未抓过的文章 → raw store →
L2 重建 dataset（质量门）→ L3 `query_concept` 信封）。

- 排期：`StartCalendarInterval` 每天 10:40 / 16:40 / 21:40（**本地时间**；dounan T+1 发布）
- 脚本：`fd-layers-tick.sh` → 宿主 `~/.config/finddata/bin/fd-layers-tick.sh`
  - 日志 `~/.finddata/logs/layers-tick.log`
  - 历史 `~/.finddata/metrics/layers-tick-history.jsonl`（每行 `{ts,rc,status,new_articles,version,rows,watermark,quality_ok,freshness}`）
  - 状态 `~/.finddata/layers/state/dounan-flower-price.json`
- plist：宿主 `~/Library/LaunchAgents/cloud.finddata.layers-tick.plist`

## 安装 / 重装

```bash
install -m 755 scripts/launchd/fd-layers-tick.sh ~/.config/finddata/bin/fd-layers-tick.sh
cp scripts/launchd/cloud.finddata.layers-tick.plist ~/Library/LaunchAgents/
plutil -lint ~/Library/LaunchAgents/cloud.finddata.layers-tick.plist
launchctl bootout gui/$(id -u)/cloud.finddata.layers-tick 2>/dev/null || true
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/cloud.finddata.layers-tick.plist
launchctl kickstart -k gui/$(id -u)/cloud.finddata.layers-tick   # 立即实跑一次
launchctl list | grep layers-tick
```

## 注意

- 与 `cloud.finddata.price-supply-refresh` 同构（host-only 先例：脚本在 `~/.config/finddata/bin/`，
  plist 在 `~/Library/LaunchAgents/`，本目录是逐字节副本留档）。
- 脚本里 `SRC=$HOME/finddata/fd-open-data-mcp-layers-wt`：分支 `feat/data-layers-contract`
  合入 main 后改成 `~/finddata/fd-open-data-mcp`（改完同步更新本目录副本，保持逐字节一致）。
- 首次实测（2026-12-26）：kickstart rc=0，日志 `rc=0 {"status":"success","new_articles":0,"version":"55c8d8abf6cace7e","rows":163,"watermark":"2026-12-23","quality_ok":true,"freshness":{"state":"fresh","lag_days":3,"slack_days":4}}`。
