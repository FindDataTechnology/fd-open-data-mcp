# Proposal

## Why

`design/unified-data-mcp` 分支将 `fd-open-data-mcp` 的 99 个工具收敛为 6 个（并撤下 `fd-find-data-business-mcp`、`fd-cn-report`、`market-public` 的独立 MCP 面），但盘点发现工作区内有 40 个 packs/skills 按旧工具名引用这 4 个数据 MCP server；不迁移就会在出片后集体失效。

## What Changes

- **BREAKING** 盘点并迁移全部 40 个受影响 packs/skills 的 MCP 工具引用：9 个 `fd-open-data-mcp`、6 个 `fd-daas-mcp`、20 个 `fd-find-data-business-mcp`、17 个 `fd-cn-report` 工具名，统一映射到六工具面的 `kind` + `filters` 或承接服务。
- 在 `capabilities` 响应中提供旧工具名 → 新 `kind`/过滤器的迁移映射，供 agent 运行时自修复与人工核对。
- 新增门禁：pack registry / marketplace 发布前校验所有 `mcp__<server>__<tool>` 引用可被当前工具面解析，旧工具名零容忍。
- 对撤下服务的专属能力（法规/裁判文书、财报原文抽取）逐类核对承接方；无承接方的迁移项不得发布。
- 消费者面文档：market catalog 描述同步为六工具口径；`MCP-REGISTRY.md` 台账同步归 registry/infra 线，不在本 change 范围。

## Capabilities

### New Capabilities
- `pack-data-tool-compat` — 保证已发布与在途 packs 引用的 MCP 工具名可被当前工具面解析，并在工具面变更前提供可执行的迁移与门禁。

### Modified Capabilities
- 无（本 change 只新增消费者侧兼容能力；工具面变更本身由 `unified-data-mcp` 承接）。
