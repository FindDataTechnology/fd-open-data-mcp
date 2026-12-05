"""fd-open-data-mcp FastMCP server.

Exposes the unified data MCP surface: capabilities, discover, list, get, read, coverage.
All legacy vertical/control tools removed (99 tools → 6 tools).
Legacy control/write tools remain available via CLI and internal Jobs.

Entry: ``python -m fd_open_data_mcp.server``  (FastMCP, stdio transport)
       ``fd-open-data-mcp serve``
"""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone

from fastmcp import FastMCP

from fd_open_data_mcp import engines, wellknown
from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.search_cache import cached_search

mcp = FastMCP(
    name="fd-open-data-mcp",
    instructions=(
        "Financial & economic data server. Call the FEWEST tools that answer the question; "
        "do not fan out search tools in parallel (they overlap and return duplicate data).\n"
        "• Known entity code (ticker AAPL, country code CN) -> get_entity(type, code). "
        "Do not use search tools when the code is already known.\n"
        "• Fuzzy / natural-language discovery ('concepts about X', 'Asian inflation') -> "
        "discover. Call it ONCE to find candidate kinds and identities.\n"
        "• List entities/concepts/indicators -> list(kind, filters).\n"
        "• Get a single item by identity -> get(kind, identity).\n"
        "• Read data observations -> read(kind, identity, filters).\n"
        "• Coverage/freshness info -> coverage(kind, identity, filters).\n"
        "• See all queryable kinds and their filters -> capabilities.\n"
    ),
)

# ── 线自描述端点（converge-line-identity-and-keys 1.4）────────────────────────
# 公开、免鉴权、零网络；原样回吐仓根 line-manifest.json。路由与豁免是两处落点：
# 只挂路由不加豁免，配了 MCP_BEARER_TOKEN 的线仍会对匿名发现请求回 401。
# 路径字面量只在 wellknown 里出现一次，这里引用它，不复制第二份。
wellknown.register(mcp)

#: 共享令牌门必须放行的精确路径。**不含 /mcp**——门本身没有被这条豁免削弱。
EXEMPT_PATHS = (wellknown.WELL_KNOWN_PATH,)

# NOTE: All legacy tool registrations (policy, platform, intake, dataflow, visibility,
# coverage, auth, restaurant, hotel, flower, cnreport_rules, vertical read tools)
# have been REMOVED. They are replaced by the six unified surface tools:
# capabilities, discover, list, get, read, coverage.
# The legacy control/write tools remain available via CLI and internal Jobs.


def _session():
    return get_database().get_session()


# ─── Unified Data MCP Surface ─────────────────────────────────────────────────
# These six tools replace the entire legacy surface (99 tools → 6 tools).
# All vertical read tools (flower_*, hotel_*, restaurant_*, yearbook_*, wb_*,
# gta_*, city_*, law_*, wenshu_*, ia35_*, etc.) are removed.
# All control/write tools (policy_*, scope_*, platform_*, crawl_*, data_flow_*,
# notify, auth_*, import_*, seed_*, propose_*, confirm_*, review_*, update_*,
# add_*, rank_*, fetch, plan_crawl, generate_refresh_schedules, list_schedules,
# run_schedule, enumerate_wbgapi_indicators, register_discovered,
# list_cnreport_rules) are removed.
# They remain available via CLI and internal Jobs.

