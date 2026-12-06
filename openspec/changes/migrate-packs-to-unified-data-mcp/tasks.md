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

### 已确认的事实（2026-12-06 复核：阻塞暂停，不在本仓续推实现）
- 复核追加（2026-12-06 19:30）：`design/unified-data-mcp` 分支 head = github `774b17d`（checkpoint 2026-12-06），六工具面本体已完整实现（server.py 六工具 capabilities/discover/list/get/read/coverage + `tool_migrations.py` + `unified_surface.py` + golden query 对照测试，分支 tasks 1.x/2.x/3.x 已勾）。但该分支自身 tasks 4.1-4.3（承接适配确认）、5.1-5.4（部署收口：撤 fd-find-data-business-mcp/fd-cn-report 独立 MCP、ArgoCD 滚 tag、MCP 网关路由、上线 smoke）、6.1-6.3（收尾）全未勾 → **「上产」这一前置未达成，阻塞仍成立**，3.x/5.x 维持暂停。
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
