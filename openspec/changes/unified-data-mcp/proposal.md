# Unified Data MCP Surface

## Why

柏讯数据线已经有 `data-fetch-plane` 把取数实现收口到 `fd_open_data_mcp/core`，但对外工具面仍在增殖：`fd-open-data-mcp` 主面 99 个工具、`fd-find-data-business-mcp` 36 个工具、`fd-cn-report` 自带 FastMCP，另有 `market-public` 同镜像 face。agent 面对几十个重叠的 `read_*` / `list_*` / 垂类工具，选择成本高且结果重复。复杂度来自工具面和服务数，不是数据源数量；本变更删除对外工具面冗余，同时完整保留已有取数实现与数据覆盖。

## What Changes

- **BREAKING** 撤下 `data-fetch-plane` 中「取数收口不得改变任何对外工具名称、参数与响应字段；已发布 pack 按名字引用 MUST 仍可用」的兼容约束。统一取数实现保留，对外工具名不再冻结。
- 新增唯一数据 MCP 工具面，只暴露 6 个只读工具：`capabilities`、`discover`、`list`、`get`、`read`、`coverage`。
- 垂类读法（`flower_*`、`hotel_*`、`restaurant_*`、`yearbook_*`、`wb_*`、`gta_*`、`city_*`、法规/裁判文书等）不再注册为独立工具；通过 `kind` + `filters` 走同一 `read` / `list` 入口。`capabilities` 自述每种 `kind` 支持的过滤参数。
- 所有写/编排/策略/绑定/scope 操作不再出现在 MCP 面，只在 CLI 与内部 Job 中保留。
- `fd-find-data-business-mcp`、`fd-cn-report` 撤下独立 MCP 服务面，保留为数据源/适配器；`market-public` 不再是独立部署，对外可见性由服务端的 token 作用域裁剪。
- 数据覆盖不缩减：每个被撤的垂类工具必须有一条 golden query 对照，证明新统一工具能返回等价数据。
- 识律法的法规/裁判文书读法从数据 MCP 面移除，归识律线自有服务。

## Capabilities

**New Capabilities**
- `unified-data-mcp-surface` — 唯一数据 MCP 的六工具读面：能力自述、统一发现/枚举/详情/取值/覆盖，按 `kind` 与过滤器承接全部垂类读法。

**Modified Capabilities**
- `data-fetch-plane` — 删除对外工具名冻结要求；保留共享取数实现、统一信封、错误码、联邦路由、放置/凭据分派。

## Impact

- 代码：`fd_open_data_mcp` 的 `server.py` 及各 `*_tools.py` 注册面、`tool-surface.json` / `tool-surface.public.json`、`public_face.py`；`fd-find-data-business-mcp` 与 `fd-cn-report` 的 MCP server 入口。
- 部署：`fd-infra-deploy` 中 `fd-mcp`、`fd-find-data-business-mcp`、`market-public`、`fd-cn-report` 相关 Application/values 与 MCP 网关路由。
- 消费者：壹座 agent、facet pack、调用旧工具名的脚本 **BREAKING**；需要按 `capabilities` 改用六工具面。
- 不触及：`fd_open_data_mcp/core` 取数收口、`fd-*` 数据源包、`fd-industry-data` 抓取平台、`fd-proxy-service`、canonical DB。
