# Tasks — migrate-packs-to-unified-data-mcp

> 勾选规则：仅勾有证据的条目；证据旁注 path:line / 命令+输出 / commit。证据不足保持 `[ ]`，记 BLOCKED + 缺什么 + 解除条件。BLOCKED_EXTERNAL 指阻塞在上游仓/上游上产，本分片不得替其改稿。
> 分片分工：A = 3.1 vertical skills / 3.3 paas vertical-packs 副本；B = 3.2 fleet / 3.4 paas catalog / 3.5 snapshot 核查 / 4.3 测试门禁 / 5.1 消费者说明 / 5.2 外部阻塞 / 5.3 提交准备 / 5.4 出片注记。

## 1. 映射与退役面核查

- [x] 1.1 以 `fd_open_data_mcp/tool_migrations.py` 为唯一映射真源，逐条核对 target/note/example；Paused 清单（cn-report 披露正文四件套、business-mcp 法规旧名以外的暂停工具）独立标注，不伪造等价调用
  - 证据：`/tmp/tool_migrations_design.py` 与 `origin/design/unified-data-mcp:fd_open_data_mcp/tool_migrations.py` 逐字节一致（diff MATCH）；`MIGRATIONS` / `PAUSED` 已由 4.3 映射单测 7 例覆盖。
- [x] 1.2 核验旧工具名在退役面，FD-DAAS 保留为独立服务、描述不动
  - 证据：`fd-daas-mcp` 在 `market-catalog.json` 条目未改；映射表无 daas 条目。

## 2. 批次边界与目录

- [x] 2.1 确认三处 pack 仓 active 清单与快照/生成物/归档目录边界：仅 active 源文件入迁移；历史快照、生成站点、归档包不动
  - 证据：fleet `wire-suites-snapshot/` 8 个 JSON 经判定为已上线历史快照（目录名快照、LEDGER.md「重发以本快照为准」、提交 637edfe「与生产 v6/v5/v6 对齐」、design.md 风险节「已上线 snapshot 作为历史产物不改」），无待发布条目，未回填；`docs/` 历史文档未动。

## 3. Pack 源改写

- [x] 3.1 vertical 仓 skills 按映射改写（A 分片闭环）
  - 证据：分片 A 报告 §1/§2；分支 `migrate-packs-unified-data-mcp` = legal `de1bd63` + `bbcf2436a8760ccac3abdf98b91469c8bdc16468`，基线 284d57e，无别线夹带。
- [x] 3.2 fleet 仓 active 源文件改写（B 分片闭环）
  - 证据：分支 `migrate-packs-unified-data-mcp`，提交 `1f39d081d4da7771b2475fec8ff2bb93c6cafe17`；改动 `wire/corporate-financial-detail/manifest.json`、`wire/securities-industry-watch/manifest.json`。
  - scope 内残留：仅 3 处 fd-cn-report paused 旧名（`list_filings`/`get_financial_statements`/`get_section`），均旁注「待承接：无等价 kind」；wire-ops 引用按边界保留；`wire/intel-sentinel-fleet/` 扫描无退役引用，原样未动。
  - 扫描对照：fleet 仓级 before 2689 处 / 83 文件 → after 2655 处 / 82 文件（`/tmp/fdod-B-fleet-before.txt`、`/tmp/fdod-B-fleet-after.txt`）。
- [x] 3.3 paas 仓 vertical-packs 副本同步（A 分片闭环）
  - 证据：分片 A 报告 §1/§2；分支 `migrate-packs-unified-data-mcp`，提交 `9fc5231b1` + `64de73ce13041d151ee3426bb45e511f7adc8f92`。
- [x] 3.4 paas 仓市场目录数据 MCP 条目口径（B 分片闭环）
  - 证据：paas 分支提交 `4e51c0273c34e806a877280dc59508c075d6a1f5`；`market-catalog.json` 中 `fd-open-data-mcp` 条目描述改为六工具 discover/list/get/read/coverage 的 kind+filters 路由口径，撤除旧能力面枚举；`fd-daas-mcp` 描述保留不动；`market-catalog-skills.json` 无数据 MCP 退役条目需改。
