## ADDED Requirements

### Requirement: 唯一数据 MCP 只暴露六个只读工具

数据 MCP 服务的对外注册面 SHALL 恰好是 `capabilities`、`discover`、`list`、`get`、`read`、`coverage` 六个工具，MUST NOT 注册垂类专属读工具、写工具、爬取控制工具、策略/scope/认证工具。所有数据读 SHALL 经这六个工具进入既有统一取数实现。

#### Scenario: 注册面闭合
- **WHEN** 列举数据 MCP 服务的工具注册表
- **THEN** 工具名集合恰好等于上述六个，不含任何 `flower_*` / `hotel_*` / `restaurant_*` / `yearbook_*` / `policy_*` / `scope_*` 等工具

#### Scenario: 垂类读法不另开工具
- **WHEN** 调用方要读花卉价格序列或年鉴指标
- **THEN** 调用的是同一个 `read(kind, filters, ...)`，`kind` 与 `filters` 决定取数路径，不存在同语义的第二工具

### Requirement: 能力自述驱动调用

`capabilities` SHALL 返回全部可查询的 `kind`、每个 `kind` 的身份字段、支持的过滤器、返回字段与时间粒度；调用方 SHALL 在该自述的指导下构造 `discover` / `list` / `get` / `read` 调用。服务端 SHALL NOT 要求调用方预知垂类工具名或内部概念编号。

#### Scenario: 自述覆盖所有垂类
- **WHEN** 调用 `capabilities`
- **THEN** 响应包含每种数据来源类型的 `kind`、过滤参数与出处说明，且覆盖被撤下的全部垂类工具所对应的数据来源

#### Scenario: 未知过滤参数可判别
- **WHEN** 调用方传入某 `kind` 不支持的过滤器
- **THEN** 返回参数错错误码，并在错误中列出该 `kind` 支持的过滤参数

### Requirement: 统一发现、枚举、详情与取值

`discover` SHALL 以自然语言或名称查找候选数据来源与实体，返回可解析的 `kind` + 身份；`list` SHALL 按 `kind` 与过滤器分页枚举；`get` SHALL 按 `kind` + 身份返回详情；`read` SHALL 按 `kind` + 身份 + 日期窗口或过滤条件返回数据行。四者的响应 SHALL 使用 `data-fetch-plane` 定义的统一信封，联邦源路由与错误码保持一致。

#### Scenario: 从模糊名到数值
- **WHEN** 调用方用 `discover("茅台 close")` 得到候选后，用 `read` 读取该候选
- **THEN** 返回的数据行、来源标注、单位与错误码与旧垂类工具读同一数据时一致

#### Scenario: 过滤器语义不丢
- **WHEN** 调用方用 `list(kind="yearbook_indicator", filters={province, year})` 查询
- **THEN** 服务端按该 `kind` 的过滤语义执行，结果与旧 `yearbook_*` 工具等价，而非退化为全表扫描

### Requirement: 覆盖与新鲜度可见

`coverage` SHALL 返回指定 `kind` / 实体 / 概念的数据覆盖、最新日期、来源数与缺口，且 SHALL 与 `data_stats` / `coverage_report` 共用同一覆盖口径。

#### Scenario: 覆盖回答与面板一致
- **WHEN** 经 `coverage` 查询某概念的覆盖
- **THEN** 返回的逻辑观测点数、最新日期与内部面板 `data_stats` 对同一查询一致

### Requirement: 覆盖等价性可验证

每个被撤下的垂类工具 SHALL 有一条 golden query 对照测试，断言新统一工具链（`discover`/`list` → `read` 或 `coverage`）返回的数据行、来源与单位与该垂类工具在撤下前一致；全部 golden query SHALL 在离线环境可跑，不依赖外部网络。

#### Scenario: 垂类撤下前先证等价
- **WHEN** 某垂类工具即将从注册面撤下
- **THEN** 对应的 golden query 对照测试已存在且通过，否则该工具不得撤下

#### Scenario: 离线可复验
- **WHEN** 在无外部网络环境运行覆盖等价性验证
- **THEN** 全部 golden query 执行完成并逐条给出等价或不等价的结论，不因联网失败跳过

### Requirement: 读面按授权裁剪

对外可见的工具集与数据范围 SHALL 由服务端按调用者的 token 作用域裁剪，MUST NOT 通过同镜像不同部署面实现多套工具注册；调用方无权使用的数据来源 SHALL NOT 出现在 `capabilities` 与 `discover` 结果中。

#### Scenario: 单实例多作用域
- **WHEN** 公开作用域与商业作用域的调用方分别调用 `capabilities`
- **THEN** 两者得到同一组六个工具名，`kind` 集合按各自授权不同，且公开调用方看不到未授权的来源类型

#### Scenario: 不存在第二部署面
- **WHEN** 检查数据 MCP 的部署清单
- **THEN** 不存在仅因工具面不同而拆出的额外服务部署，工具裁剪全在服务端完成
