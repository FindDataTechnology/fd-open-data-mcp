# 自助云采集：crawl_request → crawl_request_status

面向用户的**内置**云采集申请能力。用户不需要会写爬虫、不需要有自己的电脑：
登录后把目标 URL 交给平台，平台先 probe 页面结构，再创建采集申请并交给云端
爬虫运行器按排期抓取；结果按调用者自己的 custody 交付，不写 canonical。
页面是数据表或重复卡片列表时，probe 会自动识别条目容器并给出多行抽取规格
（前 3 行 `preview_rows` 可直接预览），云端一次返回整页列表而不是单条记录。
没有重复列表的详情页等单行页面，也会从唯一的语义字段（标题、价格、时间、主图
等）给出 `suggested_extraction_spec`，不再只抽 `<title>`；表格用
`<thead><tr><td>` 声明表头时同样能识别表头并从数据行开始抽取。
卡片的无 class/id 标签（如 `<h3><a href=...>书名</a></h3>`）会自动补全路径选择器；
嵌套包装层会被子字段去重、不重抽整块聚合文本；`href`/`src` 等相对地址按当前页
URL 绝对化，`preview_rows` 与最终结果一致。卡片图片兼容懒加载与响应式写法
（`data-src`/`data-original`/`data-lazy-src`/`data-url`/`srcset` 首项）；
数据表里含链接的列会自动追加 `<列名>_link`（`col` + `attr=href`）字段。
页面带「下一页」链接（`rel=next`、next 类/id、`aria-label`/`title` 含 next，
或分页容器里的「下一页」/`Next`，兼容 Bootstrap 的 `ul.pagination > li > a`；
无正文链接时回退 `<link rel=next>`）时，probe 还会给出
`suggested_pagination.next_selector`，云端默认最多翻 5 页合并结果（每页安全闸/
robots 复核，行带 `_page`）。相对地址解析遵守页面 `<base href>`；响应未在 HTTP
头声明编码时按 HTML `<meta charset>` 解码（兼容 GBK/GB2312 中文站点）。

## 工具面（默认 consumer 面的一部分）

| 工具 | scope | 说明 |
|------|-------|------|
| `crawl_request(owner_kind?, owner_id?, target_url?, source?, fields?, cadence?, label?, respect_robots?, dry_run?, item_selector?, max_rows?, next_selector?, max_pages?)` | `data:crawl:request` | 只给 `target_url` 即可：先 probe，自动识别表格/重复卡片与下一页链接并生成多行抽取规格后建 `CrawlTask`；`dry_run=True` 只返回 probe 证据与 `preview_rows` 不建任务 |
| `crawl_request_status(owner_kind?, owner_id?, task_id?, limit?, offset?, include_result?)` | `data:crawl:request` | 不传 `task_id` 列自己的申请；传 `task_id` 返回任务详情，并在 `include_result` 时附带 `read_crawl_result` 交付数据（支持分页） |

多行抽取契约：

- `item_selector`：重复条目容器选择器（如 `table.quotes tr`、`div.card`）。
  probe 识别到列表时放在 `probe.suggested_collection.item_selector`，不传时自动采用。
- `fields` 在容器内查找（支持 tag / `.class` / `#id` / 空格后代 / `[attr=val]` /
  `:nth-of-type(n)`）；表格列可写 `{"name": "均价", "col": 1}`，条目自身文本可写
  `{"name": "label", "self": true}`；取属性加 `"attr": "href"`。
- `max_rows` 默认 200、上限 1000。多行模式会跳过全 `<th>` 表头行与全空条目。
- `next_selector`：可选「下一页」链接选择器；probe 识别到分页时放在
  `probe.suggested_pagination.next_selector`，不传时自动采用（仅多行列表）。
- `max_pages` 默认 5、上限 20；每页都重新过安全闸、robots、逐跳重定向复核，
  循环/已访问页自动停止；直到取满 `max_rows` 或没有下一页。结果行会带 `_page`
  （单页不翻页时不加）。后续页失败时保留已取到的行，任务 `outcome=partial`、
  `reason=partial: <原因>`，不静默当成全量成功。