- [ ] 3.5 站点 plaza snapshot 对齐核查（基线 MISSING，不可回填）
  - 事实：`/tmp/fdod-paas-wt/site-plaza/generated/snapshot.json` MISSING，父目录 `site-plaza/generated/` 亦不存在，git 未跟踪；本轮未新建、未重生成。
  - 要求注记：新发布条目必须携带新六工具口径；历史 snapshot 不回填；待 plaza 生成流水线重新产出后再做对齐核对。
  - 解除条件：`site-plaza/generated/snapshot.json` 由站点构建流水线重新产出并入库，再逐条比对新旧口径。

## 4. 门禁与测试

- [x] 4.1 包闸扫描：退役旧名零残留（法规四件套为硬红线）（A 分片闭环）
  - 证据：分片 A 报告 §4 反向自证；fleet 门禁法规旧名 0 处（见 4.3）。
- [x] 4.2 main-wt 本地受影响测试文件跑通；全量 CI 记入注记
  - 证据：`tests/test_migrate_stage_gate.py` 6/6 绿；`test_schema_gate.py` + `test_migration_chain.py` + `test_observation_unit_gate.py` 20 passed / 5 skipped（fd-open-data-mcp `.venv` Python 3.13.13, pytest 9.2.0）。
  - 全量 CI 本地未跑：流水线 = GitHub Actions `Build Check`（`.github/workflows/build-check.yml`），触发于 push/PR；作业含 pgvector/pg14 服务、`pip install -e .[dev,data]`、`alembic upgrade head`、`alembic check`、词汇一致性闸与 pytest；本地无 Postgres、未装全量 data extra，不声称全量已绿。
