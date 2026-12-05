"""旧工具名 → 六工具面 / 承接服务的迁移映射（migrate-packs-to-unified-data-mcp）。

四张源表的撤下清单来自各仓 tool-surface.json；六工具面已承接的走 kind+filters，
无等价能力的标注承接方或待承接，禁止用假调用替代。
"""
from __future__ import annotations

# 无等价新调用、必须暂停迁移并上报的旧工具（spec: 无承接方不迁移）。
PAUSED = frozenset({
    # 财报/公告正文、监管与互动原文：无 kind，read() 不能代替文档抽取。
    "extract_section", "get_filing", "get_section", "list_filings",
    "get_financial_statements", "get_sse_interaction", "get_szse_interaction",
    "list_report_types", "get_special_report", "get_csrc_ipo_review",
    "get_csrc_merger_review", "list_csrc_enforcement", "list_csrc_filings",
    # 覆盖数字口径不同：registry_coverage 按注册边界计数，coverage() 按观测计数。
    "registry_coverage",
})

# source -> {old tool: entry}
# entry: target=None 表示本服务六工具面；target 为承接服务名。
# status="paused" 的条目 example 为 None，禁用作假引用。
MIGRATIONS: dict[str, dict[str, dict[str, str | None]]] = {
    "fd-open-data-mcp": {
        "ai_search": {"target": None, "tool": "discover", "example": 'discover(query="<自然语言>")', "note": "语义检索统一走 discover", "status": "ok"},
        "semantic_search_unified": {"target": None, "tool": "discover", "example": 'discover(query="<自然语言>")', "note": "语义检索统一走 discover", "status": "ok"},
        "list_concepts": {"target": None, "tool": "list", "example": 'list(kind="concept", filters={...})', "note": "概念列表走 list", "status": "ok"},
        "list_entities": {"target": None, "tool": "list", "example": 'list(kind="entity", filters={...})', "note": "实体列表走 list", "status": "ok"},
        "list_registry_entries": {"target": None, "tool": "list", "example": 'list(kind="observation", filters={"concept_id": <id>})', "note": "注册表条目按观测 kind 读", "status": "ok"},
        "get_entity": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "600519"})', "note": "实体详情走 get", "status": "ok"},
        "resolve_entity": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"name": "<名称>"})', "note": "实体解析走 get", "status": "ok"},
        "read": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={"concept_id": <id>, "entity_type": "stock", "entity_id": <id>}, filters={"start": ..., "end": ...})', "note": "点读改区间读，取数实现不变", "status": "ok"},
        "read_series": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={"concept_id": <id>, "entity_type": "stock", "entity_id": <id>}, filters={"start": ..., "end": ...})', "note": "区间读走 read", "status": "ok"},
        "coverage_report": {"target": None, "tool": "coverage", "example": 'coverage(kind="observation", identity={...})', "note": "覆盖报告走 coverage", "status": "ok"},
        "data_stats": {"target": None, "tool": "coverage", "example": 'coverage(kind="concept", filters={...})', "note": "覆盖口径与 data_stats 共用", "status": "ok"},
        "list_relationships": {"target": None, "tool": "list", "example": 'list(kind="entity", filters={...})', "note": "关系按实体 kind 读", "status": "ok"},
        "restaurant_company_events": {"target": None, "tool": "list", "example": 'list(kind="restaurant", filters={"entity_type": "chain", "code": "<code>"})', "note": "企业事件以实体元数据呈现", "status": "ok"},
    },
    "fd-find-data-business-mcp": {
        "ai_search": {"target": None, "tool": "discover", "example": 'discover(query="<自然语言>")', "note": "语义检索统一走 discover", "status": "ok"},
        "list_concepts": {"target": None, "tool": "list", "example": 'list(kind="concept", filters={...})', "note": "概念列表走 list", "status": "ok"},
        "read": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "观测读取走 read", "status": "ok"},
        "read_range": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...}, filters={"start": ..., "end": ...})', "note": "区间读取走 read", "status": "ok"},
        "graph_search": {"target": None, "tool": "discover", "example": 'discover(query="<自然语言>")', "note": "图关系发现走 discover", "status": "ok"},
        "registry_coverage": {"target": None, "tool": None, "example": None, "note": "注册边界覆盖口径与 coverage() 观测口径不同，暂停迁移", "status": "paused"},
        "indicator_series_read": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "观测读取走 read", "status": "ok"},
        "yearbook_read": {"target": None, "tool": "read", "example": 'read(kind="yearbook_indicator", identity={"indicator_id": <id>}, filters={"year": <年>})', "note": "年鉴读数走 read", "status": "ok"},
        "yearbook_search_indicators": {"target": None, "tool": "list", "example": 'list(kind="yearbook_indicator", filters={"province": "<省>"})', "note": "年鉴指标列表走 list", "status": "ok"},
        "yearbook_regions": {"target": None, "tool": "list", "example": 'list(kind="yearbook_indicator", filters={})', "note": "地域枚举从 yearbook 指标列表读", "status": "ok"},
        "wb_read": {"target": None, "tool": "read", "example": 'read(kind="wb_indicator", identity={"indicator_code": "<code>"}, filters={"country": "<ISO>"})', "note": "世行读数走 read", "status": "ok"},
        "wb_search_indicators": {"target": None, "tool": "list", "example": 'list(kind="wb_indicator", filters={"country": "<ISO>"})', "note": "世行指标列表走 list", "status": "ok"},
        "gta_read": {"target": None, "tool": "read", "example": 'read(kind="gta_variable", identity={"variable_code": "<code>"}, filters={"firm_id": "<id>"})', "note": "GTA 读数走 read", "status": "ok"},
        "gta_search_variables": {"target": None, "tool": "list", "example": 'list(kind="gta_variable", filters={"country": "<ISO>"})', "note": "GTA 变量列表走 list", "status": "ok"},
        "city_read": {"target": None, "tool": "read", "example": 'read(kind="city_variable", identity={"variable_code": "<code>"}, filters={"city": "<城市>"})', "note": "城市变量读数走 read", "status": "ok"},
        "city_search_variables": {"target": None, "tool": "list", "example": 'list(kind="city_variable", filters={"city": "<城市>"})', "note": "城市变量列表走 list", "status": "ok"},
        "law_search": {"target": "fd-legal-search-mcp", "tool": "law_search", "example": 'mcp__fd-legal-search-mcp__law_search(query="<检索词>")', "note": "法规归识律线", "status": "ok"},
        "law_read": {"target": "fd-legal-search-mcp", "tool": "law_read", "example": 'mcp__fd-legal-search-mcp__law_read(...)', "note": "法规归识律线", "status": "ok"},
        "legal_docs_search": {"target": "fd-legal-search-mcp", "tool": "legal_docs_search", "example": 'mcp__fd-legal-search-mcp__legal_docs_search(...)', "note": "法规文档归识律线", "status": "ok"},
        "legal_docs_read": {"target": "fd-legal-search-mcp", "tool": "legal_docs_read", "example": 'mcp__fd-legal-search-mcp__legal_docs_read(...)', "note": "法规文档归识律线", "status": "ok"},
        "ia35_company_search": {"target": None, "tool": "list", "example": 'list(kind="restaurant", filters={"entity_type": "company", "name": "<名称>"})', "note": "工商名录按实体 kind 列示", "status": "ok"},
        "ia35_reg_counts_read": {"target": None, "tool": "read", "example": 'read(kind="restaurant", identity={...})', "note": "工商注册计数为实体元数据", "status": "ok"},
    },
    "fd-cn-report": {
        "get_nbs_stat": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={"concept_id": <id>, "entity_type": "country", "entity_id": <id>})', "note": "NBS 标准月度统计已进统一观测面", "status": "ok"},
        "list_ministries": {"target": None, "tool": "list", "example": 'list(kind="entity", filters={"entity_type": "organization"})', "note": "部委名录按组织实体列示", "status": "ok"},
        "get_ministry_stat": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "部委统计按观测读取", "status": "ok"},
        "get_company": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "600519"})', "note": "实体详情走 get", "status": "ok"},
        "get_hk_company": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "<HK code>"})', "note": "港交所公司走实体 get", "status": "ok"},
        "get_sse_company": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "<SSE code>"})', "note": "上交所公司走实体 get", "status": "ok"},
        "get_szse_company": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "<SZSE code>"})', "note": "深交所公司走实体 get", "status": "ok"},
        "get_bse_company": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"entity_type": "stock", "code": "<BSE code>"})', "note": "北交所公司走实体 get", "status": "ok"},
        "get_financials": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...}, filters={"start": ..., "end": ...})', "note": "结构化三表科目按概念观测读取", "status": "ok"},
        "get_financial_statements": {"target": None, "tool": None, "example": None, "note": "报表正文无等价 kind，暂停迁移", "status": "paused"},
        "get_hk_financials": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "观测读取走 read", "status": "ok"},
        "get_sse_interaction": {"target": None, "tool": None, "example": None, "note": "互动原文无等价 kind，暂停迁移", "status": "paused"},
        "get_szse_interaction": {"target": None, "tool": None, "example": None, "note": "互动原文无等价 kind，暂停迁移", "status": "paused"},
        "list_indicators": {"target": None, "tool": "list", "example": 'list(kind="concept", filters={"entity_type": "stock"})', "note": "规则集按概念列示", "status": "ok"},
        "get_indicator": {"target": None, "tool": "get", "example": 'get(kind="concept", identity={"concept_id": <id>})', "note": "指标定义走 get", "status": "ok"},
        "extract_indicators": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "批量抽取由统一观测面读取", "status": "ok"},
        "extract_indicators_by_position": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "观测读取走 read", "status": "ok"},
        "search_reports": {"target": None, "tool": "discover", "example": 'discover(query="<检索词>")', "note": "研报语义检索走 discover", "status": "ok"},
        "list_report_types": {"target": None, "tool": None, "example": None, "note": "报告类型枚举无等价 kind，暂停迁移", "status": "paused"},
        "get_special_report": {"target": None, "tool": None, "example": None, "note": "专题报告正文无等价 kind，暂停迁移", "status": "paused"},
        "get_csrc_ipo_review": {"target": None, "tool": None, "example": None, "note": "审核进度无等价 kind，暂停迁移", "status": "paused"},
        "get_csrc_merger_review": {"target": None, "tool": None, "example": None, "note": "审核进度无等价 kind，暂停迁移", "status": "paused"},
        "list_csrc_enforcement": {"target": None, "tool": None, "example": None, "note": "监管处罚无等价 kind，暂停迁移", "status": "paused"},
        "list_csrc_filings": {"target": None, "tool": None, "example": None, "note": "申报文件无等价 kind，暂停迁移", "status": "paused"},
        "get_filing": {"target": None, "tool": None, "example": None, "note": "公告原文无等价 kind，暂停迁移", "status": "paused"},
        "get_section": {"target": None, "tool": None, "example": None, "note": "公告章节原文无等价 kind，暂停迁移", "status": "paused"},
        "extract_section": {"target": None, "tool": None, "example": None, "note": "公告章节原文无等价 kind，暂停迁移", "status": "paused"},
        "list_filings": {"target": None, "tool": None, "example": None, "note": "公告列表无等价 kind，暂停迁移", "status": "paused"},
    },
    "market-public": {
        "list_concepts": {"target": None, "tool": "list", "example": 'list(kind="concept", filters={...})', "note": "公开可见性由 scope 裁剪", "status": "ok"},
        "list_entities": {"target": None, "tool": "list", "example": 'list(kind="entity", filters={...})', "note": "实体列表走 list", "status": "ok"},
        "resolve_entity": {"target": None, "tool": "get", "example": 'get(kind="entity", identity={"name": "<名称>"})', "note": "实体解析走 get", "status": "ok"},
        "read": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...})', "note": "观测读取走 read", "status": "ok"},
        "read_series": {"target": None, "tool": "read", "example": 'read(kind="observation", identity={...}, filters={"start": ..., "end": ...})', "note": "区间读取走 read", "status": "ok"},
    },
}


def retired_tool_names() -> dict[str, list[str]]:
    """按 server 返回全部撤下工具名（供 capabilities / 门禁共用）。"""
    return {server: sorted(tools) for server, tools in MIGRATIONS.items()}


def migration_entry(server: str, tool: str) -> dict | None:
    return MIGRATIONS.get(server, {}).get(tool)
