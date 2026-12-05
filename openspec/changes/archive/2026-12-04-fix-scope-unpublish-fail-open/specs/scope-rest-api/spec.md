## MODIFIED Requirements

### Requirement: 指标发布端点

服务 SHALL 提供 `POST /indicators/publish` 与 `POST /indicators/unpublish`
（body `{indicator_codes}`）：分别把 registry_entries 对应 semantic_code 的
verified 审核旗置 true/false（publish=转公共可读，unpublish=回归私有）；响应
含 `updated` 计数与 `unknown` 清单，未知 code 不拒整批、逐个如实上报。

数据库错误（表不存在、连接失败等）MUST NOT 被吞成 200 + `updated=0` +
`unknown`：publish/unpublish 未落实时 REST 面 SHALL 返回 5xx
`{"error": "storage_unavailable", "detail": ...}`，且响应体 MUST NOT 含
`updated`/`unknown`（避免被读成「code 不存在」或「已撤回」）。

#### Scenario: 发布翻旗

- **WHEN** 对一个 verified=false 的 registry 行 publish 其 semantic_code
- **THEN** 该行 verified=true，响应 updated=1、unknown=[]

#### Scenario: 未知 code 如实

- **WHEN** publish 混入不存在的 semantic_code
- **THEN** 已知照常翻旗，unknown 列出该 code，不报错不虚构

#### Scenario: 撤回遇数据库错误

- **WHEN** unpublish 时 registry_entries 不可用（DB 错误）
- **THEN** 响应 503 `storage_unavailable`，不含 updated/unknown
- **AND** 不声称已撤回
