#!/bin/bash
# 数据分层回路定时 tick（cloud.finddata.layers-tick）
#   一次 tick：L1 抓新文章 → raw store → L2 重建 dataset（质量门）→ L3 query 信封
#   调度：launchd 每天 10:40 / 16:40 / 21:40（本地时间）；dounan 该源 T+1 发布
#   退出码：dounan_tick 的退出码（0=success；1=部分失败/失败，见日志）
set -uo pipefail
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
LOG="$HOME/.finddata/logs/layers-tick.log"
HIST="$HOME/.finddata/metrics/layers-tick-history.jsonl"
# 注意：分支 feat/data-layers-contract 尚未合入 main，先从隔离 worktree 跑；
# 合入 main 后把 SRC 换成 ~/finddata/fd-open-data-mcp。
SRC="$HOME/finddata/fd-open-data-mcp-layers-wt"
PY="$HOME/finddata/fd-open-data-mcp/.venv/bin/python"
mkdir -p "$(dirname "$LOG")" "$(dirname "$HIST")"
log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$LOG"; }

cd "$SRC" || exit 2
out="$(PYTHONPATH="$SRC" "$PY" -m fd_open_data_mcp.layers.dounan_tick --pages 1 2>>"$LOG")"
rc=$?
brief="$(printf '%s' "$out" | "$PY" -c 'import sys,json
try:
    d=json.load(sys.stdin)
except Exception:
    print("{}"); raise SystemExit
print(json.dumps({"status":d.get("status"),"new_articles":d.get("L1",{}).get("new_article_captures"),"version":d.get("L2",{}).get("version"),"rows":d.get("L2",{}).get("rows_count"),"watermark":d.get("L2",{}).get("watermark"),"quality_ok":d.get("L2",{}).get("quality_ok"),"freshness":d.get("L3",{}).get("freshness")},ensure_ascii=False))' 2>/dev/null || echo '{}')"
ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
printf '%s rc=%s %s\n' "$ts" "$rc" "$brief" >> "$LOG"
printf '%s\n' "$("$PY" -c 'import json,sys
b=json.loads(sys.argv[1] or "{}")
print(json.dumps({"ts":sys.argv[2],"rc":int(sys.argv[3]),**b},ensure_ascii=False))' "$brief" "$ts" "$rc" 2>/dev/null || echo '{}')" >> "$HIST"
exit $rc