- [ ] 4.3 迁移映射与等价查询在 design 分支测试通过
  - 已验离线子集（隔离环境 `/tmp/odm-43`，独立 venv `.venv-43`；**26 passed / 0 failed / 13 skipped**；完整输出 `evidence/pytest-run.txt`，逐条归因 `evidence/attribution.md`）：
    - 映射覆盖 / 暂停语义 / 法规路由：`tests/test_tool_migrations.py` 7/7 绿。migration_map == `retired_tool_names()` 且逐 server 集合相等（`tree/fd_open_data_mcp/server.py` `capabilities()`；测试 `tree/tests/test_tool_migrations.py:15`）；paused 条目 `tool/example=None` 且 note 含「暂停」（`:34`）；法规四件套路由 `fd-legal-search-mcp`、tool 名保留（`:43`）。映射真源 = recon 副本 `tree/fd_open_data_mcp/tool_migrations.py`，未改映射内容。
    - 响应形状夹具子集：`TestGoldenQueryEquivalence` 7/7 + `TestCoverageEquivalence::test_coverage_tool_exists` 1/1 + `TestUnifiedSurfaceReal` 7/7 绿。基于最小 sqlite 夹具 `/tmp/odm-43/canonical.db`（concept/entity/observation 各 1 行，DDL+夹具 `evidence/odm/43-fixtures.sql`）；仅验响应形状与夹具读取路径，**非数据等价**。
    - chain 离线不变量：`tests/test_migration_chain.py` AST 4/4 绿（revision id ≤64 字符、id 唯一、单 head 且 down_revision 可解析、超 32 字符修订在自身 `upgrade()` 内扩列）；38 修订自 main-wt `alembic/versions/` 拷入，测试只读 AST 不导包。
  - 可复跑命令：`cd /tmp/odm-43/tree && PYTHONPATH=/tmp/odm-43/tree /tmp/odm-43/.venv-43/bin/python -m pytest tests/test_tool_migrations.py tests/test_golden_query_equivalence.py tests/test_migration_chain.py -v -rs -p no:cacheprovider`（Python 3.12.13 / pytest 9.2.0 / fastmcp 4.2.7；版本摘录 `evidence/pip-freeze.txt`）。
  - PG 空库迁 head 集成（scratch PG，CI 四步等价）：**已验**。目标库 `127.0.0.1:15432/odm_scratch_1208`（合成数据；口令不落地记录）；main venv Python 3.13.13 / psycopg2 2.9.13 / alembic 1.20.1 / sqlalchemy 2.0.58。四步全绿、exit 0：`alembic upgrade head` → `alembic check`（No new upgrade operations detected）→ `scripts/check_vocabulary_conformance.py` → `pytest tests/test_vocabulary_conformance.py -v`（10 passed）。迁移后 `alembic_version=0037_dataflow_steward_v2`，public 62 表 / 52 序列，vector 0.8.7 由修订 0003 创建。证据：`/tmp/odm-43/evidence/pg-scratch-run.txt`（命令、全量输出、exit code、清理后对象清单）。清理：自建表 / 迁移自建函数 / vector 扩展均已 DROP，public 回到基线空状态；库本体保留未删（整库删除需 MainAgent 确认）。注：`test_migration_chain.py::test_empty_database_migrates_to_head` 仍硬编码 55432，离线 env 下保持 skip；本条已验的是 CI schema 作业同口径四步，不等同于该 pytest 用例在其端口复跑。
  - BLOCKED（运行时等价，未验，不计入上述绿）：统一面 ↔ legacy 垂类工具的行 / source / unit 等价（`TestLegacyEquivalence` 10 例 + `TestCoverageEquivalence` 2 例，`RUN_GOLDEN_QUERY` 未设按设计 skip）。缺：上游 `design/unified-data-mcp` 六工具运行时真实现、canonical 真机库夹具。解除条件：design 工作树具备运行时依赖与真机/库夹具后复跑，并以其结果为准；**离线 shim、sqlite 夹具与 scratch PG 均不能顶替运行时等价**，映射层结论与运行时等价须分开表述。
  - fleet 门禁：`check_data_tool_names.py --self-test` 5/5 绿；根目录非 strict 退出 0（法规旧名 0，其余待承接 2146）；`--strict` 退出 1；无真源退出 2。门禁脚本口径未改。
  - 反向自证：构造 `mcp__fd-find-data-business-mcp__law_search` 负例 → 退出 1（红）；`mcp__fd-open-data-mcp__ai_search` 负例 → 非 strict 退出 0、`--strict` 退出 1；非相关 server 名不触发红（self-test arm 5）。

## 5. 消费者与交付

