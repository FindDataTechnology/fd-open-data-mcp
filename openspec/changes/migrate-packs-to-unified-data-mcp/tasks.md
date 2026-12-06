# Tasks

## 1. 完整盘点与映射表

- [x] 1.1 锁定 `unified-data-mcp` 实际撤下的工具清单（六工具面的 `tool-surface.json` + `capabilities` 迁移映射），与 40 个受影响 packs/skills 的引用取交集
- [x] 1.2 建立旧工具名 → 新调用形式映射表：9 个 `fd-open-data-mcp` + 20 个 `fd-find-data-business-mcp` + 17 个 `fd-cn-report` + 6 个 `fd-daas-mcp` 工具，每条标注 `kind`/filters 或承接服务
- [x] 1.3 识别无承接方的工具（尤其财报原文抽取 `extract_*` / `get_filing` / `get_section`），在映射表标记"待承接/暂停迁移"

## 2. 承接核对

- [x] 2.1 核对 `fd-cn-report` 17 个工具是否有等价 `kind` 或数据源适配器；无等价的列出缺口与可能承接方案
- [x] 2.2 核对 `fd-daas-mcp` 6 个工具是否由统一面承接；若 DaaS 自身能力保留，明确其 MCP server 是否在册
- [x] 2.3 核对 `fd-find-data-business-mcp` 法规/裁判文书工具（`law_*` / `legal_docs_*`）在 `fd-legal-search-mcp` 的承接工具名，确认 20+ 个法律类 packs 的迁移目标
- [x] 2.4 核对垂类工具（city/gta/wb/yearbook/ia35/registry_coverage）在 `capabilities` 中的 `kind` 与过滤器等价性，引用 golden query 证据

## 3. Packs 与 skills 迁移

- [ ] 3.1 迁移 `fd-vertical-packs/skills/` 下 34 个 skill 的 MCP 引用与文档示例
- [ ] 3.2 迁移 `fleet-packs/wire/` 下 3 个 pack（corporate-financial-detail、securities-industry-watch、wire-suites-snapshot）的引用
- [ ] 3.3 迁移 `paas/docs/vertical-packs/` 与 `paas/custom-skills/packs/` 下的 PAAS 仓副本（注意 `gitee/main` 是该仓真源，切干净分支）
- [ ] 3.4 更新 `paas/market-catalog.json`、`paas/market-catalog-skills.json` 中数据 MCP server 条目描述与工具面口径
- [ ] 3.5 检查 `paas/site-plaza/generated/snapshot.json` 是否需重新生成（已生成历史 snapshot 可不回填，但新发布必须带新口径）

## 4. 门禁与验证

- [x] 4.1 实现或扩展静态校验：扫描 packs/skills/catalog 中的 `mcp__<server>__<tool>` 引用，对照各 server 当前工具面，撤下工具名报错
- [x] 4.2 将该校验接入 marketplace 发布链 / pack registry 门禁，配置在发布前必跑
- [ ] 4.3 本地跑受影响单文件测试与迁移后 packs 的引用校验，全量交 CI
- [x] 4.4 验证 `capabilities` 返回的迁移映射覆盖全部撤下工具，且示例调用可执行

## 5. 收尾

- [ ] 5.1 更新 `MCP-REGISTRY.md` 与包 README/CONTEXT 的消费者说明
- [ ] 5.2 完成 `unified-data-mcp` 任务 6.2（README 去多 face 与旧工具名）的交叉核对
- [ ] 5.3 跨仓提交：fd-open-data-mcp（本仓 change 文档）、paas、fd-vertical-packs、fleet-packs 各自推真源分支
- [ ] 5.4 与 `unified-data-mcp` 出片同步：确认 packs 迁移先于或随部署一起生效，不留"新工具面已上、packs 仍指旧名"的窗口


