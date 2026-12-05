# Design

## Context

见 proposal.md 的 Why。`unified-data-mcp` 已经实现六工具注册面（`capabilities`/`discover`/`list`/`get`/`read`/`coverage`）并写好等价性 golden query，但它的任务 6.2/6.3 尚未覆盖"消费者 packs 怎么改"。本 change 只处理消费者侧：盘点、映射、迁移、门禁；不重复实现工具面。

盘点结果（工作区内，40 个 pack/skill）：

| 源 server | 被引用工具数 | 受影响 packs/skills | 主要 groupings |
|---|---|---|---|
| `fd-open-data-mcp` | 9 | 22 | 读/检索/覆盖类，六工具面直接承接 |
| `fd-find-data-business-mcp` | 20 | 38 | 垂类读法（city/gta/wb/yearbook/ia35/法规）+ 通用读；部分由六工具承接，法规归识律线 |
| `fd-cn-report` | 17 | 17 | 财报/公告抽取（get_company/get_filing/extract_indicators 等），需确认六工具 `kind` 或数据源适配器承接 |
| `fd-daas-mcp` | 6 | 17 | DaaS 指标读，统一面或保留 DaaS 自身能力，逐个确认 |

源树分布：`fd-vertical-packs/skills/`、`fleet-packs/wire/`、`paas/packs/`、`paas/docs/vertical-packs/`（PAAS 仓内副本）、`paas/custom-skills/packs/`，以及 `paas/market-catalog.json`、`paas/site-plaza/generated/snapshot.json` 中的市场目录描述。

## Goals / Non-Goals

**Goals:**
- 40 个受影响 pack/skill 的每一处 `mcp__<server>__<tool>` 引用都有明确去向（六工具新调用 / 承接服务 / 删除无承接方引用）
- 门禁在发布前拦截旧工具名，防止改完再漂移
- `capabilities` 提供机器可读的迁移映射，使 agent 运行时可自修复提示

**Non-Goals:**
- 不实现六工具本身（属于 `unified-data-mcp`）
- 不重写 golden query 等价性测试（同上）
- 不改数据源实现、部署 values、网关路由（属于 `unified-data-mcp` 任务 5）
- 不处理非数据 MCP server（fd-quant/fd-paper-trading/fd-legal-search-mcp 等）的工具引用

## Decisions

1. **映射表按"工具 → kind+filters"而非"工具 → 工具"**。六工具面按 `kind` 路由，旧工具名没有一一对应的新工具名；映射表给出 `discover`/`list`/`read`/`coverage` specific 调用示例，pack 文档照例改写。
2. **法规/裁判文书归识律线**。旧 `fd-find-data-business-mcp` 的 `law_*` / `legal_docs_*` 从数据面移除；引用这些工具的 packs 改指 `fd-legal-search-mcp`（该线 harness 已有同名能力），不塞进六工具 `kind`。
3. **财报原文抽取先核承接后迁移**。`fd-cn-report` 的 17 个工具里有些是文档抽取（extract_section/get_filing/get_financial_statements），不是纯结构化读数；逐工具核对 `unified-data-mcp` 是否有等价 `kind`。无等价的保留 `fd-cn-report` 数据源包能力但撤下 MCP 面，pack 改用 `read(kind=...)` 读取同一底层数据时须有 golden query 证据，否则不迁移。
4. **门禁落在发布链而非 pack 运行时**。在 pack registry / marketplace 发布路径加静态校验：扫描所有 manifest 与 skill 的 `mcp__<server>__<tool>` 引用，对已在工具面声明为撤下的名字报错。运行时自修复靠 `capabilities` 映射，不靠每个 pack 里嵌兼容层。
5. **不写兼容 shim**。沿用 `unified-data-mcp` 的决定：一次性切断，旧工具名不别名。

## Risks / Trade-offs

- [pack 文档改了但 agent 运行时仍按旧记忆调用] → `capabilities` 返回迁移映射 + 错误码里提示旧名的新调用形式；发布门禁只管静态引用。
- [财报/法规工具承接方不确定] → 先做承接核对（任务 2），无承接的暂停该 pack 的迁移并上报，不盲改。
- [marketplace catalog 描述与实际 pack 内容不同步] → 门禁必须同时扫 catalog JSON 与 pack 源文件；已上线 snapshot 作为历史产物不改，只让新发布走门禁。

## Open Questions

无。承接核对（任务 2）如果发现无承接方，按 Goals 的"明确去向"原则上报而非猜测。