- [ ] 5.1 README / CONTEXT 中退役工具引用与工具面枚举核对（部分完成）
  - 已改：`CONTEXT.md:80` 覆盖口径引用由退役旧叶 `data_stats` 改为统一面 `coverage`。
  - 分类口径：`退役待迁` = MIGRATIONS ok 旧名；`暂停` = PAUSED 集合；`法规承接` = 法规四件套；`现行` = main 代码面仍注册且不在退役/暂停集合（`origin/main` 注册面 99 工具，扫描脚本 `/tmp/odm-43/evidence/_surface_scan.py`）；`归属未决` = 上游 design 6.2 定稿范围；`历史记录` = CHANGELOG 版本注记。依据：映射 `/tmp/tool_migrations_design.py`（= recon `tool_migrations.py` 逐字节一致）。
  - **清点对照表（文档 path:line → 引用 → 分类 → 依据）**：
    - `README.md`
      - L66 散文：`semantic_search`（现行，main 注册）；`ai_search`（退役待迁，MIGRATIONS `fd-open-data-mcp` → `discover`）；`graph_search`（本地 NetworkX 图查询，open-data-mcp `server.py` 注册；本 change 的 open-data-mcp 映射未列该名——映射内 `graph_search` 退役属 `fd-find-data-business-mcp` 联邦侧，二者不可混同；本地工具收敛口径归上游六工具面定稿）。
      - L128 示例：`read`（退役待迁，MIGRATIONS `fd-open-data-mcp` → `read`）。
      - L137–152「71 tools」工具面表：**归属未决**（上游 design 6.2，见 5.2；本轮不替上游改写清单）。表内逐条：退役待迁 = `list_concepts`/`list_registry_entries`/`resolve_entity`/`list_entities`/`get_entity`/`list_relationships`/`semantic_search_unified`/`ai_search`/`read`/`read_series`/`data_stats`/`coverage_report`；现行 = 其余 `import_catalog`/`register_datasource`/`update_entity`/`update_concept`/`update_binding`/`consume_concepts`/`propose_bindings`/`list_concept_families`/`record_concept_mapping`/`list_concept_mappings`/`import_crosswalks`/`list_bindings`/`review_bindings`/`confirm_binding`/`seed_entity_identifiers`/`add_entity_identifier`/`add_entity`/`add_relationship`/`semantic_search`/`semantic_search_entities`/`re_embed_concept`/`rank_sources`/`fetch`/`scope_*`/`plan_crawl`/`generate_refresh_schedules`/`list_schedules`/`run_schedule`/`list_cnreport_rules`/`enumerate_wbgapi_indicators`/`register_discovered`/`policy_*`/`platform_*`/`crawl_status`/`auth_*`；`graph_search` 为本地 NetworkX 注册工具、本 change 映射未覆盖（归属见 L66 条）。
      - L156/L171/L181 散文：`list_concepts`、`read`/`fetch`、`ai_search`（同上分类；`fetch` 现行）。
      - L199：`fd-cn-report` 外部仓链接（外部服务归属，非本仓工具面）。
      - L83：`daas.db` 为 SQLite 数据库文件名，**不是** `fd-daas-mcp` 服务，不得标记退役。
    - `README.zh-CN.md`：L60 散文、L114–140 工具面表与 L145 散文，逐条分类同 README.md 对应行；表整体**归属未决**；L77 `daas.db` 同为文件名。
    - `CONFIG.md`
      - L318–320 联邦通道：`yearbook_read`/`wb_read`/`gta_read`/`city_read`（退役待迁，MIGRATIONS `fd-find-data-business-mcp`/`fd-cn-report` 侧 → 对应垂类 `read`）。
      - L331–332 scope 参数消费方：`ai_search`/`semantic_search_unified`/`read`/`read_series`（退役待迁）；`semantic_search`（现行）。
      - L19：`daas.db` 文件名，非服务。
    - `CONTEXT.md`
      - L80：`coverage`（统一面现行工具，已改口径）。
      - L115：`wenshu` 为联邦源/保留建制名称（现行术语），非 `wenshu_search` 工具，不按退役处理。
      - 无退役旧叶裸引用、无暂停/法规承接引用。
    - `docs/SEMANTIC_SEARCH_GUIDE.md`：`semantic_search_entities`（L20/33/36/39/181/208，现行）；`semantic_search_unified`（L59/72/76/199，退役待迁）；`semantic_search`（L190，现行）。
    - `docs/entity-graph-vector-search-architecture.md`：`ai_search`（L55/115/227/228，退役待迁）；`list_entities`（L98/246，退役待迁）；`get_entity`（L99，退役待迁）；`list_relationships`（L101/249，退役待迁）；`add_entity`（L100，现行）；`add_relationship`（L102，现行）；`semantic_search`（L108，现行）；`re_embed_concept`（L109，现行）。
    - `docs/NETWORKX_GRAPH_SEARCH_IMPLEMENTATION.md`：`graph_search`（L20/92/106/107/188/191/194，本地 NetworkX 注册工具，本 change 映射未覆盖；非 business-mcp 联邦侧退役条目）；`semantic_search_unified`（L33/118/123/203，退役待迁）；`semantic_search_entities`（L32，现行）。性质：实现阶段 checklist 记录，非现行面登记。
    - `docs/read-surface-coverage-inventory.md`：`read_series`（L5/24/25/26/46/56，退役待迁）；`read`（L27，退役待迁）；`fetch`（L28，现行）；`flower_price_series`/`restaurant_series`/`restaurant_company_financials`/`flower_company_financials`/`flower_planted_area`/`flower_trade`（L29–32/61/62，本地注册垂类工具，**未在本 change MIGRATIONS 内逐条列名**，收敛口径待上游六工具面定稿；不等同已映射）；`coverage_report`（L33，退役待迁）。性质：另一 change（define-ingest-revision-and-coverage）的盘点记录，非消费者面登记。
    - `CHANGELOG.md`：全部工具名引用按**历史记录**归类（含 L528 `registry_coverage`，PAUSED 条目；版本注记不逐条改写、不标退役）。
  - **暂停 / 法规承接引用核对**：上述仓内消费者文档未命中 PAUSED 集合其余工具名，亦未命中 `law_search`/`law_read`/`legal_docs_search`/`legal_docs_read` 法规四件套；法规线承接方为 `fd-legal-search-mcp`（映射见 MIGRATIONS `fd-find-data-business-mcp`）。
  - **MCP-REGISTRY.md 归属结论**：`/Users/chengsishi/finddata/MCP-REGISTRY.md`（199KB）不属本仓。核实：`fd-mcp-registry` 仓 `ls-files` 不跟踪该 `.md`；`mcp-registry-publish` 仓仅跟踪 `README.md`/`scripts/publish-mcp-registry.mjs`/`.github/workflows/mcp-registry-publish.yml`，脚本拉取 facet `mcp-registry.json` 落 `server.json` 树，**不生成该 `.md`**。归属：registry/infra 台账线（邻接 fd-infra-deploy，红线不碰）；本 change 不复制文件入仓。`proposal.md:13` 表述已改为台账归 registry/infra 线、不在本范围；README/CONTEXT 无指向该 `.md` 的引用。
  - active `openspec/specs/*` 契约引用（本轮不改 spec 契约，归上游 design 6.2 / spec 迁移）：
    - `entity-semantic-search/spec.md`：`semantic_search_unified`、`ai_search`（退役待迁）；`semantic_search`/`semantic_search_entities` 现行。
    - `stats-reporting/spec.md`：`data_stats`、`coverage_report`（退役待迁）。
    - `observation-reading/spec.md`：`read_series`、`read`（退役待迁）。
    - `catalog-enumeration/spec.md`：`list_concepts`（退役待迁）。
    - `stock-source-identity/spec.md`：`resolve_entity`（退役待迁）。
    - `entity-graph-networkx/spec.md`：`graph_search`（本地 NetworkX 能力；本 change 映射未覆盖，归上游 spec 迁移，不标退役）。
    - `concept-canonicalization/spec.md`：`read()`（退役待迁；`fetch` 现行）。
  - 未改并留边界：README/zh-CN 工具面枚举与散文口径改写归上游 design 6.2（见 5.2）；`docs/` 内实现/盘点记录随各自 change 走；active spec 契约随上游 spec 迁移走，本轮不批量改工具名。