## 进度注记（2026-12-05）
- 1.x/2.x 已完成：撤下清单、65 工具映射表（fd-daas-mcp 不在 unified 撤下范围，保持独立 server）、法规承接（fd-legal-search-mcp 10 个同名工具）、垂类 golden query 证据见 unified worktree tests/test_golden_query_equivalence.py。映射真源 `fd-open-data-mcp/.worktrees/unified-data-mcp/fd_open_data_mcp/tool_migrations.py`，7 个单测全绿。
- 3.x 部分完成：17 个垂直 skills + 2 个 paas docs 副本的法规工具已改指 fd-legal-search-mcp；其余 61 个旧工具在六工具面无参数等价，按 spec「无承接方不迁移」暂停，未盲改。
- 4.1/4.2 已实现：fleet-packs/scripts/check_data_tool_names.py（自检 4/4 绿），已接 scripts/check_meta_line_all.sh E13。门禁当前**故意红**：扫出 2184 处旧名（多为 docs/wire-presets/ 下 pack manifests/skills，初始盘点漏掉），等待承接方或产品决策，不得靠假改写刷绿。
- unified-data-mcp 自带 scripts/selfcheck_surface.py 当前红（read 标注非只读但未列 commercial_exemptions），属对方 change，未改。

## 现状说明（2026-12-06 复核：阻塞暂停，不在本仓续推实现）

### 判定
本 change **不是**「实现已在 main、只差勾选/归档」，当前也**不具备**在 main 上按 tasks 续推实现的条件；本轮只把阻塞事实记清，不写代码、不新勾任何框。设计本身已定（Decisions 1–5，Open Questions 无），暂停原因是上游依赖与承接决策未到位，而非设计未定。

### 已确认的事实（对照 `origin/main` @ 198c525）
- 该 change 目录在 origin/main 的 active 与 archive 下均不存在：`git ls-tree -r origin/main -- openspec/changes/` 仅含 `archive/`，无 `migrate-packs-to-unified-data-mcp/`。
- 本 change 依赖的六工具面不在 main：`tool_migrations.py`、`unified_surface.py` 在 main 上不存在；`migration_map` 接线只在 `design/unified-data-mcp` 分支（`fd_open_data_mcp/server.py:277-279`）。revert `584d540` 明确「main must stay at the clean 99-tool surface」，六工具面与等价性测试保留在 `design/unified-data-mcp` 分支，未上 main。
- 发布门禁脚本 `check_data_tool_names.py` 不在本仓；仅存在于 fleet-packs 仓分支 `migrate-packs-unified-data-mcp`（提交 `c7afdea`，add data MCP tool-name gate and migrate legal refs）。
- 跨仓迁移分支已推：fleet-packs 与 fd-vertical-packs 各有 `origin/migrate-packs-unified-data-mcp`；paas 仓副本迁移未推（本地是他人活线，未触碰）。
- 沿用 2026-12-05 注记：61 个旧工具在六工具面无参数等价，依 spec「无承接方不迁移」保留旧名；门禁当前故意红（扫出 2184 处旧名），不得靠假改写刷绿；`--strict` 留待统一面上产当天切换。

### 阻塞点与依赖谁的决定
1. **上游 `unified-data-mcp` 六工具面上产**：本 change 的 Non-Goal 是不实现六工具。3.x 迁移、5.1 消费者说明、5.2 README 交叉核对、5.4 出片同步都以六工具面落地为前提；统一面未上产前，「新工具面已上、packs 仍指旧名」的窗口不存在，5.4 无可核对对象。
2. **产品/承接决策**：财报与公告原文抽取（`get_filing` / `get_section` / `extract_section` 等）、`registry_coverage` 注册口径覆盖，需先确认承接方（六工具 `kind` 或数据源适配器）再迁移；无承接前保持旧引用并标「待承接」，不发指向不存在能力的假引用。
3. **跨仓分支合并**：fleet-packs / fd-vertical-packs / paas 的迁移随各自真源分支走，不在本仓 commit；本仓 change 文档只记录口径与门禁要求。

