# W4 — 记忆、指标/事件与网关面

ai-native-substrate 最后一波（W4）。前三波见 `docs/data-layers-contract.md`（分层契约）、
`docs/bench-verdict.md`（知验台裁决）、`docs/local-node.md` + `docs/self-serve-crawler.md`（本地节点与自助采集）。

## 1. 口径约定：一次记下，下次取数生效（`conventions.py`）

- **本地真源**：`~/.finddata/layers/conventions.jsonl`（append-only；同 concept 取最后一条；
  `FD_CONVENTIONS_LEDGER` 覆盖路径；`FD_LAYERS_ROOT` 改根目录）。每条：`{id, concept, kind, note,
  params, source_ref, recorded_by, recorded_at}`。
- **工具**：`convention_record(concept, note="", kind="note", params=None, source_ref=None, recorded_by=None)`
  （layers 组，internal，scope `data:admin`；注解 `WRITE_IDEMPOTENT`）。返回 `{record, conventions}`；
  同 concept 最新一条完全相同 → 不追加、返回原记录且 `unchanged=true`。
- **kind 三态**：

  | kind | params | 生效方式 | 不生效的 reason |
  |---|---|---|---|
  | `prefer_dataset` | `{"dataset_id": "..."}` | 在已 review 的绑定里选 dataset_id 匹配的那个 | `dataset_not_bound` |
  | `round` | `{"digits": 0..8}` | rows 里数值 `value` 四舍五入（None/非数值不动） | `null`（无） |
  | `note` | `{}` | 只随信封回显（advisory） | `advisory` |

- **生效面**：`dataset_query` 调 `query_concept(..., conventions=ConventionStore())`，信封新增
  `conventions: [{id, kind, note, applied, reason, recorded_at, source_ref}]`；未记约定时是 `[]`。
  没绑定时仍然用默认绑定返回数据，只是 `applied=false` + `reason` —— 约定不拦取数。
- **镜像到永忆**：配置了 `FD_MEMORY_URL` + `FD_MEMORY_TOKEN` 时，记录会顺手写一页永忆
  `口径约定 <concept>`（`memory_client.MemoryClient.write_page`）；返回里 `memory: {ok, reason?}`。
  未配置（`memory_not_configured`）或失败（`memory_error: ...`）不影响本地记录 —— degrade open。

### 环境变量

| 变量 | 含义 | 默认 |
|---|---|---|
| `FD_MEMORY_URL` | 永忆 HTTP 根（例 `http://127.0.0.1:8787`） | 未设 → 不镜像 |
| `FD_MEMORY_TOKEN` | Bearer 令牌（person 令牌即可） | 未设 → 不镜像 |
| `FD_MEMORY_PROJECT` | 永忆命名空间 | `fd-open-data` |
| `FD_MEMORY_TIMEOUT_MS` | 出站死线（毫秒） | `5000` |
| `FD_CONVENTIONS_LEDGER` | 约定账本路径 | `~/.finddata/layers/conventions.jsonl` |
| `FD_EVENT_LEDGER` | 事件账本路径 | `~/.finddata/layers/events.jsonl` |

`MemoryClient.digest(query, k=5, budget=1200)` 是读侧（`GET {url}/digest`），给后续「取数前先问记忆」留好契约；
目前还没有任何工具自动调它（`conventions.get` 走本地账本）。

## 2. 指标（`metrics.py` + `GET /metrics`）

进程内无依赖 registry，Prometheus 文本：

```
# TYPE fd_open_data_mcp_tool_calls_total counter
fd_open_data_mcp_tool_calls_total{outcome="ok",tool="dataset_query"} 3
# TYPE fd_open_data_mcp_tool_duration_seconds summary
fd_open_data_mcp_tool_duration_seconds_sum{tool="dataset_query"} 0.0123
fd_open_data_mcp_tool_duration_seconds_count{tool="dataset_query"} 3
```

- 挂点：`AuthzMiddleware.on_call_tool`（`authz.py`）—— `ok` / `error` 记耗时，`denied` 不记耗时。
  labels 在文本里按字典序（`outcome` 在 `tool` 前）。
- `GET /metrics`：`server.py` 里 `register_metrics_route(mcp)` 挂 `custom_route`，并已进
  `EXEMPT_PATHS`（同 `/.well-known/line-manifest.json`）—— **配 `MCP_BEARER_TOKEN` 也免鉴权**；
  只有聚合计数（工具名 + outcome + 耗时），没入参、没数据内容。