- [ ] 5.2 上游 change 文档（unified-data-mcp 包侧说明）同步 — BLOCKED_EXTERNAL
  - 证据：`origin/design/unified-data-mcp:openspec/changes/unified-data-mcp/tasks.md` L38 条目 6.2 仍 `[ ]`；同分支 `README.md` L137 仍是旧「**71 tools**」枚举面。
  - 解除条件：上游 6.2 定稿并合入；本分片不替上游改稿。
- [x] 5.3 各仓分支提交并推送真源分支（终审快进推送，未强覆盖）
  - 推送结果（2026-12-08 终审后，`ls-remote` 核对远端 tip）：
    - fd-vertical-packs → `origin/migrate-packs-unified-data-mcp`：`de1bd63..bbcf243`，远端 tip `bbcf2436a8760ccac3abdf98b91469c8bdc16468`。
    - fleet-packs → `origin/migrate-packs-unified-data-mcp`：`c7afdea..1f39d08`，远端 tip `1f39d081d4da7771b2475fec8ff2bb93c6cafe17`。
    - paas → `gitee/migrate-packs-unified-data-mcp`（真源 fd-craw-private）：`9fc5231b1..4e51c0273`，远端 tip `4e51c0273c34e806a877280dc59508c075d6a1f5`；gitee 远端 `check-committed-tree: OK`。
    - fd-open-data-mcp → `origin/integrate/change-digest-fdod`：新分支，远端 tip `9507b20b5727a99807815707a194276ebb97987c`（含 stub 删除 `d849c09` + 本 change 文档 `9507b20`）；gitee 同名仓 404 不可达，github/origin 为唯一可达远端。
  - 残留follow-up：paas 分支基线 `f30b69c89` 落后 main `52cc46642` 约 590 提交；in-scope 6 文件 main 侧 0 触碰，后续按 B 报告 §9.2 从 main 重建 + cherry-pick 复核，本轮未强覆盖远端。