### 未做与缺口
- 4.3 受影响单文件测试：可跑对象在 unified 分支与跨仓仓内，main 上无对应测试文件；全量交 CI。
- 5.2 / 5.4：阻塞于上游上产，未做。
- 本仓 main 上不存在 `MCP-REGISTRY.md`；5.1 的消费者说明改写待六工具面落地后再做。
- 早前 openspec 侧枝 `openspec/migrate-packs-tool-compat` 已带本 change 文档，但基于脏活线分支、夹带无关 openspec 改动，不能干净合入 main；本说明基于 `origin/main` 重新落地。

## 2026-12-06 B2 复核（上游实现找到可合版本；3.x/5.x 仍阻塞于部署）

### 判决：阻塞对 3.x / 5.x 仍然成立
- 生产镜像仍是旧 99 工具面：`fd-infra-deploy` 的 `all-services/fd-mcp/values.yaml`（`sha-3c9520f`）与 `all-services/prod/fd-open-data-mcp.yaml`（`sha-198c525`）未指向六工具面；统一面未出片、未部署。
- `unified-data-mcp` 任务 4.x（承接核对）/5.x（部署收口）仍未完成 ⇒ 3.x 迁移与 5.4 同步窗口都没有可对齐的上产对象。

### 新事实：可跑实的现在 `839f5f8`，不在 design 分支头
- `design/unified-data-mcp` @ `774b17d` 是 WIP 检查点，**其自带 `tests/test_golden_query_equivalence.py` 是红的**（`list`/`get` 未在模块级注册、`capabilities_kinds` 签名不符）。
- 其上一提交 `fix/unified-execution-surface` @ `839f5f8`（**本地分支，未推任何远端**）修复了这些：`test_golden_query_equivalence + test_tool_migrations + test_unified_observation_reads` = 35 passed / 12 skipped。
- 已在 topic 分支 `b2/migrate-packs-unified`（base `github/main` @ `dba5467`）合入 `839f5f8` 的实现（`server.py` / `unified_surface.py` / `tool_migrations.py` / `annotations.py` / `tool-surface.json`），并保留 main 侧无关修复（`db/migrate_stage.py` 的 schema gate、openspec 文档）。
- 合并后遗留 10 个旧面测试红（花卉/酒店/采集/法务/注解），已按「控制/垂类工具迁到 `internal_mcp`」校正：源文本断言改 `register_*_tools(internal_mcp)`、运行调用改 `internal_mcp.call_tool`、注解契约断言改为「所有**对外服务**的工具必须有注解」（退役工具保留在注解目录、不再服务）。
- `tool-surface.json` 补 `read` 的 `commercial_exemptions` + `ceilings`（与 main `875ac39` 同一修法），`scripts/selfcheck_surface.py` 绿。
- 本地全量 `pytest tests/`：2491+ 通过、0 失败（见回执证据）；**CI 未跑**（公开仓 CI 由主窗口合入后触发）。

### 3.2 逐包核对（fleet-packs）——迁移是否安全
- `wire/securities-industry-watch`：`list_concepts/read_series/resolve_entity/read/list_registry_entries/data_stats/coverage_report` 全部有等价 ⇒ 可就绪迁移，但**必须与部署同轮**（5.4）；提前改会在旧面上断。
- `wire/corporate-financial-detail`：引用 `fd-cn-report` 的 `list_filings/get_section/get_financial_statements`（`tool_migrations.PAUSED`，无承接）⇒ **结构上不可迁移**，需产品/承接决策。
- `wire-suites-snapshot`：混有 `yearbook_read`（有等价）与 `get_filing/get_section/extract_section/list_filings`（PAUSED）⇒ 部分不可迁移。
- 门禁 `check_data_tool_names.py`：扫 448 文件，法规旧名 0，其余待承接旧名 2251，`--self-test` 9/9 绿；`--strict` 留待上产当天切换。