- 进程内累计，重启归零；要长期曲线靠 scrape 侧或事件账本。
- `metrics.snapshot()` 给测试/看板用（series 键是 `"k=v&k2=v2"` 字符串）。

## 3. 事件账本（`<layers_root>/events.jsonl`）

`emit_event(event_type, **fields)` 追一行 JSON（带 `ts`），写不进去不抛。

| event_type | 发出点 | 字段 |
|---|---|---|
| `crawl.run` | `localnode/runner.py::run_task_local` 每次本地执行收尾 | `task_id, status, outcome, reason, owner_kind, owner_id, duration_ms` |
| `bench.verdict` | `bench/verdict.py::record_verdict` 每次判定落账 | `dataset_id, version, outcome, ruler_key, reported` |

`metrics.read_events(limit=100)` 读回最近 N 条（事件账本路径同 `FD_EVENT_LEDGER`）。

## 4. 网关面 + pack skill（W4 的其他系统面）

单一真源 `fd_open_data_mcp/tool-surface.consumer.json`（consumer 面 **8** 个工具：统一六读 +
`crawl_request` / `crawl_request_status`；`crawl_run_task` 只在 local 面）；`scripts/gen_gateway_face.py` 从它生成：

- `faces/open-data.yaml` —— 旧 `fd-mcp-registry` 词表的 face 清单草稿（`face: open-data`、
  `audience: line-customer`、`exposure: internal`、`required_scopes: [mcp-open-data-execute]`、8 条
  `{backend: /fd-open-data-mcp, tool_name, alias}`），`tests/test_gateway_face.py` 用它守「consumer 面 ↔
  face 清单」不漂移。**`fd-mcp-registry` 已被 `fd-mcp-gateway` 取代：生产启用走 fd-mcp-gateway，不再靠
  这个文件**（`is_enabled: false` 的历史字段不再有意义）。
- `skills/fd-open-data/SKILL.md` —— 智能体面 skill 文本：工具选择表 + 6 条易踩坑规则（UTC 排期只给人话、
  先 probe 再 request、执行在本地节点、口径约定下次取数生效、`trust.verdict` 语义、owner 作用域）。

### 4.1 生产实况（2026-12-26 已上线，fd-prod / cheap 集群）

- **网关**：`fd-mcp-gateway`（Node + PG，`svc/fd-mcp-gateway:7391`，NodePort 31930）里：server
  `fd-open-data-mcp`（`http://<fd-open-data-mcp-nodeport>/mcp`，`headers.Authorization = Bearer <MCP_BEARER_TOKEN>`，
  token 在 k8s Secret `fd-prod/fd-mcp-env`）；**bundle `open-data`**（工具白名单 = consumer 面 8 个工具）；
  skill `fd-open-data`（`POST /api/skills` 入库）。调用路径 `/mcp/bundle/open-data`（Logto M2M token，
  scope 含 `gateway:call`）。2026-12-26 源发现收敛后又注册 **bundle `source-discovery`**（8 个
  `source_*` ops 工具白名单）与 **skill `fd-source-discovery`**，调用路径
  `/mcp/bundle/source-discovery`；`/health` 实测 servers 38 / skills 112 / bundles 11。
- **服务侧鉴权（W1 fail-closed）**：`GrantAuthMiddleware` 在未配 `MCP_BEARER_TOKEN` 且未配
  `FD_OPEN_DATA_GRANT_JWKS_URL` 时，非回环来源一律 401 `auth_not_configured`；网关不透传调用方的
  Authorization（只带 `server.headers`），所以后端靠静态 bearer（共享 bearer = service principal，全 scope）。
  `/metrics` 与 `/.well-known/line-manifest.json` 在 `EXEMPT_PATHS` 免鉴权。
- **镜像与部署**：`ccr.ccs.tencentyun.com/finddata/fd-open-data-mcp:sha-51372ac`（= main merge PR #7，
  digest `sha256:b064f989…`；GitHub `image` workflow 按设计只推 hkccr 并铸 sha tag（无 ccr 凭据需求），
  ccr 由 cheap9 的 tcr-relay 自动回灌——实测 16:21 自动同步 `sha-51372ac`；大镜像上行偶发超时重试，
  急用可本机 `~/.config/finddata/bin/tcr-sync.sh <image:tag>` 即时回灌）。真源是 `fd-infra-deploy` gitee/main
  `all-services/prod/fd-open-data-mcp.yaml`（ArgoCD app `all-services-prod`，selfHeal，别再直接 kubectl
  apply——会被 Argo 回滚）；该清单 `envFrom` 已加 `secretRef: fd-open-data-bench`。