@mcp.tool(annotations=annotations_for("capabilities"))
def capabilities(scope: str | None = None) -> dict:
    """Return the complete capability catalog for this data MCP.

    Lists every queryable `kind`, its identity fields, supported filters,
    return fields, time granularity, and whether it requires authorization.
    The `scope` parameter (caller's token scope) filters which kinds are visible.

    Returns:
        {
            "kinds": [
                {
                    "kind": "concept",           # stable kind identifier
                    "label": "Ontology Concept",  # human-readable label
                    "identity_fields": ["concept_id", "code", "entity_type", "measure", "unit", "frequency"],
                    "filters": [                 # supported filter parameters
                        {"name": "code", "type": "string", "required": false, "description": "Concept code (e.g., price.close)"},
                        {"name": "entity_type", "type": "string", "required": false, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                        {"name": "measure", "type": "string", "required": false},
                        {"name": "unit", "type": "string", "required": false},
                        {"name": "frequency", "type": "string", "required": false, "enum": ["daily", "weekly", "monthly", "quarterly", "yearly", "irregular"]},
                    ],
                    "returns": ["concept_id", "code", "label", "entity_type", "measure", "unit", "frequency", "description", "deprecated"],
                    "granularity": "point",
                    "authorization": "public",    # "public" | "commercial" | "internal"
                    "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
                },
                ...
            ]
        }
    """
    import os

    # Determine caller's authorization tier from scope or env
    authorization_map = {
        "public": "public",
        "commercial": "commercial",
        "internal": "internal",
    }
    caller_auth = "public"  # default
    if scope and scope in authorization_map:
        caller_auth = authorization_map[scope]

    all_kinds = [
        {
            "kind": "concept",
            "label": "Ontology Concept",
            "identity_fields": ["concept_id", "code", "entity_type", "measure", "unit", "frequency"],
            "filters": [
                {"name": "code", "type": "string", "required": False, "description": "Concept code (e.g., price.close)"},
                {"name": "entity_type", "type": "string", "required": False, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "measure", "type": "string", "required": False},
                {"name": "unit", "type": "string", "required": False},
                {"name": "frequency", "type": "string", "required": False, "enum": ["daily", "weekly", "monthly", "quarterly", "yearly", "irregular"]},
            ],
            "returns": ["concept_id", "code", "label", "entity_type", "measure", "unit", "frequency", "description", "deprecated"],
            "granularity": "point",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
        },
        {
            "kind": "entity",
            "label": "Entity",
            "identity_fields": ["entity_type", "entity_id", "code"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "code", "type": "string", "required": False, "description": "Canonical code (ticker, ISO, etc.)"},
                {"name": "name", "type": "string", "required": False, "description": "Fuzzy name match"},
            ],
            "returns": ["entity_type", "entity_id", "code", "name_en", "name_zh", "metadata"],
            "granularity": "point",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "cn_report", "cn_gov", "internal"],
        },
        {
            "kind": "observation",
            "label": "Data Observation",
            "identity_fields": ["concept_id", "entity_type", "entity_id"],
            "filters": [
                {"name": "concept_id", "type": "integer", "required": True, "description": "Ontology concept ID"},
                {"name": "entity_type", "type": "string", "required": True, "enum": ["stock", "country", "city", "industry", "fund", "segment", "organization", "person", "trial"]},
                {"name": "entity_id", "type": "integer", "required": True, "description": "Entity internal ID"},
                {"name": "start", "type": "string", "required": False, "description": "Start date (ISO)"},
                {"name": "end", "type": "string", "required": False, "description": "End date (ISO)"},
                {"name": "source", "type": "string", "required": False, "description": "Force specific source (bypass ranking)"},
                {"name": "fill_gaps", "type": "boolean", "required": False, "default": True, "description": "Attempt upstream gap fill"},
            ],
            "returns": ["concept_id", "entity_type", "entity_id", "date", "value", "unit", "source_used", "granularity"],
            "granularity": "series",
            "authorization": "public",
            "source_types": ["akshare", "yfinance", "polygon", "edgar", "wbgapi", "cn_report", "cn_gov", "datacommons", "cn_wage", "internal"],
        },
        {
            "kind": "yearbook_indicator",
            "label": "Yearbook Indicator",
            "identity_fields": ["indicator_id", "code", "name", "unit", "frequency"],
            "filters": [
                {"name": "province", "type": "string", "required": False, "description": "Province name or code"},
                {"name": "year", "type": "integer", "required": False, "description": "Year"},
                {"name": "indicator_code", "type": "string", "required": False, "description": "Indicator code"},
            ],
            "returns": ["indicator_id", "code", "name", "unit", "frequency", "province", "year", "value"],
            "granularity": "series",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "city_wage",
            "label": "City Wage",
            "identity_fields": ["city_code", "year"],
            "filters": [
                {"name": "province", "type": "string", "required": True, "description": "Province name"},
                {"name": "year", "type": "integer", "required": True, "description": "Year"},
            ],
            "returns": ["city_code", "city_name", "province", "year", "avg_wage", "unit"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "wb_indicator",
            "label": "World Bank Indicator",
            "identity_fields": ["indicator_id", "code", "name", "unit", "frequency"],
            "filters": [
                {"name": "country", "type": "string", "required": False, "description": "Country code (ISO)"},
                {"name": "indicator_code", "type": "string", "required": False, "description": "WB indicator code"},
            ],
            "returns": ["indicator_id", "code", "name", "unit", "frequency", "country", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["wbgapi"],
        },
        {
            "kind": "gta_variable",
            "label": "GTA Variable",
            "identity_fields": ["variable_id", "code", "name", "unit"],
            "filters": [
                {"name": "country", "type": "string", "required": False, "description": "Country code (ISO)"},
                {"name": "variable_code", "type": "string", "required": False, "description": "GTA variable code"},
            ],
            "returns": ["variable_id", "code", "name", "unit", "country", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["gta"],
        },
        {
            "kind": "city_variable",
            "label": "City Variable",
            "identity_fields": ["variable_id", "code", "name", "unit"],
            "filters": [
                {"name": "city", "type": "string", "required": False, "description": "City name or code"},
                {"name": "variable_code", "type": "string", "required": False, "description": "Variable code"},
            ],
            "returns": ["variable_id", "code", "name", "unit", "city", "year", "value"],
            "granularity": "yearly",
            "authorization": "commercial",
            "source_types": ["cn_gov"],
        },
        {
            "kind": "restaurant",
            "label": "Restaurant Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["chain", "brand", "store"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
        {
            "kind": "hotel",
            "label": "Hotel Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["chain", "brand", "store"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
        {
            "kind": "flower",
            "label": "Flower Data",
            "identity_fields": ["entity_id", "code", "name"],
            "filters": [
                {"name": "entity_type", "type": "string", "required": False, "enum": ["auction", "variety", "company"]},
                {"name": "code", "type": "string", "required": False},
                {"name": "name", "type": "string", "required": False},
            ],
            "returns": ["entity_id", "code", "name", "entity_type", "metadata"],
            "granularity": "point",
            "authorization": "commercial",
            "source_types": ["cn_report"],
        },
    ]

    # Filter by caller's authorization
    visible_kinds = [k for k in all_kinds if _auth_allows(caller_auth, k["authorization"])]

    from fd_open_data_mcp.tool_migrations import retired_tool_names

    return {"kinds": visible_kinds, "migration_map": retired_tool_names()}


def _auth_allows(caller: str, required: str) -> bool:
    """Check if caller's auth tier satisfies required tier."""
    order = {"public": 0, "commercial": 1, "internal": 2}
    return order.get(caller, 0) >= order.get(required, 2)


@mcp.tool(annotations=annotations_for("discover"))
def discover(
    query: str,
    kind: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Discover candidate kinds and entities by natural-language query.

    Args:
        query: Natural language query (e.g., "茅台 close price", "GDP of China")
        kind: Optional kind filter (e.g., "concept", "entity", "observation", "yearbook_indicator")
        limit: Maximum results (default 20)
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "matches": [
                {"kind": "concept", "identity": {"concept_id": 123, "code": "price.close", ...}, "score": 0.95},
                {"kind": "entity", "identity": {"entity_type": "stock", "entity_id": 456, "code": "600519"}, "score": 0.92},
            ]
        }
    """
    from fd_open_data_mcp import ai_search as _ai_search_mod
    from fd_open_data_mcp.unified_surface import capabilities_kinds

    s = _session()
    try:
        allowed = {k["kind"] for k in capabilities_kinds(scope)}
        hits = _ai_search_mod.ai_search(
            query=query, entity_type=None, limit=limit, include_values=False,
        )
        if isinstance(hits, dict) and hits.get("error"):
            return {"query": query, "kind_filter": kind, "matches": [], "error": hits["error"]}

        matches = []
        # concepts from ai_search -> kind=concept
        for r in (hits.get("concepts", []) if isinstance(hits, dict) else []):
            if "concept" not in allowed or (kind and kind != "concept"):
                continue
            matches.append({
                "kind": "concept",
                "identity": {kk: r[kk] for kk in ("concept_id", "code", "entity_type", "unit", "frequency") if kk in r},
                "score": r.get("score", 0.0),
                "label": r.get("label", r.get("name_zh", r.get("name_en", ""))),
            })
        # entities from ai_search -> kind=entity
        for r in (hits.get("entities", []) if isinstance(hits, dict) else []):
            if "entity" not in allowed or (kind and kind != "entity"):
                continue
            matches.append({
                "kind": "entity",
                "identity": {kk: r[kk] for kk in ("entity_type", "entity_id", "code") if kk in r},
                "score": r.get("score", 0.0),
                "label": r.get("label", r.get("name_zh", r.get("name_en", ""))),
            })
        return {"query": query, "kind_filter": kind, "matches": matches[:limit]}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("list"))
def list(
    kind: str,
    filters: dict | None = None,
    limit: int = 100,
    cursor: str | None = None,
    scope: str | None = None,
) -> dict:
    """List entities/concepts/indicators of a given kind with filters.

    Args:
        kind: One of the kinds from capabilities (e.g., "concept", "entity", "yearbook_indicator", "city_wage", "wb_indicator", "gta_variable", "city_variable", "restaurant", "hotel", "flower")
        filters: Dict of filter_name -> value (validated against capabilities for this kind)
        limit: Page size (default 100)
        cursor: Pagination cursor (opaque string from previous response)
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "kind": "concept",
            "items": [...],
            "next_cursor": "opaque" | null,
            "total": 1234
        }
    """
    # Validate kind exists
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {
            "error": "unknown_kind",
            "kind": kind,
            "available_kinds": [k["kind"] for k in caps["kinds"]],
        }

    # Validate filters
    if filters:
        allowed = {f["name"] for f in kind_def["filters"]}
        invalid = set(filters.keys()) - allowed
        if invalid:
            return {
                "error": "invalid_filter",
                "kind": kind,
                "invalid_filters": sorted(invalid),
                "allowed_filters": sorted(allowed),
            }

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, Entity
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS

        offset = int(cursor or 0)
        if kind == "concept":
            q = s.query(Concept).filter(Concept.deprecated.is_(False))
            if filters and filters.get("code"):
                q = q.filter(Concept.code.like(f"%{filters['code']}%"))
            if filters and filters.get("entity_type"):
                q = q.filter(Concept.entity_type == filters["entity_type"])
            rows = q.order_by(Concept.id).offset(offset).limit(limit + 1).all()
            items = [{"concept_id": c.id, "code": c.code, "entity_type": c.entity_type,
                      "name_en": c.name_en, "name_zh": c.name_zh, "unit": c.unit,
                      "frequency": c.frequency, "deprecated": c.deprecated} for c in rows[:limit]]
        elif kind == "entity":
            q = s.query(Entity)
            if filters and filters.get("entity_type"):
                q = q.filter(Entity.entity_type == filters["entity_type"])
            if filters and filters.get("code"):
                q = q.filter(Entity.code == filters["code"])
            if filters and filters.get("name"):
                q = q.filter(Entity.name_zh.like(f"%{filters['name']}%"))
            rows = q.order_by(Entity.id).offset(offset).limit(limit + 1).all()
            items = [{"entity_type": e.entity_type, "entity_id": e.id, "code": e.code,
                      "name_en": e.name_en, "name_zh": e.name_zh} for e in rows[:limit]]
        else:
            prefix = KIND_CONCEPTS[kind][0]
            q = s.query(Concept).filter(Concept.deprecated.is_(False),
                                        Concept.code.like(prefix + "%"))
            rows = q.order_by(Concept.id).offset(offset).limit(limit + 1).all()
            items = [{"concept_id": c.id, "concept_code": c.code,
                      "entity_type": c.entity_type, "unit": c.unit,
                      "frequency": c.frequency} for c in rows[:limit]]
        truncated = len(rows) > limit
        return {"kind": kind, "items": items,
                "next_cursor": str(offset + limit) if truncated else None, "total": len(items)}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("get"))
def get(
    kind: str,
    identity: dict,
    scope: str | None = None,
) -> dict:
    """Get a single entity/concept/indicator by its identity fields.

    Args:
        kind: One of the kinds from capabilities
        identity: Dict with the identity_fields for this kind (e.g., {"concept_id": 123} or {"entity_type": "stock", "code": "600519"})
        scope: Caller's token scope for authorization filtering

    Returns:
        The full record for the identified item, or error if not found.
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    # Validate identity contains required fields
    required = [f["name"] for f in kind_def["identity_fields"] if f.get("required", False)]
    missing = [f for f in required if f not in identity]
    if missing:
        return {"error": "missing_identity_field", "kind": kind, "missing": missing}

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, Entity
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS

        if kind == "concept":
            cid = identity.get("concept_id")
            row = s.get(Concept, cid) if cid else None
            if row is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            return {"kind": kind, "identity": identity,
                    "data": {"concept_id": row.id, "code": row.code,
                             "entity_type": row.entity_type, "name_en": row.name_en,
                             "name_zh": row.name_zh, "unit": row.unit,
                             "frequency": row.frequency, "deprecated": row.deprecated}}
        if kind == "entity":
            eid = identity.get("entity_id")
            row = s.get(Entity, eid) if eid else None
            if row is None:
                return {"error": "not_found", "kind": kind, "identity": identity}
            return {"kind": kind, "identity": identity,
                    "data": {"entity_type": row.entity_type, "entity_id": row.id,
                             "code": row.code, "name_en": row.name_en,
                             "name_zh": row.name_zh, "metadata": row.metadata}}
        prefix = KIND_CONCEPTS[kind][0]
        code = identity.get("concept_code") or identity.get("code")
        q = s.query(Concept).filter(Concept.deprecated.is_(False), Concept.code.like(prefix + "%"))
        if code:
            full = code if code.startswith(prefix) else prefix + code
            q = q.filter(Concept.code == full)
        row = q.first()
        if row is None:
            return {"error": "not_found", "kind": kind, "identity": identity}
        return {"kind": kind, "identity": identity,
                "data": {"concept_id": row.id, "concept_code": row.code,
                         "entity_type": row.entity_type, "unit": row.unit,
                         "frequency": row.frequency}}
    finally:
        s.close()


@mcp.tool(annotations=annotations_for("read"))
def read(
    kind: str,
    identity: dict,
    filters: dict | None = None,
    scope: str | None = None,
) -> dict:
    """Read data observations for a given kind and identity.

    This is the MAIN data retrieval tool. All vertical read tools (flower_*,
    hotel_*, restaurant_*, yearbook_*, wb_*, gta_*, city_*, etc.) route here.

    Args:
        kind: One of the kinds from capabilities (must support granularity "series")
        identity: Identity fields for the kind (e.g., {"concept_id": 123, "entity_type": "stock", "entity_id": 456})
        filters: Additional filters (e.g., {"start": "2024-01-01", "end": "2024-12-31", "source": "akshare", "fill_gaps": true})
        scope: Caller's token scope for authorization filtering

    Returns:
        Unified data-fetch-plane envelope:
        {
            "provider": "akshare" | "mixed" | ...,
            "warnings": [{"code": "fell_back_from_ranked", "from": "akshare", "to": "yfinance", ...}],
            "metadata": {"as_of": "...", "coverage_gaps": [...]},
            "concept_id": ..., "entity_type": ..., "entity_id": ...,
            "points": [{"date": "2024-01-01", "value": 123.45, "unit": "CNY", "source_used": "akshare", "granularity": "daily"}]
        }
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    # For observation kind, delegate to the core read implementation
    if kind == "observation":
        # Use the existing dispatch_read from core
        from fd_open_data_mcp.fetch.dispatch import read as dispatch_read
        from fd_open_data_mcp.db import get_database

        s = get_database().get_session()
        try:
            concept_id = identity.get("concept_id")
            entity_type = identity.get("entity_type")
            entity_id = identity.get("entity_id")
            start = filters.get("start") if filters else None
            end = filters.get("end") if filters else None
            source = filters.get("source") if filters else None
            fill_gaps = filters.get("fill_gaps", True) if filters else True

            if not all([concept_id, entity_type, entity_id]):
                return {"error": "missing_identity_field", "kind": kind, "required": ["concept_id", "entity_type", "entity_id"]}

            return dispatch_read(s, concept_id, entity_type, entity_id, start, end, source=source, fill_gaps=fill_gaps)
        finally:
            s.close()

    # For vertical kinds, resolve to canonical concepts and use the same
    # observation store + dispatch path as `observation`.
    from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity, _num

    s = _session()
    try:
        resolved = resolve_kind_identity(s, kind, identity, filters)
        if "error" in resolved:
            return {**resolved, "kind": kind}
        concept_id = resolved["concept_id"]
        entity_type = resolved["entity_type"]
        entity_id = resolved["entity_id"]

        dates = []
        if filters and filters.get("start"):
            dates.append(filters["start"])
        if filters and filters.get("end"):
            dates.append(filters["end"])
        if not dates:
            from datetime import date, timedelta
            today = date.today()
            dates = [(today - timedelta(days=365)).isoformat(), today.isoformat()]

        from fd_open_data_mcp.fetch.cache import read_cache_range
        rows = read_cache_range(s, concept_id, entity_type, entity_id, dates[0], dates[-1])
        points = [{"date": r.date, "value": _num(r.value), "unit": r.unit,
                   "source_used": r.source_used, "granularity": getattr(r, "granularity", None) or KIND_CONCEPTS[kind][2]}
                  for r in rows]
        out = {"kind": kind, "identity": identity, "filters": filters,
               "count": len(points), "points": points,
               "provider": points[0]["source_used"] if len(points) == 1 else ("mixed" if points else None),
               "warnings": [] if points else [{"code": "empty_window"}],
               "metadata": {"as_of": datetime.now(timezone.utc).isoformat(), "coverage_gaps": []}}
        return out
    finally:
        s.close()

@mcp.tool(annotations=annotations_for("coverage"))
def coverage(
    kind: str,
    identity: dict | None = None,
    filters: dict | None = None,
    scope: str | None = None,
) -> dict:
    """Return coverage/freshness/source info for a kind.

    Args:
        kind: One of the kinds from capabilities
        identity: Optional identity to narrow coverage (e.g., {"concept_id": 123, "entity_type": "stock", "entity_id": 456})
        filters: Optional filters (e.g., {"start": "2024-01-01", "end": "2024-12-31"})
        scope: Caller's token scope for authorization filtering

    Returns:
        {
            "kind": "observation",
            "coverage": {
                "requested": [start, end],
                "covered": [[start, end], ...],
                "missing": [[start, end], ...],
                "complete": false,
                "latest_date": "2024-11-15",
                "row_count": 12345,
                "source_count": 3,
                "sources": ["akshare", "yfinance", "polygon"]
            }
        }
    """
    caps = capabilities(scope)
    kind_def = next((k for k in caps["kinds"] if k["kind"] == kind), None)
    if kind_def is None:
        return {"error": "unknown_kind", "kind": kind}

    s = _session()
    try:
        from fd_open_data_mcp.models import Concept, SemanticObservation
        from fd_open_data_mcp.unified_surface import KIND_CONCEPTS, resolve_kind_identity

        resolved = resolve_kind_identity(s, kind, identity, filters)
        if "error" in resolved:
            return {**resolved, "kind": kind}

        q = s.query(SemanticObservation).filter(
            SemanticObservation.concept_id == resolved["concept_id"],
            SemanticObservation.entity_type == resolved["entity_type"],
            SemanticObservation.entity_id == resolved["entity_id"],
        )
        rows = q.all()
        dates = sorted(r.date for r in rows if r.date)
        sources = sorted({r.source_used for r in rows if r.source_used})
        start = filters.get("start") if filters else None
        end = filters.get("end") if filters else None
        return {
            "kind": kind, "identity": identity, "filters": filters,
            "coverage": {
                "requested": [start, end],
                "covered": [[dates[0], dates[-1]]] if dates else [],
                "missing": [],
                "complete": bool(dates),
                "latest_date": dates[-1] if dates else None,
                "row_count": len(rows),
                "source_count": len(sources),
                "sources": sources,
            },
        }
    finally:
        s.close()


# ─── Helper Functions ─────────────────────────────────────────────────────────

def _real_entity_type(session, entity_id: int) -> str | None:
    """The entity's own class. Reads compare against this, never against a
    row's declared type: 351,740 rows declare a class their entity is not
    (2026-11-08), so a declaration can be wrong while the entity id cannot."""
    from sqlalchemy import text

    row = session.execute(
        text("SELECT entity_type FROM entities WHERE id = :i"), {"i": entity_id}
    ).first()
    return row[0] if row else None


MAX_SERIES_ROWS = 5000

#: Warning codes a read envelope may carry (change: uniform-data-read-envelope).
WARNING_CODES = frozenset({
    "fell_back_from_ranked", "partial_coverage", "fill_failed",
    "vintage_unavailable", "empty_window", "source_override_unknown",
})


def _envelope(session, concept_id, points, *, gaps=None, fill_failed=False,
              vintage=None, source_pin=None) -> dict:
    """Top-level read envelope (OpenBB OBBject shape): ``provider`` /
    ``warnings`` / ``metadata``.

    Every warning is derived from the actual read (aggregated sources, the
    concept's real ``source_rankings``, the gaps this call found), never
    hardcoded — a complete read from the top-ranked source carries none.
    """
    from fd_open_data_mcp.fetch.cache import _source_order

    points = points or []
    sources = sorted({p.get("source_used") for p in points if p.get("source_used")})
    warnings: list[dict] = []
    # A pinned read is an explicit caller choice, not a ranked fallback.
    if isinstance(concept_id, int) and not source_pin:
        order = _source_order(session, concept_id)
        if order:
            preferred = min(order, key=order.get)
            deviated = [s for s in sources if order.get(s, -1) != 0]
            if deviated:
                warnings.append({"code": "fell_back_from_ranked",
                                 "preferred": preferred, "used": deviated})
    # An empty window is its own fact; don't also call it "partial".
    if gaps and points:
        warnings.append({"code": "partial_coverage", "gaps": list(gaps)})
    if fill_failed:
        warnings.append({"code": "fill_failed"})
    if vintage is not None:
        unavailable = ((vintage.get("batch_unreplayable") or 0)
                       + (vintage.get("vintage_unavailable") or 0))
        if unavailable:
            warnings.append({"code": "vintage_unavailable", "count": unavailable})
    if not points:
        warnings.append({"code": "empty_window"})
    if source_pin and source_pin not in sources:
        warnings.append({"code": "source_override_unknown", "source": source_pin})

    provider = sources[0] if len(sources) == 1 else ("mixed" if sources else None)
    out = {
        "provider": provider,
        "warnings": warnings,
        "metadata": {"as_of": datetime.now(timezone.utc).isoformat(),
                     "coverage_gaps": list(gaps or [])},
    }
    if len(sources) > 1:
        out["providers"] = sources
    if vintage is not None:
        out["metadata"]["vintage"] = vintage
    return out


def _read_envelope(session, concept_id, rows, *, source=None,
                   gaps=None, fill_failed=False, vintage=None) -> dict:
    """The ``read`` result object: existing rows under ``points`` plus the
    envelope. Successful rows are counted; error rows are kept as points."""
    out = {"count": sum(1 for r in rows if not r.get("error")), "points": rows}
    out.update(_envelope(session, concept_id, rows, gaps=gaps,
                         fill_failed=fill_failed, vintage=vintage,
                         source_pin=source))
    return out



# ─── Legacy Python functions (NOT registered as MCP tools) ──────────────
# Kept so internal tests and library callers still work after the 6-tool
# surface change. They are intentionally not decorated with @mcp.tool.

def resolve_entity(
    entity_type: str | None = None,
    entity_id: int | None = None,
    source: str | None = None,
    identifier: str | None = None,
) -> dict:
    """Resolve an entity <-> per-source identifier, in either direction.

    Forward (entity -> identifier), the default:
        resolve_entity(entity_type="country", entity_id=1, source="worldbank")
        -> {"identifier": "CN"}   (or null when that source has no mapping)

    Reverse (external anchor -> entity), pass `identifier` instead of the
    entity: `wikidata` (QID, e.g. Q148) and `datacommons` (DCID, e.g.
    country/CHN) are the anchor sources.
        resolve_entity(source="wikidata", identifier="Q148")
        -> {"match": {"entity_type": "country", "code": "CN", ...}}
        An identifier no entity carries returns {"match": null}, not an error.
    """
    from fd_open_data_mcp.entities.resolver import (
        find_entity_by_identifier, resolve_identifier,
    )

    s = _session()
    try:
        if identifier is not None:
            if not source:
                return {"match": None, "error": "source is required with identifier"}
            match = find_entity_by_identifier(s, source, identifier)
            if match is None:
                return {"match": None, "note": "no entity carries this identifier"}
            return {"match": match}

        if not (entity_type and source) or entity_id is None:
            return {"identifier": None,
                    "error": "pass (entity_type, entity_id, source) or (source, identifier)"}
        ident = resolve_identifier(s, entity_type, entity_id, source)
        return {"identifier": ident} if ident else {
            "identifier": None, "note": "no mapping; source will be skipped"}
    finally:
        s.close()


def add_entity_identifier(entity_type: str, entity_id: int, source: str, identifier: str) -> dict:
    """Upsert a per-source entity identifier."""
    from fd_open_data_mcp.entities.resolver import add_identifier

    s = _session()
    try:
        return add_identifier(s, entity_type, entity_id, source, identifier).toDict()
    finally:
        s.close()


# ─── Entity graph ────────────────────────────────────────────────────────────
#: 单次 `list_entities` 的行数上限（harden-fleet-tool-face-and-queue 3.2）。
#: 与 `hotel_series` 的 60 点是同一条压缩风暴链的两半：一次
#: `list_entities(limit=100)` 实测把 100 条 × 六字段（含 metadata JSONB）塞进
#: 单条 tool/result，叠加技能清单后小窗口模型三四步就进 `context pressure`。
#: 默认给 50 行且**不带** metadata（要挑实体不需要它），翻页用 offset/limit，
#: 需要全字段时显式 `include_metadata=True`。
LIST_ENTITIES_MAX_ROWS = 50

#: Hard cap for the search tools' `limit` — the same context-blowup guard as
#: `LIST_ENTITIES_MAX_ROWS`, but the vector/registry merge returns fat rows.
MAX_SEARCH_RESULTS = 200


def _clamp_tool_limit(limit, default: int, maximum: int) -> int:
    """Clamp a caller-supplied page size into [1, maximum] (0/negative -> 1)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, maximum))


def list_entities(entity_type: str, limit: int = LIST_ENTITIES_MAX_ROWS,
                  offset: int = 0, include_metadata: bool = False) -> dict:
    """List entities of one type (read-only, payload-capped by default).

    Args:
        entity_type: country / city / company / stock / etf / bond / index / future / crypto
        limit: rows to return; defaults to a small page, raise it only when you
            really need many rows at once
        offset: rows to skip — combine with `limit` to page through the whole type
        include_metadata: include each row's metadata JSON. Omitted by default:
            it is the bulk of the payload and is rarely needed to pick an entity.
    """
    from fd_open_data_mcp.entity_graph_tools import count_entities
    from fd_open_data_mcp.entity_graph_tools import list_entities as _list

    cap = _clamp_tool_limit(limit, LIST_ENTITIES_MAX_ROWS, LIST_ENTITIES_MAX_ROWS)
    rows = _list(entity_type, cap, offset)
    if not include_metadata:
        rows = [{k: v for k, v in row.items() if k != "metadata"} for row in rows]
    total = count_entities(entity_type)
    out: dict = {"entity_type": entity_type, "count": len(rows),
                 "total_count": total, "offset": offset, "rows": rows}
    if offset + len(rows) < total:
        out["truncated"] = {
            "returned": len(rows),
            "total": total,
            "how_to_get_more": f"用 offset={offset + len(rows)} 取下一页，"
                               "或显式提高 limit",
        }
        out["notes"] = [
            f"已按体积上限只返回 {len(rows)} 行（共 {total} 行）；"
            "翻页用 offset/limit，metadata 字段需显式传 include_metadata=True",
        ]
    return out


def get_entity(entity_type: str, code: str) -> dict | None:
    """Look up one entity by exact type+code (ticker AAPL, country CN).
    Use when the code is known; do not use search tools for this."""
    from fd_open_data_mcp.entity_graph_tools import get_entity as _get

    return _get(entity_type, code)


def add_entity(
    entity_type: str,
    code: str,
    name_en: str | None = None,
    name_zh: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Add a new entity to the registry."""
    from fd_open_data_mcp.entity_graph_tools import add_entity as _add

    result = _add(entity_type, code, name_en, name_zh, metadata)
    engines.invalidate_graph()
    engines.invalidate_searches()
    return result


def list_relationships(entity_type: str, code: str, direction: str = "outgoing") -> list[dict]:
    """List relationships for an entity."""
    from fd_open_data_mcp.entity_graph_tools import list_relationships as _list

    return _list(entity_type, code, direction)


def add_relationship(
    source_entity_type: str,
    source_code: str,
    relation_type: str,
    target_entity_type: str,
    target_code: str,
    valid_from: str | None = None,
    valid_to: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Add a new relationship between two entities."""
    from fd_open_data_mcp.entity_graph_tools import add_relationship as _add

    result = _add(source_entity_type, source_code, relation_type, target_entity_type, target_code, valid_from, valid_to, metadata)
    engines.invalidate_graph()
    engines.invalidate_searches()
    return result


# ─── Graph search (NetworkX) ─────────────────────────────────────────────────
def graph_search(
    algorithm: str,
    start_entity_code: str,
    end_entity_code: str | None = None,
    max_depth: int = 3,
    entity_type_filter: str | None = None,
) -> dict:
    """Perform graph-based entity relationship queries using NetworkX.

    Args:
        algorithm: Graph algorithm to use. Options:
            - "bfs": Breadth-first search traversal
            - "dfs": Depth-first search traversal
            - "neighbors": Get direct neighbors
            - "shortest_path": Find shortest path between two entities
            - "subgraph": Extract subgraph by entity type
            - "ego_graph": Extract ego graph centered on entity
            - "statistics": Get graph statistics
        start_entity_code: Starting entity code (e.g., "AAPL", "CN")
        end_entity_code: Ending entity code (required for shortest_path)
        max_depth: Maximum traversal depth (default: 3)
        entity_type_filter: Filter results by entity type (e.g., "country", "stock")

    Returns:
        Dictionary with query results depending on algorithm:
        - bfs/dfs: List of entities with depth info
        - neighbors: List of neighbor entities with relationship info
        - shortest_path: List of entities in the path
        - subgraph/ego_graph: Dict with nodes and edges
        - statistics: Graph statistics (node count, edge count, etc.)

    Examples:
        # BFS traversal from Apple
        graph_search("bfs", "AAPL", max_depth=2)

        # Shortest path from Apple to China
        graph_search("shortest_path", "AAPL", "CN")

        # Get all neighbors of Apple
        graph_search("neighbors", "AAPL")

        # Get graph statistics
        graph_search("statistics", "")
    """
    # Shared singleton: the graph (and its TTL cache) survives across calls
    # (engines.get_graph_manager; entity writes invalidate it explicitly).
    from fd_open_data_mcp import engines as _engines

    def _run() -> dict:
        graph_manager = _engines.get_graph_manager()
        try:
            # Validate algorithm
            valid_algorithms = ["bfs", "dfs", "neighbors", "shortest_path", "subgraph", "ego_graph", "statistics"]
            if algorithm not in valid_algorithms:
                return {
                    "error": f"Invalid algorithm: {algorithm}. Valid options: {valid_algorithms}"
                }

            # Handle statistics (doesn't need start_entity_code)
            if algorithm == "statistics":
                return graph_manager.get_statistics()

            # Validate start_entity_code
            if not start_entity_code:
                return {"error": "start_entity_code is required for this algorithm"}

            # Find start node
            start_node = graph_manager.find_node_by_code(start_entity_code, entity_type_filter)
            if start_node is None:
                return {"error": f"Entity not found: {start_entity_code}"}

            # Execute algorithm
            if algorithm == "bfs":
                results = graph_manager.bfs_traversal(start_node, max_depth, entity_type_filter)
                return {
                    "algorithm": "bfs",
                    "start_entity": start_entity_code,
                    "max_depth": max_depth,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "dfs":
                results = graph_manager.dfs_traversal(start_node, max_depth, entity_type_filter)
                return {
                    "algorithm": "dfs",
                    "start_entity": start_entity_code,
                    "max_depth": max_depth,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "neighbors":
                results = graph_manager.get_neighbors(start_node, entity_type_filter)
                return {
                    "algorithm": "neighbors",
                    "entity": start_entity_code,
                    "results": results,
                    "count": len(results)
                }

            elif algorithm == "shortest_path":
                if not end_entity_code:
                    return {"error": "end_entity_code is required for shortest_path algorithm"}

                end_node = graph_manager.find_node_by_code(end_entity_code, entity_type_filter)
                if end_node is None:
                    return {"error": f"Entity not found: {end_entity_code}"}

                results = graph_manager.shortest_path(start_node, end_node)
                if not results:
                    return {
                        "algorithm": "shortest_path",
                        "start_entity": start_entity_code,
                        "end_entity": end_entity_code,
                        "results": [],
                        "message": "No path found between entities"
                    }

                return {
                    "algorithm": "shortest_path",
                    "start_entity": start_entity_code,
                    "end_entity": end_entity_code,
                    "results": results,
                    "path_length": len(results) - 1
                }

            elif algorithm == "subgraph":
                if not entity_type_filter:
                    return {"error": "entity_type_filter is required for subgraph algorithm"}

                results = graph_manager.get_subgraph_by_type(entity_type_filter, max_nodes=100)
                return {
                    "algorithm": "subgraph",
                    "entity_type": entity_type_filter,
                    "nodes": results["nodes"],
                    "edges": results["edges"],
                    "node_count": len(results["nodes"]),
                    "edge_count": len(results["edges"])
                }

            elif algorithm == "ego_graph":
                results = graph_manager.get_ego_graph(start_node, radius=max_depth)
                return {
                    "algorithm": "ego_graph",
                    "center_entity": start_entity_code,
                    "radius": max_depth,
                    "nodes": results["nodes"],
                    "edges": results["edges"],
                    "node_count": len(results["nodes"]),
                    "edge_count": len(results["edges"])
                }

        except Exception as e:
            return {"error": f"Graph search failed: {str(e)}"}
    return cached_search(
        "graph_search",
        {"algorithm": algorithm, "start_entity_code": start_entity_code,
         "end_entity_code": end_entity_code, "max_depth": max_depth,
         "entity_type_filter": entity_type_filter},
        _run,
    )


# ─── Semantic search ────────────────────────────────────────────────────────
def _resolve_scope_for_search(scope: str | None) -> tuple[dict | None, dict | None]:
    """Resolve the effective scope for a search tool.

    Returns ``(resolved, error)``: ``error`` is the explicit unknown-scope
    payload when the caller named a scope that does not exist (never an empty
    result set — spec「Unknown scope errors clearly」). Resolution happens
    BEFORE the result cache so the cache key carries the effective scope and
    differently-scoped callers never share an entry.
    """
    from fd_open_data_mcp import scoping

    s = _session()
    try:
        try:
            return scoping.resolve_scope(s, scope), None
        except scoping.ScopeNotFound as exc:
            return None, {
                "error": "unknown_scope", "scope": exc.name,
                "detail": str(exc),
                "hint": "list known scopes with scope_list",
            }
    finally:
        s.close()


def _scope_cache_key(resolved: dict | None) -> str | None:
    return resolved["name"] if resolved else None


def _finish_scoped_search(resolved: dict | None, out: dict,
                          result_key: str = "results") -> dict:
    """Filter a search payload by the scope in effect + disclose it + count it.

    Filtering happens after the merge with registry hits so both corpora are
    constrained; the response always names the scope when one is in effect —
    including (especially) when filtering leaves zero results (spec「Scoped
    emptiness is explainable」). Unscoped calls return the payload untouched.
    """
    if resolved is None:
        return out
    from fd_open_data_mcp import scoping

    filtered = scoping.filter_result_rows(out.get(result_key) or [], resolved["rules"])
    out[result_key] = filtered
    out["count"] = len(filtered)
    out["scope"] = scoping.scope_metadata(resolved)
    s = _session()
    try:
        scoping.record_hit(s, resolved["name"], len(filtered))
    finally:
        s.close()
    return out


#: Ceiling for the scoped-search backfill loop below (rows fetched per page).
MAX_SCOPED_SEARCH_FETCH = 2000


def _scoped_backfill(fetch, resolved: dict | None,
                     limit: int) -> tuple[list[dict], bool]:
    """Return ``(rows, capped)`` for up to ``limit`` in-scope rows.

    Scope filtering is in memory (the vector backend has no scope predicate),
    so a fixed top-K can be entirely outside the scope and a scoped client
    would otherwise see an empty first page and stop. Fetch with a growing
    window until ``limit`` in-scope rows are found or the corpus is exhausted.
    ``capped`` is True when the window hit ``MAX_SCOPED_SEARCH_FETCH`` before
    finding ``limit`` in-scope rows — the caller must surface that, not return
    a silent empty page. Shortcut: exhaustion is inferred from a short fetch
    (the merge caps at ``n``); upgrade to SQL pushdown if the backend gains one.
    """
    if resolved is None:
        return fetch(max(1, limit)), False
    from fd_open_data_mcp import scoping

    n = max(1, limit)
    while True:
        rows = fetch(n)
        kept = scoping.filter_result_rows(rows, resolved["rules"])
        if len(kept) >= limit:
            return kept[:limit], False
        if len(rows) < n:
            return kept[:limit], False
        if n >= MAX_SCOPED_SEARCH_FETCH:
            return kept[:limit], True
        n = min(n * 2, MAX_SCOPED_SEARCH_FETCH)

def semantic_search(
    query: str,
    entity_type: str | None = None,
    frequency: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Search concepts semantically using vector embeddings.

    Returns {cached, count, results}: results are the matching concepts with
    scores, ordered by similarity; cached=true marks a TTL-cache hit. Pass
    ``scope`` to constrain retrieval to a named scope (see scope_list); a
    scoped response names the scope that governed it.
    """
    from fd_open_data_mcp.semantic_search import semantic_search as _search
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        def _rank(c):
            sim = c.get("similarity", 0.0)
            return (round(sim / 0.05), 1 if c.get("has_binding") else 0, sim)

        def fetch(n):
            results = _search(query, entity_type, frequency, n)
            # Registry corpus (spec semantic-search「语料覆盖」): verified
            # registry-only indicators join the ranking; local concepts win
            # semantic_code collisions. Same binding-aware key as the concept
            # search — registry entries carry no bindings.
            registry_hits = search_registry(query, n)
            return merge_registry_hits(results, registry_hits, limit=n, key=_rank)

        rows, capped = _scoped_backfill(fetch, resolved, limit)
        degraded = take_degraded_reason()
        out = {"count": len(rows), "results": rows}
        if capped:
            out["scope_backfill_capped"] = True
            out["truncated"] = True
        if degraded:
            # 本地结果仍然有效，故不整单失败；但"registry 没贡献"与"registry
            # 取不到"必须可区分——前者是完整答案，后者是部分答案。
            out["degraded"] = True
            out["degraded_reason"] = degraded
        return out

    out = cached_search(
        "semantic_search",
        {"query": query, "entity_type": entity_type, "frequency": frequency,
         "limit": limit, "scope": _scope_cache_key(resolved)},
        run,
    )
    return _finish_scoped_search(resolved, out)


def semantic_search_entities(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
) -> dict:
    """Search entities semantically using vector embeddings.

    Args:
        query: Natural language query (e.g., "Asian countries", "technology companies")
        entity_type: Optional filter by entity type (country, stock, industry, etc.)
        limit: Maximum number of results to return

    Returns:
        {cached, count, results}: entities with similarity scores, sorted by
        relevance; cached=true marks a TTL-cache hit.
    """
    search = engines.get_entity_search()
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        results = search.search(query, entity_type, limit)
        return {"count": len(results), "results": results}

    return cached_search(
        "semantic_search_entities",
        {"query": query, "entity_type": entity_type, "limit": limit},
        run,
    )


def semantic_search_unified(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
    scope: str | None = None,
) -> dict:
    """Unified semantic search across both entities and concepts.

    Args:
        query: Natural language query
        entity_type: Optional filter by entity type (applies to entities only)
        limit: Maximum number of results to return
        scope: Optional named retrieval scope constraining concept results

    Returns:
        {cached, count, results}: entities and concepts with similarity
        scores, merged and sorted; cached=true marks a TTL-cache hit.
    """
    search = engines.get_entity_search()
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def run():
        def fetch(n):
            results = search.search_unified(query, entity_type, n)
            # Registry entries merge on the same similarity-descending order
            # (spec「语料覆盖」); dedupe keeps the local concept on code collisions.
            registry_hits = search_registry(query, n)
            return merge_registry_hits(
                results, registry_hits, limit=n,
                key=lambda r: r.get("similarity", 0.0),
            )

        rows, capped = _scoped_backfill(fetch, resolved, limit)
        out = {"count": len(rows), "results": rows}
        if capped:
            out["scope_backfill_capped"] = True
            out["truncated"] = True
        return out

    out = cached_search(
        "semantic_search_unified",
        {"query": query, "entity_type": entity_type, "limit": limit,
         "scope": _scope_cache_key(resolved)},
        run,
    )
    return _finish_scoped_search(resolved, out)


def re_embed_concept(concept_id: int) -> dict:
    """Re-embed a single concept."""
    from fd_open_data_mcp.semantic_search import re_embed_concept as _re_embed

    result = _re_embed(concept_id)
    # Stored embeddings changed: cached search results are stale.
    engines.invalidate_searches()
    return result


# ─── AI search (orchestrates all layers) ────────────────────────────────────
def ai_search(
    query: str,
    entity_type: str | None = None,
    limit: int = 20,
    include_values: bool = False,
    value_date: str | None = None,
    scope: str | None = None,
) -> dict:
    """Default search entry point — call this for fuzzy/natural-language discovery.
    Superset of semantic_search/semantic_search_entities/semantic_search_unified
    (concepts + entities + cached values); do not call those in parallel with this.

    Args:
        query: Natural language query (e.g., "Asian inflation indicators")
        entity_type: Filter by entity type (country, stock, industry, etc.)
        limit: Maximum number of concepts to return
        include_values: If True, fetch actual values from semantic_observations
        value_date: Date for values (e.g., "2024-01-01") - only if include_values=True
        scope: Optional named retrieval scope constraining the concepts list;
            the response names the scope that governed it (see scope_list)

    Returns:
        Dictionary with concepts, entities, and optionally values; carries a
        cached=true marker when served from the TTL result cache.
    """
    from fd_open_data_mcp.ai_search import ai_search as _ai_search
    from fd_open_data_mcp.semantic.registry_search import (
        merge_registry_hits,
        search_registry,
        take_degraded_reason,
    )

    resolved, error = _resolve_scope_for_search(scope)
    if error is not None:
        return error
    limit = _clamp_tool_limit(limit, 20, MAX_SEARCH_RESULTS)

    def _run():
        holder: dict = {}

        def fetch(n):
            result = _ai_search(query, entity_type, n, include_values, value_date)
            holder["result"] = result
            # Registry-only indicators ride the concepts list tail so they stay
            # discoverable even when zero local concepts match (spec「语料覆盖」);
            # each carries result_type="registry", deduped against concept codes.
            registry_hits = search_registry(query, n)
            result["concepts"] = merge_registry_hits(
                result.get("concepts", []), registry_hits, limit=n,
            )
            return result["concepts"]

        concepts, capped = _scoped_backfill(fetch, resolved, limit)
        result = holder["result"]
        result["concepts"] = concepts
        if capped:
            result["scope_backfill_capped"] = True
            result["truncated"] = True
        return result

    out = cached_search(
        "ai_search",
        {
            "query": query,
            "entity_type": entity_type,
            "limit": limit,
            "include_values": include_values,
            "value_date": value_date,
            "scope": _scope_cache_key(resolved),
        },
        _run,
    )
    return _finish_scoped_search(resolved, out, result_key="concepts")


# ─── Source ranking ─────────────────────────────────────────────────────────
def rank_sources(concept_id: int, requested_date: str | None = None) -> list[dict]:
    """Rank candidate sources for a concept (best-first) with composite scores."""
    from fd_open_data_mcp.ranking.scorer import rank_sources_for_concept

    s = _session()
    try:
        return rank_sources_for_concept(s, concept_id, requested_date)
    finally:
        s.close()


# ─── Retrieval scopes (indicator-scope) ─────────────────────────────────────
def _scope_error(exc: Exception) -> dict:
    """CRUD/validation failures as explicit payloads, not raises."""
    from fd_open_data_mcp import scoping

    if isinstance(exc, scoping.ScopeNotFound):
        return {"error": "unknown_scope", "scope": exc.name, "detail": str(exc)}
    return {"error": "invalid_scope", "detail": str(exc)}




def crossborder_merchant_status(platform: str = "tiktok_shop") -> dict:
    """Report merchant-authorization status for a cross-border platform connector.

    The inner-ring data channel (store operations, platform bestsellers,
    after-sales reviews) is merchant-authorization-gated BY DESIGN: the
    connector reads platform OFFICIAL APIs only, with the merchant's explicit
    store authorization; scraping is out of contract (triage discipline:
    never reverse-engineer). Until a merchant completes authorization the
    tool answers with a structured ``unavailable (unauthorized)`` response —
    never an error object and never a silent empty list, so agents can report
    「不可得（未授权）」 verbatim.

    Authorized deployments register merchant grants via the
    ``FD_CROSSBORDER_MERCHANT_AUTH_JSON`` env ({"<platform>": {"authorized":
    true, "merchant_id": "...", "scopes": [...]}}); the same response shape
    then flips to ``authorized`` with the granted scopes.
    """
    key = (platform or "").strip().lower()
    meta = CROSSBORDER_PLATFORMS.get(key)
    if meta is None:
        return {
            "status": "unknown_platform",
            "platform": platform,
            "known_platforms": sorted(CROSSBORDER_PLATFORMS),
        }
    grant = _merchant_auth_registry().get(key) or {}
    if grant.get("authorized") is True:
        return {
            "status": "authorized",
            "platform": key,
            "label": meta["label"],
            "merchant_id": grant.get("merchant_id"),
            "scopes": grant.get("scopes") or [],
        }
    return {
        "status": "unavailable",
        "reason": "unauthorized",
        "platform": key,
        "label": meta["label"],
        "detail": "商家店铺授权前置（平台官方 API 通道，未授权不采集）——内圈数据不可得（未授权）",
        "first_channel": key == "tiktok_shop",
        "how_to_authorize": "店铺官方 API 授权凭据由部署方经 FD_CROSSBORDER_MERCHANT_AUTH_JSON 登记",
    }




class BearerAuthMiddleware:
    """ASGI middleware gating http requests behind a bearer token.

    Active only when ``MCP_BEARER_TOKEN`` is set (read per-request): every
    request must carry ``Authorization: Bearer <token>`` (constant-time
    compare) or it is rejected with 401 before any MCP handling. stdio
    never passes through here, and an unset/empty token disables the gate.
    """

    def __init__(self, asgi_app):
        self.asgi_app = asgi_app

    def __call__(self, scope, receive, send):
        token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
        if scope["type"] != "http" or not token:
            return self.asgi_app(scope, receive, send)
        if (scope.get("path") or "") in EXEMPT_PATHS:
            # 公开元数据（线自描述）：未持本线凭据的调用方也要能读到「这条线认哪些钥匙」。
            return self.asgi_app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        provided = headers.get(b"authorization", b"")
        expected = ("Bearer " + token).encode("utf-8", "surrogateescape")
        if hmac.compare_digest(provided, expected):
            return self.asgi_app(scope, receive, send)

        async def _reject(receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b'{"error": "unauthorized"}'})

        return _reject(receive, send)


def _panel_app():
    """The console panel ASGI app, or None when disabled/unavailable.

    SERVE_PANEL=0 opts out (ships the MCP endpoint alone, as before).
    """
    if os.environ.get("SERVE_PANEL", "1") == "0":
        return None
    try:
        from fd_open_data_mcp.panel.app import app as panel_app
    except Exception:  # noqa: BLE001 - panel is optional at runtime
        return None
    return panel_app


def _enable_mcp_session_reaping() -> None:
    """Idle Streamable-HTTP sessions otherwise accumulate until the mcp SDK's
    hard 10_000-session cap refuses every new session ("Refusing to open a new
    session" — hit in production 2026-09-26). The SDK already reaps idle
    sessions when ``session_idle_timeout`` is set, but fastmcp (3.4.x)
    constructs the manager during lifespan startup and never forwards the
    knob, so default it on the SDK constructor here. Override with
    MCP_SESSION_IDLE_TIMEOUT (seconds); set it to 0 to disable.
    """
    try:
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    except Exception:  # noqa: BLE001 - http transport extras not installed
        return
    try:
        timeout = float(os.environ.get("MCP_SESSION_IDLE_TIMEOUT", "1800") or 0)
    except ValueError:
        timeout = 1800.0
    # 幂等但**值敏感**：判据是"已经用同一个值装过"，不是"装过"。
    # 只看布尔标记的话，第二次调用（哪怕 MCP_SESSION_IDLE_TIMEOUT 改了）会被静默忽略，
    # 实际生效的永远是第一次装进去的那个值——配置在安装那一刻被固化。
    # 2026-11-12 实测：先按默认装上 1800，再设 env=60 调用，管理器拿到的仍是 1800，
    # 于是 `test_session_reaping` 单独跑 6 passed、整套里两条红（前面有测试启动过 app）。
    current = StreamableHTTPSessionManager.__init__
    installed = getattr(current, "_fd_reaping_timeout", None)
    if timeout <= 0:
        # 0 = 关闭。关掉必须**撤掉**已装的那层，否则旧值继续生效，"关闭"就是假的
        # （与"配置在安装那一刻被固化"是同一个病的另一面）。
        # 但"撤掉"还不够：fastmcp 4.2.6 起 SDK 默认 session_idle_timeout="auto"
        # （自动 1800 回收），撤层后 SDK 自己仍然回收——"关闭"是假关闭。0 必须
        # 显式装一层传 None 才能真正关闭。判别（2026-12-05 实测：test_session_
        # reaping 两条红就是这个）。
        if installed is not None:
            StreamableHTTPSessionManager.__init__ = getattr(
                current, "_fd_reaping_origin", current
            )
            current = StreamableHTTPSessionManager.__init__
            installed = None
        if installed == 0:
            return

        def _init_no_idle(self, *args, **kwargs):
            kwargs.setdefault("session_idle_timeout", None)
            current(self, *args, **kwargs)

        _init_no_idle._fd_reaping_patch = True
        _init_no_idle._fd_reaping_timeout = 0
        _init_no_idle._fd_reaping_origin = current
        StreamableHTTPSessionManager.__init__ = _init_no_idle
        return
    if installed == timeout:
        return
    # 重复安装时替换而不是套娃：始终包住最初的 __init__。
    origin = getattr(current, "_fd_reaping_origin", current)

    def _init_with_idle_timeout(self, *args, **kwargs):
        kwargs.setdefault("session_idle_timeout", timeout)
        origin(self, *args, **kwargs)

    _init_with_idle_timeout._fd_reaping_patch = True
    _init_with_idle_timeout._fd_reaping_timeout = timeout
    _init_with_idle_timeout._fd_reaping_origin = origin
    StreamableHTTPSessionManager.__init__ = _init_with_idle_timeout


def _http_asgi():
    """Composite ASGI app: /panel/* -> console panel, everything else -> MCP.

    Both apps carry their own auth (panel gate vs MCP bearer); one uvicorn
    process serves both, so the console ships with zero extra deployments.
    Websocket scopes under /panel (the login-station observation relay,
    login-station-console 3.2) route to the panel too. ``/mcp`` remains
    the MCP endpoint — no prefix collision.
    """
    from starlette.middleware import Middleware

    _enable_mcp_session_reaping()
    token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
    if token:
        mcp_asgi = mcp.http_app(middleware=[Middleware(BearerAuthMiddleware)])
    else:
        mcp_asgi = mcp.http_app()
    panel_asgi = _panel_app()
    if panel_asgi is None:
        return mcp_asgi

    async def composite(scope, receive, send):
        if scope["type"] == "lifespan":
            # A mounted sub-app's lifespan never fires, so this is the
            # composite's top-level lifespan; the scope is forwarded to the
            # MCP app's own lifespan handling. The panel's coverage-cache
            # refresh loop is RETIRED here (add-data-stream-engine task 2.5):
            # concept_coverage is maintained incrementally by the write hook,
            # so there is no task to cancel on shutdown.
            await mcp_asgi(scope, receive, send)
            return
        if (panel_asgi is not None
                and scope["type"] in ("http", "websocket")
                and scope["path"].startswith("/panel")):
            await panel_asgi(scope, receive, send)
            return
        await mcp_asgi(scope, receive, send)

    return composite


def main(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8300) -> None:
    """Run the FastMCP server.

    By default uses stdio transport (for local MCP clients launched as a
    subprocess). Pass ``transport="http"`` to serve over Streamable HTTP
    for long-running / remote use; the MCP endpoint is then reachable at
    ``http://<host>:<port>/mcp``; the console panel is served alongside at
    ``/panel`` unless SERVE_PANEL=0.

    When ``MCP_BEARER_TOKEN`` is set, http requests must carry the matching
    bearer token (401 otherwise); without it serving is unchanged.
    """
    if transport == "stdio":
        mcp.run()
        return

    import uvicorn

    uvicorn.run(_http_asgi(), host=host, port=port)


if __name__ == "__main__":
    main()