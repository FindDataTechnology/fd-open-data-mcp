# Spec Delta

## Purpose

保证 packs 与 skills 引用的 MCP 数据工具名始终能被当前工具面解析，在工具面破坏性变更时提供可执行的迁移映射与发布前门禁。

## ADDED Requirements

### Requirement: Pack 引用可解析

所有已发布与在途 packs/skills 中的 `mcp__<server>__<tool>` 引用 SHALL 指向当前工具面中实际注册的工具，或指向其声明的承接服务中实际注册的工具；撤下的工具名 MUST NOT 出现在任何 pack/skill 源文件与市场目录描述中。

#### Scenario: 门禁拦截旧工具名
- **WHEN** pack 发布流程扫描到一个引用 `mcp__fd-open-data-mcp__ai_search`（该名已被六工具面撤下）
- **THEN** 发布失败并列出文件、工具名、建议的新调用形式（`discover` + `read`）

#### Scenario: 承接服务引用有效
- **WHEN** pack 把法规读法从 `fd-find-data-business-mcp` 的 `law_read` 改为 `fd-legal-search-mcp` 的对应工具
- **THEN** 门禁解析该工具在承接服务工具面中实际存在，发布继续

### Requirement: 迁移映射机器可读

数据 MCP 的 `capabilities` 响应 SHALL 包含一份旧工具名到新调用形式的映射，每条至少包含：源 server、旧工具名、新工具名、新参数示例（`kind` 与 `filters` 或承接服务工具名）；对无等价新调用的旧工具 MUST 标注"已移除/承接方"。

#### Scenario: Agent 自修复提示
- **WHEN** agent 调用被撤下的旧工具名并收到未知工具错误
- **THEN** 可从 `capabilities` 的映射中查到该旧名对应的 `discover`/`read` 调用示例或承接服务，无需人工查文档

#### Scenario: 映射覆盖全部撤下工具
- **WHEN** 对照 `unified-data-mcp` 撤下的工具清单与 `capabilities` 返回的映射
- **THEN** 每个撤下工具都有映射条目，包括归识律线的法规/裁判文书类

### Requirement: 无承接方不迁移

对撤下 server 的专有工具，若六工具面与承接服务均无等价能力，则该工具的 pack 引用 SHALL NOT 被盲改为"看起来合理"的新调用；迁移 MUST 暂停并上报缺口。

#### Scenario: 财报抽取工具无等价 kind
- **WHEN** 核对发现 `fd-cn-report` 的 `extract_section` 无对应 `kind` 或数据源适配器
- **THEN** 引用该工具的 pack 保持旧引用并在迁移清单中标记"待承接"，不得发布一个指向不存在能力的假引用

### Requirement: 市场目录与源同步

pack 市场目录（`market-catalog.json`、`market-catalog-skills.json`）中数据 MCP server 的描述 SHALL 与当前工具面口径一致，说明工具面名称与数量；已生成的历史 snapshot 不要求回填。

#### Scenario: 目录描述不谎报
- **WHEN** 检查市场目录中 `fd-open-data-mcp` / `market-public` 条目
- **THEN** 描述不再宣称旧工具数量或多 face 部署，指向六工具面或说明已合并入单一服务
