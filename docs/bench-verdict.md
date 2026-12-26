# bench verdict：数据线的信任层（ruler → verdict → 账本 → trust）

> ai-native-substrate W2。对应知验台（bench）的三件东西：**尺子**（ruler）、**判定**
> （verdict）、**distribution domain 的 machine 写面**。
> 代码：`fd_open_data_mcp/bench/`（`rulers.yaml` / `verdict.py` / `client.py`）。

## 1. 三段，互不耦合

| 段 | 在哪 | 输入 → 输出 |
|---|---|---|
| 尺子 ruler | `fd_open_data_mcp/bench/rulers.yaml` | 一组可执行判据 `criteria[{id,title,check}]` |
| 判定 verdict | `bench/verdict.py::evaluate_dataset` | `layers.health.health_one` 的健康行 × ruler → verdict（纯函数） |
| 落地 | `VerdictLedger`（本地 JSONL）+ `BenchMachineClient`（知验台 machine 面） | verdict → `<layers_root>/verdicts.jsonl`；配了 env 再 `POST /api/v1/distribution/{domain}/verdicts` |

不变量（与 bench 的纪律同形）：

- **digest 同配方**：`ruler_digest = sha256(canonical_json({"name": key, "criteria":[{id,title,guidance}]}))`
  （`sort_keys=True, separators=(",",":"), ensure_ascii=False`），与
  `law-bench/src/bench/verdicts.py::rubric_ruler` / `fd_ontology_kernel.manifest.digest_of` 一致；
  `guidance = canonical_json(check)`，所以改判据（含参数）→ digest 变 → 旧判定不再可比。
- **闭集**：`gate = "all-pass"`（bench 闭集 `no-worse|regression|all-pass|calibrated`）；
  `outcome ∈ pass | fail | inconclusive`。有判据 `false` → `fail`；无 `false` 有 `null` →
  `inconclusive`；全 `true` → `pass`。**未知 `check.kind` 一律 `null`（fail-closed，不瞎通过）**。
- **只追加**：本地账本 JSONL 只 append；改标准 = 新 digest + 新 verdict，不重写旧账。
- **没判定不假装可信**：`QueryEnvelope.trust.verdict` 可以是 `unverified`（没判定）或
  `stale`（最近判定针对的是旧版本）。

## 2. 尺子（`bench/rulers.yaml`）

| key | 判据（`check.kind`） |
|---|---|
| `dataset.default` | `state_ok`（state=="ok"）· `quality_ok` · `freshness_fresh`（`freshness.state=="fresh"`）· `rows_min(min=1)` · `lineage_min(min=1)` |
| `dataset.strict` | extends `dataset.default` + `coverage_has_floor`（`coverage.min` 非空）· `failed_checks_max(max=0)` |

已实现的 `check.kind`（`bench/verdict.py::_CHECKS`）：`state_ok`、`quality_ok`、
`freshness_fresh`、`rows_min`、`lineage_min`、`failed_checks_max`、`coverage_has_floor`、
`versions_min`。ruler 选择：`FD_BENCH_RULER` env 或 `get_ruler(key)`，默认 `dataset.default`。

## 3. verdict 形状（`fd-data-verdict/v1`）

```json
{
  "schema": "fd-data-verdict/v1",
  "subject_kind": "dataset",
  "subject_key": "dounan-flower-price.quotes",
  "subject_version": "55c8d8abf6cace7e",
  "ruler_kind": "rubric",
  "ruler_key": "dataset.default",
  "ruler_digest": "eeb326b2…8cb1",
  "gate": "all-pass",
  "outcome": "pass",
  "as_of": "2026-12-25T22:10:52Z",
  "evidence": {
    "criteria": [{"id": "state_ok", "title": "…", "ok": true, "detail": "state=ok"}],
    "snapshot": {"state": "ok", "version": "…", "rows_count": 163, "freshness": {"…": "…"}, "quality": {"…": "…"}}
  }
}
```

## 4. 落地与上报

本地账本：`<layers_root>/verdicts.jsonl`（`FD_LAYERS_ROOT` 定 root，`FD_VERDICT_LEDGER` 可直接覆盖路径）。

知验台 machine 面（生产方：`law-bench/src/web/routes/distribution.py::record_verdict`，写路由
`POST /api/v1/distribution/{domain_key}/verdicts`）需要三个 env 才启用，缺一 = 未配置（本地账本照落）：

| env | 含义 |
|---|---|
| `FD_BENCH_URL` | 知验台根地址（如 `http://bench.internal`） |
| `FD_BENCH_DOMAIN` | 数据线在知验台登记的 distribution domain key |
| `FD_BENCH_CONSUMER_TOKEN` | 该域的 fleet consumer token（只进 `X-Consumer-Token` header，不进日志） |
| `FD_BENCH_RULING_DOMAIN_PATH` | 判定依据标准的层级路径（缺省 = `FD_BENCH_DOMAIN`） |

上报请求体（身份来自凭据，**不传 `source`**）：

```json
{"subject_kind":"dataset","subject_key":"…","subject_version":"…","ruler_kind":"rubric",
 "ruler_key":"dataset.default","ruler_digest":"…","ruling_domain_path":"…",
 "gate":"all-pass","outcome":"pass"}
```