- **实测（2026-12-26，历史）**：直连 pod：无 Authorization → 401；带 bearer → `tools/list` 114（全量，
  含 source-discovery 8 个 admin 工具）且 `/metrics` 200（无鉴权 Prometheus 文本）。走网关
  `/mcp/bundle/open-data`：`tools/list` = **50**（含
  `fd-open-data-mcp__crawl_run_task`、`fd-open-data-mcp__source_probe` 等），`tools/call
  fd-open-data-mcp__data_stats` 返回真实数据（`total_concepts=31, total_stored_rows=68795`）；
  `/mcp/bundle/source-discovery`：`tools/list` = **8**（`source_discovery_list` /
  `source_manifest_decide` 等，M2M 实测返回真实数据）。
  > 历史记录：以上 114/50 是 2026-12-26 全量注册再裁剪架构下的数字。2026-12-29 起改为
  > face-scoped 注册：consumer 8 / public 6 / local 1（manifest 9），管理/控制面实现
  > 不再注册为 MCP 工具，无隐藏 legacy 层。旧镜像出片后默认 `tools/list` 已收敛为 **8**，
  > 网关 open-data bundle 也为 **8**。
  > 2026-12-30 生产实证：`fd-prod/fd-open-data-mcp` 已滚到 `sha-ecd2d17`；直连 pod
  > `tools/list` = 8（consumer）；网关 `/mcp/bundle/open-data` = 8；`source-discovery`
  > bundle 已停用；源发现 8 个控制 handler 改由 `python -m fd_open_data_mcp.source_discovery`
  > 控制 CLI / 控制台控制 API 调用（非 MCP）。
- 两层 scope 分工不变：网关看网关侧 token/权限；服务内 `GrantAuthMiddleware` + `AuthzMiddleware`
  对每次调用按 `tool-scopes.json` 判 `data:read` / `data:crawl:request` 并记账。

## 5. 复跑

```bash
~/finddata/fd-open-data-mcp/.venv/bin/python -m pytest \
  tests/test_w4_memory_metrics.py tests/test_gateway_face.py tests/test_authz.py \
  tests/test_data_layers.py tests/test_bench_verdict.py tests/test_tool_annotations.py \
  tests/test_public_face.py tests/test_tool_scopes.py tests/test_localnode.py \
  tests/test_source_tools.py tests/test_intake.py tests/test_local_rpc.py -q -p no:cacheprovider      # 168 passed

~/finddata/fd-open-data-mcp/.venv/bin/python scripts/gen_gateway_face.py --check
~/finddata/fd-open-data-mcp/.venv/bin/python scripts/selfcheck_surface.py
```

真实 `/metrics` 冒烟（带 `MCP_BEARER_TOKEN` 且客户端非回环）：`/metrics` 200、`text/plain; version=0.0.4`。

## 6. 仍未做（外部依赖，不假报）

- **`/metrics` 多进程聚合**：只进程内计数，重启归零；长期曲线靠 Prometheus scrape 或 `events.jsonl` 账本。
- **知验台上报**：已接通（见 `docs/bench-verdict.md` §4.1：域 `fd-observatory` id 8、rubric 93/94、
  consumer 16、verdict `run_id=31`），旧「422」描述仅作历史。
- **facet work tool executor**：已接（见 `docs/local-node.md`：paas-tide gitee/main `a92df02905`）。
- **公网入口**：`https://mcp.finddatatech.cloud` 由 cheap-1 Caddy → `edge/routes/mcp-gateway.caddy` →
  `fd-prod/fd-mcp-gateway`（NodePort 31930）。2026-12-26 修掉 edge 只收 `/mcp/*` 漏精确 `/health`、`/mcp`
  而落进旧 18080 兜底导致的 502（`fd-infra-deploy` `5f7b3896`）。实测：`/health` 200、`/healthz` 200、
  `POST /mcp` 与 `/mcp/bundle/open-data` 401、`/fd-open-data-mcp/.well-known/line-manifest.json` 200；
  `wire`/`lex` 的 `/mcp` 也同步从 502 恢复 401。
