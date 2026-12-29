#!/bin/bash
# W3.5 端到端演练（真网、真 HTTP、真 facet CLI；只写临时目录，不碰真实节点目录）：
#
#   facet work tick → kernel tool executor → POST /local/rpc → crawl_run_task
#   → intake.run_crawl_task → 抓 https://example.com/ → 交付行 + runs.jsonl + facet ledger
#
# 用法：
#   PAAS_TIDE_DIR=~/finddata/paas-tide bash scripts/e2e-facet-work-tool-executor.sh [tmp_dir] [port]
#
# 需要：
#   - paas-tide 检出里有 facet work tool executor（分支 feat/facet-work-tool-executor 起；未合并前用 worktree 路径）
#   - 本仓 editable 安装的 venv（PY 可用环境变量覆盖，默认 ~/finddata/fd-open-data-mcp/.venv/bin/python）
#   - 能直连 https://example.com/（会真发一次 GET；robots.txt 也照查）
# 依赖：facet work declare 写入的 cron 是 */5 * * * * UTC，tick 时间取 nextAt+5s，与当前时刻无关。
set -euo pipefail
export PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH
PY=${PY:-$HOME/finddata/fd-open-data-mcp/.venv/bin/python}
REPO=${REPO:-$(cd "$(dirname "$0")/.." && pwd)}
PAAS_TIDE_DIR=${PAAS_TIDE_DIR:-$HOME/finddata/paas-tide}
TMP=${1:-/tmp/fd-e2e-w35}
PORT=${2:-8392}
TARGET_URL=${TARGET_URL:-https://example.com/}
EXTRACT_NAME=${EXTRACT_NAME:-headline}
EXTRACT_SELECTOR=${EXTRACT_SELECTOR:-p}

[ -f "$PAAS_TIDE_DIR/facet/cli/facet.js" ] || { echo "missing facet CLI under PAAS_TIDE_DIR=$PAAS_TIDE_DIR" >&2; exit 2; }
rm -rf "$TMP"; mkdir -p "$TMP"
export FD_OPEN_DATA_MCP_DATABASE_URL="sqlite:///$TMP/e2e.db"
export FD_INTAKE_OWNER_IDS="internal:e2e-team"
export FD_LOCAL_NODE_ROOT="$TMP/node"
export FD_TEAM_STORE_DIR="$TMP/team"
export FD_MCP_B_TIER_ENABLED="all"
export MCP_BEARER_TOKEN="e2e-token"
export SERVE_PANEL=0
export FD_OPEN_DATA_FACE=local   # /local/rpc needs crawl_run_task, which lives only on the local face

cd "$REPO"
$PY - "$TARGET_URL" "$EXTRACT_NAME" "$EXTRACT_SELECTOR" > "$TMP/bootstrap.json" <<'EOF'
import json, sys
from fd_open_data_mcp.db import get_database
db = get_database()
from fd_open_data_mcp.models import Base
Base.metadata.create_all(db.engine)
s = db.get_session()
from fd_open_data_mcp.intake import submit_crawl_task
url, name, selector = sys.argv[1], sys.argv[2], sys.argv[3]
snap = submit_crawl_task(s, owner_kind="internal", owner_id="e2e-team",
    target_spec={"url_template": url},
    extraction_spec=[{"name": name, "selector": selector}],
    cadence="*/5 * * * *", label="e2e-" + name)
s.commit()
from fd_open_data_mcp.localnode.workcard import crawl_task_card
print(json.dumps({"task_id": snap["id"], "card": crawl_task_card(snap)}, ensure_ascii=False))
EOF
$PY -c "import json;d=json.load(open('$TMP/bootstrap.json'));open('$TMP/card.json','w').write(json.dumps(d['card'],ensure_ascii=False))"
TASK_ID=$($PY -c "import json;print(json.load(open('$TMP/bootstrap.json'))['task_id'])")
echo "task_id=$TASK_ID"

nohup $PY -c "from fd_open_data_mcp.server import main; main('http','127.0.0.1',$PORT)" > "$TMP/server.log" 2>&1 &
SRV=$!; echo $SRV > "$TMP/server.pid"
trap 'kill $SRV 2>/dev/null || true' EXIT
code=""
for i in $(seq 1 60); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:$PORT/metrics" || true)
  [ "$code" = "200" ] && break; sleep 0.5
done
echo "server /metrics -> $code"
[ "$code" = "200" ] || { echo "server did not come up"; tail -20 "$TMP/server.log"; exit 1; }

cd "$PAAS_TIDE_DIR"
declare_out=$(node facet/cli/facet.js work declare --root "$TMP/facetroot" --space local --holder e2e-node \
  --card "$(cat "$TMP/card.json")" --now "$(date -u +%Y-%m-%dT%H:%M:%SZ)" 2>/dev/null | tail -1)
echo "$declare_out" | $PY -c "import json,sys;t=json.load(sys.stdin)['task'];print('declared:',t['id'],'state',t['state'],'nextAt',t['nextAt'],'cron',t['cadence']['expr'],t['cadence']['tz'])"
TICK_AT=$($PY -c "import json,sys,datetime;t=json.loads(sys.argv[1])['task'];n=datetime.datetime.fromisoformat(t['nextAt'].replace('Z','+00:00'))+datetime.timedelta(seconds=5);print(n.strftime('%Y-%m-%dT%H:%M:%SZ'))" "$declare_out")
echo "ticking at $TICK_AT (5s after nextAt)"

export FACET_WORK_TOOL_ENDPOINT="http://127.0.0.1:$PORT/local/rpc"
export FACET_WORK_TOOL_CAPABILITIES="crawl-run"
export FACET_WORK_TOOL_TOKEN="e2e-token"
tick_out=$(node facet/cli/facet.js work tick --root "$TMP/facetroot" --space local --holder e2e-node --once --now "$TICK_AT" 2>/dev/null | tail -1)
echo "$tick_out" | $PY -c "import json,sys;d=json.load(sys.stdin);t=d.get('payload',d);print('tick ok:',t.get('ok'),'| triggers:',len(t.get('triggers',[])),'| settled:',[(s['taskId'],s['state'],s['verdict'],s['executor']) for s in t.get('settled',[])])"

echo "--- ledger ($TMP/node/runs.jsonl)"; cat "$TMP/node/runs.jsonl"
echo "--- delivered team file"; cat "$TMP/team/e2e-team/task-$TASK_ID.jsonl"
echo "--- DB"
$PY - "$TMP/e2e.db" <<'EOF'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1]); con.row_factory = sqlite3.Row
print("crawl_tasks:", [dict(r) for r in con.execute("select id,status,outcome,label from crawl_tasks")])
print("crawl_result_rows:", [dict(r) for r in con.execute("select task_id,seq,data from crawl_result_rows")])
EOF
echo "--- facet ledger"
node facet/cli/facet.js work ledger --root "$TMP/facetroot" --space local --task "fd-crawl-task-$TASK_ID" 2>/dev/null | tail -1 | $PY -c "import json,sys;d=json.load(sys.stdin);print('ledger rows:',d.get('count'),'| entry:',{k:d['ledger'][0].get(k) for k in ('executor','outcome','task','windowStart')} if d.get('ledger') else None)"