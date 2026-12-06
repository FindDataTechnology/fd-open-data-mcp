# Unified Data MCP Surface — Tasks

## 1. 六工具注册面

- [x] 1.1 在 `fd_open_data_mcp/server.py` 定义 `capabilities` / `discover` / `list` / `get` / `read` / `coverage` 六个工具，响应统一使用 `data-fetch-plane` 信封
- [x] 1.2 实现 `capabilities` 自述：枚举全部 `kind`、身份字段、过滤器、返回字段、时间粒度；按调用者 token 作用域裁剪可见 `kind`
- [x] 1.3 实现 `discover` / `list` / `get` / `read` / `coverage`，内部调用 `fd_open_data_mcp/core` 的既有读实现，按 `kind` 与 `filters` 路由到对应垂类适配器
- [x] 1.4 过滤器校验：未知 `kind` / 不支持的过滤器返回参数错错误码并列出支持项；不静默忽略

## 2. 覆盖等价性证据

- [x] 2.1 为每条待撤工具写 golden query 对照测试（旧工具 vs 新工具链，逐字段比数据行、来源、单位），正例 + 过滤参数错负例
- [x] 2.2 验证测试可在无外部网络环境运行；无真实数据的 `kind` 用 fixture 并标注，禁止用绿测试冒充真实覆盖
- [ ] 2.3 运行受影响的单文件测试做红绿对照；全量交 CI

## 3. 撤下旧工具面与多 face

- [x] 3.1 从 MCP 注册面撤下全部垂类读工具、52 个内部控制写工具、商业 face 的 `crawl_request` / `data_flow_*` / `notify` 工具
- [x] 3.2 更新 `tool-surface.json` 为六工具声明；删除 `tool-surface.public.json` 与 `FD_OPEN_DATA_FACE` 多 face 逻辑
- [x] 3.3 在 `capabilities` 响应里提供旧工具名 → 新 `kind`/过滤器的迁移映射

## 4. 数据源位置调整

- [ ] 4.1 确认 `fd-find-data-business-mcp` 的年鉴/工资/WB/GTA/法规等读法已有等价的数据源适配器或由 `read` 的 `kind` 路由承接
- [ ] 4.2 确认 `fd-cn-report` 的入口点 CATALOG 注册有效，撤下其独立 MCP server 后数据仍可被 `read` 读取
- [ ] 4.3 法规/裁判文书读法从数据 MCP 面移除；核对识律线服务已承接

## 5. 部署收口

- [ ] 5.1 更新 `fd-infra-deploy` 的 `fd-mcp` values 与镜像 tag；撤下 `fd-find-data-business-mcp`、`fd-cn-report`、`market-public` 的独立 MCP 部署
- [ ] 5.2 更新 MCP 网关路由与 `MCP-REGISTRY.md`：数据线只保留一个在册 server
- [ ] 5.3 出片前跑 `fd-build-channel` 判路；按 `tcr-image-pipeline` / `paas-release` 出片并滚 tag
- [ ] 5.4 上线后跑核心流程 smoke：六工具列举、`capabilities` 覆盖、golden query 抽样、旧工具名确认已撤

## 6. 收尾

- [ ] 6.1 归档 `data-fetch-plane` 兼容要求删除后的 spec delta
- [ ] 6.2 更新包 README / CONTEXT 的工具面说明，去掉多 face 与旧工具名引用
- [ ] 6.3 提交 worktree 分支并推 gitee/main（按单仓发布流程）
