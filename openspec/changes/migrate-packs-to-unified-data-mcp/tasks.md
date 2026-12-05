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

## 进度注记（2026-12-05，决策后）
- 已完成并推送：1.x/2.x 映射与承接核对；4.1/4.2 门禁（法规旧名零容忍，其余旧名 soft 报数，统一面上产当天切 --strict）；3.x 法规工具迁移覆盖 17 vertical skills + 2 fleet files + 2 paas docs 副本 + paas 断言测试；5.1/3.4 市场目录口径。
- 映射真源 fd-open-data-mcp/.worktrees/unified-data-mcp（design/unified-data-mcp 已推 744b456）：capabilities.migration_map + 7 单测全绿。
- 剩余 61 个旧工具无参数等价，按 spec「无承接方不迁移」保留旧名；门禁 --strict 在上线时自然转红，作为「不得带旧名出片」的硬门。
- 暂停项（需产品决策/承接实现）：财报与公告原文抽取（get_filing/get_section/extract_section 等）、registry_coverage 注册口径覆盖。
- 未做：5.2 README 交叉核对、5.4 出片同步（统一面未上产，窗口不存在）；4.3 全量 CI 交各仓。
