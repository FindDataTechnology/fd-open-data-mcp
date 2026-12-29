# fd-open-data-mcp · 柏讯 Wire 开放数据本体 MCP

> **柏讯 Wire 产品线** · [寻数科技 FindData](https://www.finddatatech.cloud) 的开放数据供给线——开放数据本体与语义供给的开源核心。

[English](README.md) | **简体中文**

一个**开放数据本体 MCP（open-data ontology MCP）**：在多数据源的金融/经济数据之上构建语义概念层。你用**概念 + 实体**来请求数据（例如"某只股票的 price.close"、"某国的 GDP"）；服务将概念解析为各数据源中的物理列，按质量与可达性对候选数据源排序，从最佳数据源抓取（带故障转移），按概念缓存，并按每个概念的频率刷新。

它以**只读**方式消费 finddata 的 `fd-*` 数据源注册表与 `fd-entities-indicators`，并在其上添加统一语义层。

## 为什么选择 fd-open-data-mcp

- **按概念 + 实体取数，而不是记源列名。** 一个概念（GDP、price.close……）通过 `concept_bindings` 绑定到多个数据源中的物理列，调用方不必了解每个提供方的表、列或原生指标编码。
- **排序选源 + 故障转移。** `source_rankings` 按质量、可达性与新鲜度适配度给每个「源 × 概念」打分；`read()` 向排序靠前的候选源分发，上游失败时故障转移到下一个候选——包括库内按真实数据源逐一转移（例如 akshare 背后的东方财富 → 腾讯财经 → 新浪财经）。
- **读穿透缓存 + 定时刷新。** 观测值存入 `semantic_observations`，以（概念、实体、日期）为键并记录 `source_used`；`schedules` / `executions` 与爬取协调器按每个概念的频率保持序列新鲜。
- **跨源实体身份。** `entity_source_identifiers` 把一个实体（股票、国家……）映射到各源的原生标识符，使同一实体在不同提供方下都能正确解析。
- **面向 Agent 的小而诚实的 MCP 工具面。** 默认 `consumer` 面只暴露 8 个工具：六个统一读工具（`capabilities` / `discover` / `list` / `get` / `read` / `coverage`）加内置云采集申请（`crawl_request` / `crawl_request_status`）。管理与控制面实现是内部 Python API，不是 MCP 工具。
- **可插拔的数据源。** 提供方通过 `fd-*` 包、setuptools entry point（`register-discovered`）或内置种子注册。`fd-open-data-mcp list-sources` 从真实集成点（runner / direct / adapter / provider）推导每个数据源的状态，而不是自报口径。

## 架构与工作原理

```
被消费（只读）                            由 fd-open-data-mcp 添加
 fd-* 数据源注册表                         concept_bindings           (列 -> 概念)
 (akshare / yfinance / world /            entity_source_identifiers  (每源实体 id)
  cn-report / cn-gov / edgar / wbgapi     source_rankings            (质量 × 可达 × 新鲜度)
  + entry-point 包)                        semantic_observations      (读穿透缓存)
 fd-entities-indicators                    fetch_log / schedules / executions / crawl_policies
   indicator_defs（概念词表）               entities / entity_relationships（图）
        │
   装配 CLI：import-catalog, consume-concepts, propose-bindings,
             seed-entities, generate-schedules, register-discovered
        │
   运行时：read() -> 缓存命中? : 分发（排序 + 故障转移）-> 缓存 -> fetch_log
   消费者 MCP：统一六读工具（capabilities/discover/list/get/read/coverage）
               + 内置云采集申请（crawl_request/crawl_request_status）
```

**装配流水线**（CLI，幂等——可重复运行）：

- `migrate` 建本体表。
- `import-catalog` 扫描各提供方注册表，写入 `sources` / `functions` / `columns`；传单个提供方名（`import-catalog akshare`）可只导入一个源。
- `consume-concepts` 从 `indicator_defs` 词表载入概念族与概念。
- `propose-bindings` 提议「列 → 概念」绑定，附带 `confidence` + `provenance`；低于阈值的绑定不参与分发。
- `seed-entities` 播种每源实体标识符（akshare/yfinance 对应股票代码，World Bank 对应 ISO 国家码等）。
- `generate-schedules` 按概念频率生成刷新计划。
- `register-discovered` 扫描 entry point，注册已安装的数据源包（如 `fd-cn-report`、`fd-polygon`）。

**读取路径：** `read()` 先查读穿透缓存；未命中或区间过期时，向排序后的候选源分发并故障转移，把观测写入 `semantic_observations`，结果记入 `fetch_log`。

### MCP 工具面（默认 face：`consumer`，8 个工具）

**consumer 面 `tools/list` = 8 个工具**。注册按 face 隔离：`FaceScopedFastMCP` 在装饰阶段只把当前 face 声明的工具交给 FastMCP——consumer 声明 8 个、public 6 个、local 1 个（并集 9 个 = `tool-surface.json` 里的 live manifest）。未设置 `FD_OPEN_DATA_FACE` 时默认就是 `consumer`。

| 工具 | scope | 作用 |
|------|-------|------|
| `capabilities` | `data:read` | 支持哪些 kind、过滤字段、identity 键与工具清单（先调它） |
| `discover` | `data:read` | 概念/实体模糊自然语言检索（只调一次） |
| `list` | `data:read` | 浏览概念、实体、垂类记录（酒店/餐饮/花卉）及各读模型 |
| `get` | `data:read` | 按 identity 取单条（概念 id/code、实体类型+代码等） |
| `read` | `data:read` | 用 `kind` 读常规观测序列与垂类 KPI/时间序列 |
| `coverage` | `data:read` | 任意 kind/identity/filter 的覆盖与缺口 |
| `crawl_request` | `data:crawl:request` | 内置云采集申请：给 `target_url`（或 `source` + 字段）与可选 `cadence`，自动 probe 并创建申请，owner 默认取登录 grant；`dry_run=True` 只探不建 |
| `crawl_request_status` | `data:crawl:request` | 看自己的申请列表，或传 `task_id` 看详情并取回已交付数据（`include_result`） |

face（`FD_OPEN_DATA_FACE`）：

- `consumer`（默认）——以上 8 个工具；登录委托 grant 会自动把 `grant.sub` 作为申请 owner。
- `public`——只有六个读工具，并启用数据范围闸（仅 verified、非废弃概念）；云采集与管理工具不可见。
- `local`——只有本地节点执行钩子 `crawl_run_task`（供 `POST /local/rpc` 使用，该服务需设 `FD_OPEN_DATA_FACE=local`），不面向消费者 MCP。

旧工具名（`ai_search`、`semantic_search*`、`list_concepts`、`read_series`、`hotel_*`、`restaurant_*`、`flower_*`、`source_probe`、`source_request`、`crawl_tasks`、`data_flow_*` 等）已从所有 MCP face 退役、启动时不再注册；`tool_migrations.py` 保留旧名 → 统一名的迁移说明。底层 Python 读取函数在统一面复用处保留为内部 helper。

### 指标目录扩容与读取边界

统一的 `list` 面还会返回**统一指标注册表**（`registry_entries` 表）中已通过命名质量门（verified）的条目，来源覆盖 world_bank / gta_panel / china_city_panel / fd_open_data 镜像。

- **合并语义**：本地概念（`concepts` 表）在前，注册表条目在后（按 domain、semantic_code 排序）；semantic_code 与本地概念 code 重复的条目去重（本地行胜出）。注册表行额外携带 `native_code` 与 `source_db` 身份字段，因此用**原生码或语义码之一**即可检索。本地数据库没有该表时自动退回纯本地目录。
- **读取边界（重要）**：本服务**不提供**对上述外部源指标观测数据的读取——当前版本对注册表指标调用 `read` 不会返回其外部源数据。本节扩容只影响「指标字典」，不改变任何数据读取能力。

### 设计说明 / v1 限制

- **提议-确认制**：「列 → 概念」绑定携带 `confidence` + `provenance`；低于阈值的绑定不参与分发（进入审查队列）。一次真实抓取可将绑定提升为 `sample-confirmed`。
- **排序**按 `(源 × 概念)` 进行，从 `fetch_log` 自调（有界，一次失败不会移除某源）。
- **冲突策略**：每个 `(概念, 实体, 日期)` 一个缓存值，附带 `source_used`；跨源值从不合并。
- **LLM 提供方**用于语义富化 / 跨语言概念映射；v1 使用规则表 + `semantic_type` 提示。

## 数据源

分发器 `run_upstream()` 按源名路由到各 runner 与适配器；直连源（`cn-report`、`polygon`、`datacommons`）绕过代理池。运行 `fd-open-data-mcp list-sources` 可查看你所在安装的真实数据源清单——状态由集成点本身推导（runner、直连路径、适配器、提供方目录），图例：

- ✅ `registered`——有 runner / 直连路径 / 适配器可服务
- ⚠️ `catalog only`——只在提供方目录登记，没有取数路径
- ❌ `not wired`——仅有描述条目

本仓库中的集成点：

- **Runners**（`fd_open_data_mcp/fetch/runner.py`）：`akshare`、`yfinance`、`edgar`、`wbgapi`、`nbs-gdp`（及 `nbs` 别名）、`polygon`、`datacommons`。
- **适配器**（`fd_open_data_mcp/adapters/`，按 `(source, command)` 注册的适配器表）：`akshare`、`yfinance`、`wbgapi`、`datacommons`。
- **直连源**（`fd_open_data_mcp/fetch/instrumentation.py`）：`cn-report`、`polygon`、`datacommons`。
- **提供方目录**（`fd_open_data_mcp/catalog/providers.py`）：`akshare`、`yfinance`、`world`（CKAN + 中文 NBS 统计）、`cn-report`、`cn-gov`、`edgar`、`wbgapi`。基于路径的提供方只在 finddata 工作区存在时加载；内置种子可独立工作。
- **Entry-point 包**通过 `register-discovered` 注册（例如随本包一起安装的 `fd-polygon`、`fd-cn-report`）。

需要密钥的数据源要从环境读取凭据（切勿提交）：`EDGAR_IDENTITY`（SEC EDGAR）、`DC_API_KEY`（Google Data Commons）、`POLYGON_API_KEY`（Polygon）。免密钥源（如 wbgapi、akshare）无需配置即可使用。

## 快速开始

### 1. 一键安装（PyPI）

一条自包含的命令块，引导整个 finddata 开放数据栈（枢纽 + 数据源包 + 本体数据库）。可重复运行；遇到首个错误即停止。

```bash
# 1) 从 PyPI 安装完整栈。
#    fd-open-data-protocol 被传递引入；fd-polygon 与 fd-cn-report 经 entry-point
#    自动注册。去掉 "[data]" 可轻量安装（仅 MCP 服务器 + CLI，不含
#    akshare/yfinance SDK）。"[data]" 不含浏览器渲染栈；需要
#    scrapling/playwright 时装 "[data,browser]"。
pip install "fd-open-data-mcp[data]" fd-polygon fd-cn-report

# 2) 初始化本体数据库并接通每一层：目录 -> 概念 -> 列绑定 -> 每源实体 id
#    -> 刷新计划 -> 清单。
fd-open-data-mcp migrate \
  && fd-open-data-mcp import-catalog \
  && fd-open-data-mcp consume-concepts \
  && fd-open-data-mcp propose-bindings \
  && fd-open-data-mcp seed-entities \
  && fd-open-data-mcp generate-schedules \
  && fd-open-data-mcp register-discovered

# 3) 启动 MCP 服务器（stdio 传输，供任意 MCP 客户端使用）。
fd-open-data-mcp serve
```

实数据抓取需要环境中的数据源密钥（切勿提交）：
`POLYGON_API_KEY`、`EDGAR_IDENTITY`，以及 `fd-cn-report` 所需的 `LLM_*` / `ES_*`。
见各包的配置章节。

### 2. 零配置开发栈（Docker Compose）

一条命令拉起 PostgreSQL + Redis + 引擎（MCP 服务器与 `http://localhost:8300/panel` 的 `/panel` 控制台）。`init` 服务会自动执行 `migrate` + `import-catalog`，载入内置示例目录（World Bank `wbgapi` 免密钥，开箱即可抓取；需要本地工作区或 API 密钥的提供方会被跳过并给出原因，不会崩溃）：

```bash
docker compose -f docker-compose.dev.yaml up --build
# MCP 端点：   http://localhost:8300/mcp
# 面板：       http://localhost:8300/panel
# 停止并清空数据：  docker compose -f docker-compose.dev.yaml down -v
```

注意：本开发栈里面板以 **dark** 模式（无鉴权）启动——未设置 `PANEL_TOKEN` 或 `LOGTO_*` 前切勿公网暴露（见 [SECURITY.md](SECURITY.md)）。

### 3. 用 CLI 连接你自己的数据库

```bash
# 0. 可选：指向 PostgreSQL。默认是 SQLite：fd_open_data_mcp/metadata/daas.db。
export FD_OPEN_DATA_MCP_DATABASE_URL=<db url>

# 1. 建立本体表
fd-open-data-mcp migrate

# 2. 从已安装的提供方导入目录
#    或单个提供方：fd-open-data-mcp import-catalog akshare
fd-open-data-mcp import-catalog

# 3. 将 indicator_defs 消费为概念，并提议"列 -> 概念"绑定
fd-open-data-mcp consume-concepts
fd-open-data-mcp propose-bindings

# 4. 为实体播种每源标识符（akshare/yfinance 对应股票，worldbank 对应国家）
fd-open-data-mcp seed-entities

# 5. 按概念频率生成刷新计划
fd-open-data-mcp generate-schedules

# 6. 注册 entry-point 数据源包
fd-open-data-mcp register-discovered

# 7. 冒烟检查装配
fd-open-data-mcp list-sources
fd-open-data-mcp rank-sources --concept-id 234

# 8. 按概念 + 实体读取数据（读穿透缓存 + 排序分发 + 故障转移）
fd-open-data-mcp read --concept-id 234 --entity-type stock --entity-id 1 --date 2024-07-26
```

### 4. 启动 MCP 服务器

```bash
fd-open-data-mcp serve                                # FastMCP，stdio 传输（默认）
fd-open-data-mcp serve --transport http --port 8300   # Streamable HTTP，MCP 端点在 /mcp
```

当 HTTP 传输暴露到 localhost 之外时，请在部署时设置 `MCP_BEARER_TOKEN`——请求必须携带匹配的 bearer token（见 `fd_open_data_mcp/server.py` 与 `Dockerfile`）。面板同时挂载在 `/panel`，可用 `SERVE_PANEL=0` 关闭。

### 5. 开发安装

```bash
uv sync                  # 基础安装
uv sync --extra data     # 完整数据源支持（akshare、yfinance、edgar、world bank 等）
uv sync --extra dev      # + pytest
```

数据库路径默认为 `fd_open_data_mcp/metadata/daas.db`，可用 `FD_OPEN_DATA_MCP_DATABASE_URL` 覆盖。`FINDDATA_ROOT` 用于定位含 `fd-*` 提供方的 `finddata/` 工作区（存在时）。

**注意**：使用 SEC EDGAR 数据前，请在环境中设置 `EDGAR_IDENTITY="your_email@example.com"`。

### 环境变量密钥

| 变量 | 使用方 | 用途 |
|------|--------|------|
| `POLYGON_API_KEY` | `fd-polygon` | 美股抓取 |
| `EDGAR_IDENTITY` | edgar 适配器 | SEC EDGAR 抓取 |
| `DC_API_KEY` | datacommons | Google Data Commons |
| `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` | `fd-cn-report` | 从年报 PDF 中提取指标 |
| `ES_URL`（+ `ES_API_KEY` 或 `ES_USERNAME`/`ES_PASSWORD`） | `fd-cn-report` | ES 索引/检索 |

这些密钥**不是**安装或启动服务器的前提——只在向需要密钥的数据源发起真实抓取时才需要。请写入 `.env`（已 gitignore），切勿写入源码或提交。

## 控制面与运维

### 爬取控制中心（面板 + 协调器）

策略描述**要爬什么**：概念 × 实体范围 × 日期区间 × 频率 × 模式。`CrawlPolicy` 从面板创建，由协调器编译为 `CrawlPlan`，再由 `scraw-fd-open-data-mcp` 执行写入 `semantic_observations`。

```bash
# 启动控制面板（默认 http://0.0.0.0:8000）
FD_OPEN_DATA_MCP_DATABASE_URL=<db url> fd-open-data-mcp panel

# 运行一次协调器（到期策略 -> 启动；关闭过期运行）
python -m fd_open_data_mcp.refresh.reconciler
```

环境变量：

- `PANEL_TOKEN`——若设置，`/panel/*` 需要它（header `X-Panel-Token`、`?token=` 或 cookie）。
- `POLICY_MAX_FETCHES`（默认 `50000`）——计划大小护栏；抓取估算超过它的到期策略会被拒绝（记为失败运行），除非该策略设置了 `force`。
- `RECONCILER_LAUNCHER`——`scrapyd`（默认）或 `k8s`（`K8sJobLauncher`）。
- `SCRAPYD_URL` / `SCRAW_PLAN_DIR`（scrapyd 启动器）；`SCRAW_K8S_NAMESPACE` / `SCRAW_K8S_IMAGE` / `SCRAW_K8S_DATABASE_URL` / `SCRAW_K8S_REDIS_URL`（k8s 启动器）。
- `FD_PROXY_FORWARDER`——本地开发留空（注入层返回直连哨兵 → 直连出口）；集群抓取由独立的 `fd-proxy-service` forwarder 负责代理选择。
- `FD_PROVIDER_CREDENTIAL_KEY`——调用方绑定提供方密钥（BYOK，AES-256-GCM 静态加密）的根密钥。未设置 ⇒ BYOK 存储 fail-closed（绑定/读取直接报错），绝不回退明文或共享密钥。
- `EDGE_API_TOKEN`——`POST /edge/revoke` 的 bearer；未设置 ⇒ 管理面禁用（503）。Edge runner 使用自己的 `fwk_` 密钥（`X-FD-Edge-Key`）。

### 源发现

原 `fd-scraw-harness` 领域已收敛进引擎：发现管线把一个「网站 / 行业」线索变成一条可审批的数据源登记——

```
discovery -> candidates -> analyses -> manifests（draft -> approved | rejected）-> 落地登记
```

状态落在 `discoveries` / `candidates` / `analyses` / `manifests` 四张表。8 个内部管理函数（scope `data:admin`）负责落库、协议校验、覆盖率判定与 draft 审批；它们**不是 MCP 工具**，经 panel / CLI / 控制 API 调用。该模块是确定性的——不调 LLM、不开浏览器：联网发现与 manifest 起草归 FACET work 的 agent。`/panel/funnel` 是只读漏斗视图。详见 [docs/source-discovery.md](docs/source-discovery.md) 与 [skills/fd-source-discovery/SKILL.md](skills/fd-source-discovery/SKILL.md)。

### 提供方平面（placement / BYOK / edge）

`placement=cloud` 的提供方在本进程内运行；`placement=edge` 的提供方由客户侧 runner 运行，只通过 `POST /edge/observations` 走同一条 `write_cache` 路径交付观测（枢纽从不向上游调用它们，也不持有源凭据）。配对：`POST /edge/pair` 使用一次性 token；返回的长密钥只展示一次。一个 token（及其签发的密钥）只绑定一个提供方：为其它提供方交付会被拒绝（403）。`credential=user` 的提供方在 `run_upstream` 解析调用方密钥，未绑定时返回 `needs_key_binding`——绝不共享回退。

重新配对 edge 密钥（历史未绑定或更换提供方）——在提供方绑定之前签发的密钥 `provider_name = NULL`，每次交付都会以 `403 key_not_bound` fail-closed；为提供方签发新的一次性 token 并重新配对：

```bash
# 枢纽主机（运维）：
FD_OPEN_DATA_MCP_DATABASE_URL=<db url> \
  fd-open-data-mcp re-pair-key --provider edge-api --email ops@example.com
# -> {"token": "fwp_...", "expires_in_hours": 24, "provider": "edge-api", ...}

# edge 主机（客户），兑换 token 后新密钥以 0600 存储：
python -c 'from fd_open_data_mcp.edge.runner import pair; \
  print(pair("https://hub.example.com", "fwp_..."))'
```

验证：用新密钥投递一条观测，确认 HTTP 200 / `"accepted": true`；或运行 edge 链路探针（`python -m fd_open_data_mcp.probe.edge_chain`）。

### 代理池与断路器

抓取栈使用**代理池**轮换 IP 以避免被数据源封禁，并带 per-(source, real_source × proxy_ip) 断路器。关键文件：`fd_open_data_mcp/proxy/`（选择器、断路器、封禁规则、注入）；real_source 故障转移在 `fd_open_data_mcp/fetch/dispatch.py`。

### 标准真实数据源名

协议 `real_sources` 优先级列表声明的真实数据源名包括：

- `eastmoney`——东方财富（A 股主源，经 akshare）
- `tencent`——腾讯财经（A 股故障转移）
- `sina`——新浪财经（A 股备选）
- `yahoo_finance`——Yahoo Finance（全球市场，经 yfinance）

库（`akshare`、`yfinance`）在底层调用多个真实数据源；断路器按真实数据源而非库跟踪健康，从而支持智能故障转移。

### LLM 配置（用于 PDF 报告提取）

`fd-cn-report` 使用 LLM 从年报 PDF 中提取财务指标（见 [fd-cn-report](https://github.com/FindDataTechnology/fd-cn-report) 仓库）：

```bash
# fd-open-data-mcp/.env
LLM_BASE_URL=…/api/plan/v1     # Ark 端点
LLM_API_KEY=…                  # Ark key
LLM_MODEL=deepseek-v4-flash
```

`LLM_API_KEY` 与 `OPENAI_API_KEY`（向后兼容）都被接受；同时设置时 `LLM_API_KEY` 优先。

## 验证与证据

- **测试套件**——`tests/` 下为 pytest 套件：

  ```bash
  uv run --with pytest pytest -q
  ```

  标记为 `network` 的用例默认跳过（`tests/conftest.py`）；设置 `RUN_NETWORK_TESTS=1` 可启用。CI 在 pgvector PostgreSQL 服务下运行整套测试（`python -m pytest tests -q -m "not network"`）。

- **CI 门禁**——[.github/workflows/build-check.yml](.github/workflows/build-check.yml)
  运行：OSS 净化门（`python scripts/oss_sanitize.py .`）、构建与分发检查
  （`python -m build` + `twine check dist/*`）、工具面一致性
  （`python scripts/selfcheck_surface.py`）、模型/迁移漂移检查
  （`alembic upgrade head` + `alembic check`）、词表一致性
  （`python scripts/check_vocabulary_conformance.py`）、价格口径探针自检
  （`python scripts/price_caliber_gate.py --selfcheck`）、知识面完整性测试，以及单元测试套件。

- **README 门禁**——两份语言文件由确定性校验脚本检查：必需章节、禁用的旧名/未完成标记、相对链接与双语互链：

  ```bash
  node scripts/tide-readme-verify.mjs --files README.md,README.zh-CN.md --repo-name fd-open-data-mcp
  ```

- **包状态**——当前版本 `0.5.65`（`fd_open_data_mcp/__init__.py`，也是 PyPI 上的最新发布）。PyPI 发布由 [.github/workflows/release.yml](.github/workflows/release.yml) 在 `v*` tag 时触发；容器镜像由 [.github/workflows/image.yml](.github/workflows/image.yml) 通过共享的 `FindDataTechnology/fd-ci` 工作流构建。`Dockerfile` 在 `:8300` 上提供 Streamable HTTP 服务。

- **规范文档**——现行规范在 [openspec/specs/](openspec/specs/)（28 份能力规范），历史 change 提案在 [openspec/changes/archive/](openspec/changes/archive/)，架构决策记录在 [docs/adr/](docs/adr/)。

## 相关链接

- **官网**：https://www.finddatatech.cloud
- **GitHub**：https://github.com/FindDataTechnology/fd-open-data-mcp
- **PyPI**：https://pypi.org/project/fd-open-data-mcp/
- **相关包**：[fd-cn-report](https://github.com/FindDataTechnology/fd-cn-report)——中国财务报告数据源
- **仓库指南**：[INSTALL.md](INSTALL.md) · [CONFIG.md](CONFIG.md) · [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md)
- **文档**：[DEPLOYMENT.md](docs/DEPLOYMENT.md) · [source-discovery.md](docs/source-discovery.md) · [price-sources.md](docs/price-sources.md) · [SEMANTIC_SEARCH_GUIDE.md](docs/SEMANTIC_SEARCH_GUIDE.md) · [GRAPH_SEARCH_GUIDE.md](docs/GRAPH_SEARCH_GUIDE.md) · [local-node.md](docs/local-node.md) · [self-serve-crawler.md](docs/self-serve-crawler.md)
- **Agent 技能**：[skills/fd-open-data/SKILL.md](skills/fd-open-data/SKILL.md) · [skills/fd-source-discovery/SKILL.md](skills/fd-source-discovery/SKILL.md)
- **English README**: [README.md](README.md)

## 许可证

MIT——见 [LICENSE](LICENSE)。