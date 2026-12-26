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

`python scripts/gen_gateway_face.py` 从**单一真源** `fd_open_data_mcp/tool-surface.consumer.json`
（consumer 面实际服务的 49 个工具）生成两份提交文件；`--check` 由 `tests/test_gateway_face.py` 守漂移：

- `faces/open-data.yaml` —— 给 `fd-mcp-registry` 的 face 清单，已对齐网关词表：`face: open-data`
  （网关路径 `/virtual/open-data`）、`audience: line-customer`、`exposure: internal`、
  `brand_policy.strip_provenance: false`、`required_scopes: [mcp-open-data-execute]`（与
  `faces/quant.yaml` 的 `mcp-quant-execute` 同形，网关按调用方 key 的 scopes 校验）、
  `is_enabled: false`（先关着）、49 条 `{backend: /fd-open-data-mcp, tool_name, alias}`。
  **两层 scope 分工**：网关看粗粒度 `mcp-open-data-execute`；`data:read` / `data:crawl:request`
  仍是服务内 `GrantAuthMiddleware` 对 delegation grant 的细粒度检查（`tool-scopes.json`），不进网关清单。
  本机用 fd-mcp-registry 的 `FaceManifest` schema 实校通过（`tests/test_gateway_face.py` 的
  `test_gateway_face_manifest_passes_gateway_schema`，registry 不在本机时跳过）。
  启用前置（未做，需运维）：① 在 fd-mcp-registry 登记后端 `/fd-open-data-mcp`；② 给调用方 key 授
  `mcp-open-data-execute`；③ 把本文件拷进 `fd-mcp-registry/faces/` 并 `scripts/import_faces.py --apply`
  （写 Mongo + reload nginx），再把 `is_enabled` 改 true 重导。
- `skills/fd-open-data/SKILL.md` —— 智能体面 skill 文本：工具选择表 + 6 条易踩坑规则
  （UTC 排期只给人话、先 probe 再 request、执行在本地节点、口径约定下次取数生效、`trust.verdict`
  语义、owner 作用域）。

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

- **知验台上报 422**：law-bench 侧还没登记 data 域 distribution；本地 verdict/trust 照常工作，
  `delivery.reported=false, reason=...`。
- **facet work tool executor 接线**：`paas-tide` 的 `facet/cli/work-commands.mjs` 只注册 harness 与
  steward-duty executor，kernel 已有的 `createToolExecutor` 没接（详见 `docs/local-node.md` 缺口一节）。
- **网关启用本 face**：草案在 `faces/`，`fd-mcp-registry` 还没收录；需先对齐 scope 词表。
- **`/metrics` 多进程聚合**：只进程内计数。