- [ ] 5.4 出片顺序注记 — BLOCKED_EXTERNAL（上游未上产，窗口未闭合）
  - 顺序纪律：packs 迁移必须先于或随 unified 六工具面上产一起生效；上游未上产前不得声称迁移窗口已闭合。
  - 现状证据（2026-12-08 实测）：`100.64.0.13:31851` fd-open-data-mcp v4.2.7，`tools/list` = 99；`100.64.0.13:31852` fd-cn-report v4.2.6 在线（44 工具，仍在供退役旧工具）；`git ls-tree origin/main -- fd_open_data_mcp/tool_migrations.py fd_open_data_mcp/unified_surface.py` 两文件均不在 main。
- [ ] 5.5 备份与归档：变更收口后按发布流程归档；本 change open 未清零，**不得 archive**。

## 残留风险与解除条件（并入注记）

> 以下 5 条来自分片 A 报告 §7，逐条记入；vertical/paas 副本不重复返工，待对应解除条件满足后处理。

1. **旧参数 schema 未逐字段转译**：部分改写调用保留旧位置/命名参数（如 `read(kind="gta_variable", variable=<code>)`、`read(kind="yearbook_indicator", indicator_id=...)`），未全部翻成统一面 `identity={...}`/`filters={...}` 形态。解除条件：统一面 identity/filters 参数契约在运行仓定稿后，按 kind 逐工具补译参数。
2. **data_binding 注释 roster 丢 kind**：注释内绑定清单只落到统一面裸叶（list/read），未带 kind 区分 gta/city/wb/yearbook/restaurant；该块为来源溯源注释、非 active 调用示例。解除条件：如需 roster 与统一面 kind 一一对应，可在注释内补 kind 标注。
3. **注释续行裸旧简写**：data_binding 注释换行处的裸旧叶（非合格引用）保留未逐词改写；不影响合格引用闸。
4. **paas 分支基线落后 main**：migrate 分支基于 `f30b69c89`，`origin/main`(`52cc46642`) 领先 590 个提交；这些提交未改动本分片 in-scope 的 6 个文件（已逐文件核 0 触碰），rebase/重建时仍需复核其他分片新引入的引用。解除条件：main 侧 rebase/merge 该 migrate 分支时冲突解齐。
5. **散文通道措辞**：个别法律包散文仍描述「两侧同名工具等价」，业务侧退役后仅余 legal-search 侧；本次仅把服务器名旁注改到 `fd-legal-search-mcp`，未重写通道论述。
6. **0002 downgrade lossy blocker（迁移链 DB 回滚不完整）**：`alembic/versions/0002_sem_obs_source_aware_key.py` 的 `downgrade()` 在 postgresql 方言下 `raise NotImplementedError`（多旧键行无法共存，回滚有损；手册回滚见 `docs/migrations-archive/007_multi_source_observations.rollback.sql`）。结论：整条迁移链 up/down 往返不安全，**回滚策略 = 重部署旧镜像，不是 DB 回滚**；本轮 scratch PG 验证未跑任何 downgrade（现状审计见 `/tmp/odm-43/evidence/pg-scratch-run.txt`）。上游待给：非 lossy 的 down 实现，或明确书面放弃 down 支持。本分片**不自行实现 down**，0002 现状保持原样。