探测口径（与执行面一致）：

- probe 的 HTTP 请求同样使用连接钉 IP（校验过的 `resolved_ips`），防 DNS 重绑定。
- 页面返回 HTTP >= 400 时 probe 返回 `ok=false`、`stage=http`、`reason=http_<status>`，
  不再把 403/404 页面当结构证据继续建任务；`dry_run` 也返回 `probe_failed`。

旧名 `source_probe` / `source_request` / `crawl_tasks` / `crawl_task` /
`crawl_result` / `crawl_run_task` 不再出现在 `tools/list`，只保留兼容派发与
`tool_migrations.py` 映射（`crawl_run_task` 只供 `ops` 面的本地节点执行器）。

## 身份与 owner 绑定

1. **登录委托 grant（内置路径）**：请求携带 delegation grant 时，`grant.sub`
   自动作为申请 owner（默认 `owner_kind=wire`，可用
   `FD_INTAKE_GRANT_OWNER_KIND` 调整）；调用者不用自报身份，`owner_kind` /
   `owner_id` 显式传入时若与 grant 身份不一致会被拒绝。
2. **共享 bearer / 旧部署兼容**：没有 grant 时走既有 `resolve_intake_owner`：
   显式 `owner_kind`/`owner_id` 必须在部署允许集内，或在单 owner 配置下省略。

## 流程

```
crawl_request(target_url="https://example.com/list", cadence="daily")
  1. probe_source(target_url) → 结构证据 + 多行列表建议（suggested_collection /
     preview_rows）+ 分页候选 suggested_pagination，或旧单行字段建议 suggested_extraction_spec
  2. 有结构 → 建 CrawlTask（UTC cron），返回 mode（list/single）/ request_id /
     schedule.human；没有结构 → status="needs_fields"（让用户给字段，不要硬造规则）
     ok=False → probe_failed（带 stage / reason）
  3. crawl_request_status(task_id=...) 跟踪，include_result=True 取回数据
```

- `dry_run=True`：只跑 probe 并返回 `tables` / `field_candidates` /
  `suggested_extraction_spec` / `suggested_collection` / `preview_rows`，不建任务，
  适合先给用户看结构证据与将拿到的数据预览。
- 显式 `source`（已有抽取规格）时跳过 probe 直接建申请；`fields` 可覆盖或补齐
  缺的字段。没有任何结构且没有字段时返回 `needs_fields`。
- `cadence` 接受 `hourly` / `daily` / `weekly` 或 5 段 **UTC** cron；返回里的
  `schedule.human` 已换算为 UTC 与调用者时区（如 `Asia/Shanghai`）两套人话，
  不要把 cron 原样转给用户。
- 目标安全闸沿用：robots / 协议 / 内网地址等由 probe 与目标闸判定；返回
  `status='blocked'` 时零抓取，不要换 URL 硬试。
- 申请只写调用者自己的 custody；不写 canonical、不改共享目录。

## 云端执行

`CrawlTask` 由云平台托管的采集运行器消费：`fd-open-data-crawl-runner`
（同一镜像、独立 Deployment）常驻执行

```
python -m fd_open_data_mcp.localnode run-due --watch --interval-seconds 15 --root /tmp/fd-node
```

每 15 秒扫一次所有 owner 的到期任务（一次性 `submitted` 与周期任务均覆盖），
执行「安全闸 → 抓取抽取 → 写入任务 custody → 落 `crawl_result_rows`」并把任务
状态写成 `delivered` / `failed`。抓取异常或 HTTP 错误会落 `failed`（带
`outcome=fetch_failed` 与 `reason`），一次性任务失败后不会每个周期无限重试；
周期任务到下一个窗口继续重试。用户无需本机在线，`crawl_request_status` 会
直接返回交付结果。云端部署需开启 `FD_MCP_B_TIER_ENABLED=all`（否则新申请会被
`b_tier_disabled` 拒绝）。

本地节点仍可用 `ops` face 的 `crawl_run_task(owner_kind, owner_id, task_id)`
通过 `POST /local/rpc` 做确定性执行（见 `docs/local-node.md`）；消费者面不再
暴露该执行工具。