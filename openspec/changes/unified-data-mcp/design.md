# Unified Data MCP Surface — Design

## Context

柏讯数据线已经有 `data-fetch-plane`：所有消费者服务经 `fd_open_data_mcp/core` 取数，统一信封与错误码，联邦路由、放置/凭据分派都在该收口。复杂度在收口之上：`fd-open-data-mcp` 99 个工具（52 个内部控制写工具 + 37 个读工具 + 垂类读工具簇）、`fd-find-data-business-mcp` 36 个工具、`fd-cn-report` 自带 FastMCP、`market-public` 同镜像开 `FD_OPEN_DATA_FACE=public` 的 14 工具切面。详见 proposal.md 的 Why。

本设计不碰取数实现与数据源清单；只重新定义对外 MCP 面。

## Goals / Non-Goals

- Goals
  - 一个数据 MCP 服务、六个只读工具，成为所有 agent / pack / CLI 的唯一数据入口。
  - 垂类过滤语义（年鉴地区/年份、工资、WB/GTA 变量、法规分页、花卉拍卖等）完整保留在 `kind + filters` 中。
  - 覆盖等价性有可执行证据，不是口头承诺。
- Non-Goals
  - 不重写取数收口、缓存、联邦路由、BYOK 或错误码。
  - 不删数据源、不缩小数据覆盖、不迁移 canonical 数据。
  - 不改识律线自有 MCP（`fd-legal-search-mcp`）；数据 MCP 面里的法规/裁判文书读法直接下线，归识律线承接。
  - 不保留旧工具名的兼容层；旧消费者按 `capabilities` 改写。

## Decisions

1. **六工具固定面**（`capabilities` / `discover` / `list` / `get` / `read` / `coverage`）而非动态工具集。
   - 替代方案：按 `kind` 动态注册 `<kind>_read` 工具。放弃——那只是把 99 个工具换个前缀，agent 选择成本不变。
   - `kind` 是能力自述里的稳定标识，不是内部概念 ID；调用方从 `capabilities` 得到它。

2. **垂类语义放进 `filters`，不压成纯文本查询**。
   - `capabilities` 对每个 `kind` 声明过滤参数（字段名、类型、是否必填、枚举值来源）；`discover` / `list` / `read` 校验过滤器并在参数错时列出支持项。
   - 替代方案：所有垂类统一用 `q` 自然语言。放弃——地区/年份/指标代码这类结构化条件用自然语言表达会让 agent 取错数据。

3. **复用 `data-fetch-plane` 收口，不改信封**。
   - 六个工具内部调用 `fd_open_data_mcp/core` 的既有读实现，响应仍带 `provider` / `warnings` / `metadata`。
   - 联邦源、放置分派、BYOK 全部沿用既有逻辑，不派第二实现。

4. **授权裁剪在服务端，取消 face 多部署**。
   - 同一服务实例按 token 作用域裁剪 `capabilities` 返回的 `kind` 集合；`market-public` 的独立部署撤下。
   - 替代方案：保留 `FD_OPEN_DATA_FACE` 同镜像三部署。放弃——服务数没有减少，且 three-face 的工具面仍不一致。

5. **写面退出 MCP**。
   - 策略、scope、绑定、导入、爬取触发/取消等 52 个内部工具从 MCP 注册面整体撤下；保留 CLI 与内部 Job 入口。
   - 商业 face 里的 `crawl_request` / `data_flow_*` / `notify` 也退出 MCP；它们的 owner-scoped 写语义改由平台 API/CLI 承接。

6. **一次性切断兼容，不留 shim**。
   - 修改 `data-fetch-plane` spec，删除工具名冻结要求；旧工具名不保留别名，pack 必须改写。
   - 理由：用户明确不考虑历史遗留；兼容 shim 会让六个工具面永远无法闭合。

## Risks / Trade-offs

- [解析器/过滤器语义丢失导致看似合理但错误的数据] → 每条被撤工具先交 golden query 对照测试（旧工具与新工具链逐字段比数据行/来源/单位），测试不过不许撤工具；过滤器校验错误时返回参数错并列出支持项，不静默忽略。
- [旧 pack 调用旧工具名会断] → BREAKING 是有意决定；发布前在 `MCP-REGISTRY.md` 台账标记，并在 `capabilities` 响应里给出迁移映射。
- [垂类 golden query 覆盖不到罕见分支] → 每个 `kind` 至少一条正例 + 一条过滤参数错负例；无真实数据的 kind 用 fixture，禁止用绿测试冒充真实覆盖（遵守 `criterion-must-fire-on-real-data`）。
- [服务撤下造成短时不可用] → 先上六工具面与 golden query，验证通过后再撤旧服务；部署变更可回滚到旧 values/tag。

## Migration Plan

1. 在 `fd-open-data-mcp` 实现六工具注册面与 `capabilities` 自述；保留旧工具在代码里但不注册。
2. 为每条被撤工具写 golden query 对照测试，全部通过。
3. 逐条撤下垂类/内部工具注册，更新 `tool-surface.json`，删除 `tool-surface.public.json` 多 face 声明。
4. 下线 `fd-find-data-business-mcp`、`fd-cn-report` 的 MCP 服务部署；其数据源适配器保留在数据源包中。
5. 更新 `fd-infra-deploy` 的 values、网关路由与 `MCP-REGISTRY.md`；撤下 `market-public` 独立部署。
6. 回滚：恢复旧 values/tag 与工具注册面；数据层与 canonical 数据无需回滚。

## Open Questions

无。scope 由用户明确为「不考虑历史遗留、按最好模式设计、覆盖优先」。