生产方会校验（详见 `law-bench/src/web/routes/distribution.py::record_verdict`）：身份门（source 不得替别人
说话——我们不传）、**尺子门**（`ruler_digest` 必须是该域 `GET …/rulers` 里可见的 ruler digest，否则
422）、append-only。所以首次接通前需要先在知验台侧把数据域与对应 ruler 登记好；在此之前上报会得到
`{"reported": false, "status": 422, ...}`，**本地 verdict 与 `trust` 照常生效**（不丢账、不阻塞取数）。

## 4.1 知验台登记实况（2026-12-26：已接通，verdict 真落账）

原先「`/api/v1/distribution/{domain}/verdicts` 422」的两道原因（域没登记 / 尺子门：`ruler_digest` 不在该域
可见 rubric 里）已在 zhiyantai 侧落好：

| 项 | 值 |
|---|---|
| distribution domain | `fd-observatory`（域 id 8，path `fd-observatory`，原「fd-open-data 观测」域） |
| rubrics（域内 own） | `dataset.default`（rubric id 93，digest `eeb326b2…e8cb1`）、`dataset.strict`（rubric id 94，digest `83dd8e6e…c5b8`）—— 判据 id/title/guidance 逐条照 `bench/rulers.yaml` 落库，digest 与本地 `Ruler.digest` 逐位相同（bench `rubric_ruler` 实算比对） |
| fleet consumer | `fd-open-data-mcp`（consumer id 16，`kind=fleet`，`fleet_ref=fleet_1798245153082_982641`，`domains=[fd-observatory]`，`created_by=ops:fd-open-data`） |
| 凭据存放 | 本机 `~/.config/finddata/fd-open-data-bench.env`（chmod 600，四个 `FD_BENCH_*`）；集群副本 `fd-prod/fd-open-data-bench` Secret（同四 key；**2026-12-26 起 fd-prod Deployment 已滚到 sha-51372ac 并通过 envFrom 引用它**；本机离线脚本仍用 `~/.config/finddata/fd-open-data-bench.env`） |
| 端到端实证 | `emit_dataset_verdicts(root=~/.finddata/layers)`（先 source 上面 env）→ `reported: true, status 200, run_id 31`；`GET /api/v1/distribution/fd-observatory/verdicts` 回读到 `subject_kind=dataset, subject_key=dounan-flower-price.quotes, ruler_key=dataset.default, gate=all-pass, outcome=pass, ruling_domain_path=fd-observatory` |

复跑（本地判定 + 上报 + 回读）：

```bash
set -a; . ~/.config/finddata/fd-open-data-bench.env; set +a
python -c "import os; from fd_open_data_mcp.bench.verdict import emit_dataset_verdicts; \
  print(emit_dataset_verdicts(root=os.path.expanduser('~/.finddata/layers'))['emitted'][0]['delivery'])"
curl -s -H "X-Consumer-Token: $FD_BENCH_CONSUMER_TOKEN" \
  "https://zhiyantai.finddatatech.cloud/api/v1/distribution/fd-observatory/verdicts?limit=3"
```

重建 rubric / 换凭据（在 cheap 集群 zhiyantai 命名空间里做，不需要人工 UI）：

- rubric：`src.bench.domain_rubrics.create_for_domain(conn, domain_id=8, name=<ruler key>, context="dataset",
  criteria=[{name, description, guidance}...], source="platform-seed")`，criteria 取 `bench/rulers.yaml` 的
  `id / title / canonical_json(check)`；建完用 `src.bench.verdicts.rubric_ruler(name, db_path=conn)["digest"]`
  与本地 `Ruler.digest` 比对必须一致。
- 消费者：`src.bench.distribution.register_consumer(conn, name="fd-open-data-mcp", domains=["fd-observatory"],
  token_hash=sha256(明文), created_by="ops:fd-open-data", kind="fleet", fleet_ref=<fleet_xxx>)`；明文只留本机 env / k8s Secret。

## 5. 接到哪

- `QueryEnvelope.trust`（`layers/query.py`）：`dataset_query` 返回的信封带
  `trust{verdict, outcome, evaluated_version, ruler_key, ruler_digest, gate, as_of, criteria{passed,failed,inconclusive,total}}`。
  `verdict ∈ pass|fail|inconclusive|stale|unverified`。
- `dataset_health`（`layer_tools.py`）：每个 dataset 多一个
  `verdict{outcome, matches_current_version, evaluated_version, ruler_key, ruler_digest, gate, as_of, criteria} | null`。
- `dounan_tick`（`layers/dounan_tick.py`）：每轮 tick 在 L2 建版本之后自动
  `health → evaluate → 账本（/ 上报）`，summary 的 `L3.trust` 与 `verdict` 带结果，state 记
  `verdict_outcome` / `verdict_ruler`。
- `layers/health.py`：健康快照搬到 layers 层（`health_one` / `dataset_ids` / `HEALTH_SCHEMA`），
  MCP 工具与 bench 判定读同一份事实，且离线 tick 不用 import fastmcp。

## 6. 跑 / 验

```bash
# 生成判定（本地账本；配了知验台 env 会再上报）
python -m fd_open_data_mcp.bench.verdict --no-report
python -m fd_open_data_mcp.bench.verdict --dataset dounan-flower-price.quotes --ruler dataset.strict

# 测试
pytest tests/test_bench_verdict.py tests/test_data_layers.py -q
```

实测（2026-12-26，本机 `~/.finddata/layers`）：`dataset.default` digest
`eeb326b24cd6dbce…`；`dounan-flower-price.quotes` version `55c8d8abf6cace7e` 判定 `pass`
（5/5 判据），`query_concept("price.avg")["trust"]["verdict"] == "pass"`。